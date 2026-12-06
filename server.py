"""Radio Check: an MCP server with a direct line to Arma Reforger's Enfusion Workbench.

wb_* tools talk to a running Workbench over its NET API.
game_* tools read the game's own (packed) files through Workbench, using the bridge scripts.
map_* tools read and edit the world open in the World Editor; every edit is one undo step, and nothing is saved.
mod_*, docs_* and log tools only read files, so they work with Workbench closed.
"""

import asyncio
import hashlib
import json
import os
import re
import sqlite3
import time
from collections import Counter
from contextlib import closing
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import Field

from docs import ApiDocs, ScriptIndex, check_script, script_classes
from netapi import WorkbenchClient, WorkbenchError
from script_store import open_snapshot, read_catalog, rebuild_snapshot

def default_profile() -> Path:
    documents = Path.home() / "Documents"
    if os.name == "nt":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
                documents = Path(os.path.expandvars(winreg.QueryValueEx(key, "Personal")[0]))
        except OSError:
            pass
    return documents / "My Games" / "ArmaReforgerWorkbench"


PROFILE_DIR = Path(os.environ["ENFUSION_PROFILE_DIR"]) if "ENFUSION_PROFILE_DIR" in os.environ else default_profile()
DEFAULT_TOOLS_DIR = Path(r"C:\Program Files (x86)\Steam\steamapps\common\Arma Reforger Tools")
CACHE_DIR = Path(
    os.environ.get("RADIO_CHECK_CACHE_DIR")
    or Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".cache") / "RadioCheck"
)

mcp = FastMCP("radio_check")
WB_ADDRESS = {"host": os.environ.get("ENFUSION_WB_HOST", "127.0.0.1"), "port": int(os.environ.get("ENFUSION_WB_PORT", "5775"))}
workbench = WorkbenchClient(**WB_ADDRESS)
slow_workbench = WorkbenchClient(**WB_ADDRESS, timeout=30.0)  # reloading scripts also reloads the open world

READ_ONLY = {"readOnlyHint": True, "openWorldHint": False}


async def call_workbench(api_func: str, params: dict | None = None) -> dict:
    try:
        return await workbench.call(api_func, params)
    except WorkbenchError as e:
        raise ToolError(str(e)) from None


async def call_bridge(api_func: str, params: dict, bridge_file: str, busy_hint: str = "") -> dict:
    """Call one of our own handlers from bridge/, saying how to install it if Workbench doesn't know it."""
    try:
        return await workbench.call(api_func, params)
    except WorkbenchError as e:
        if "Undefined API func" in str(e):
            raise ToolError(
                f"{str(e).rstrip('.')}. Copy bridge/{bridge_file} into the project Workbench has open, under "
                "Scripts/WorkbenchGame/RadioCheck/, then run wb_reload_scripts."
            ) from None
        if busy_hint and "did not answer" in str(e):
            raise ToolError(f"Workbench didn't answer in time. {busy_hint}") from None
        raise ToolError(str(e)) from None


def latest_log_session() -> Path | None:
    sessions = sorted((PROFILE_DIR / "logs").glob("logs_*"))  # names are timestamps, so they sort by date
    return sessions[-1] if sessions else None


def console_log() -> Path | None:
    session = latest_log_session()
    log = session / "console.log" if session else None
    return log if log and log.is_file() else None


@lru_cache(maxsize=2)
def _read_session(log: Path, mtime_ns: int, size: int) -> tuple:
    version = None
    available = {}
    loaded = {}
    reading_loaded = False
    with log.open(encoding="utf-8", errors="replace") as lines:
        for line in lines:
            if line.rstrip().endswith("Available addons:"):
                available.clear()
                loaded.clear()
                reading_loaded = False
            elif line.rstrip().endswith("Loaded addons:"):
                loaded.clear()
                reading_loaded = True
            elif match := re.search(r"gproj: '(.+?)' guid: '([^']+)'", line):
                if reading_loaded:
                    loaded[match[1]] = match[2]
                else:
                    available[match[1]] = "(packed)" in line
            else:
                reading_loaded = False
            if match := re.search(r"\bversion (\d[\w.]*) built", line):
                version = match[1]
    active = next((p for p, packed in available.items() if not packed and (not loaded or p in loaded)), None)
    return version, active, tuple((p, guid, available.get(p)) for p, guid in loaded.items())


def session_facts() -> tuple:
    log = console_log()
    if log:
        stat = log.stat()
        return _read_session(log, stat.st_mtime_ns, stat.st_size)
    return None, None, ()


def open_project_dir() -> Path | None:
    project = session_facts()[1]
    if project:
        root = Path(project).parent
        return root if root.is_dir() else None
    return None


def mod_dir() -> Path:
    """The mod being worked on: ENFUSION_MOD_DIR, else the project Workbench last opened,
    else the most recently changed addon."""
    if configured := os.environ.get("ENFUSION_MOD_DIR"):
        return Path(configured)
    if project := open_project_dir():
        return project
    addons = PROFILE_DIR / "addons"
    projects = sorted(
        (gproj.parent for gproj in addons.glob("*/*.gproj")), key=lambda p: p.stat().st_mtime, reverse=True
    )
    if not projects:
        raise ToolError(f"No mod with a .gproj file found in {addons}. Set ENFUSION_MOD_DIR to your mod folder.")
    return projects[0]


def mod_file(path: str) -> Path:
    """A file inside the mod folder; refuses paths that escape it."""
    root = mod_dir().resolve()
    target = (root / path).resolve()
    if not target.is_relative_to(root):
        raise ToolError(f"'{path}' is outside the mod folder {root}.")
    if not target.is_file():
        raise ToolError(f"No file '{path}' in {root}. Use mod_list_files to see what exists.")
    return target


def tools_dir() -> Path:
    """Arma Reforger Tools: ENFUSION_TOOLS_DIR, else Steam's default path, else where Workbench's log says it ran."""
    if configured := os.environ.get("ENFUSION_TOOLS_DIR"):
        return Path(configured)
    log = console_log()
    if not DEFAULT_TOOLS_DIR.is_dir() and log:
        with log.open(encoding="utf-8", errors="replace") as lines:
            for line in lines:
                if match := re.search(r"Current working directory: '(.+?)[\\/]Workbench[\\/]?'", line):
                    return Path(match.group(1))
    return DEFAULT_TOOLS_DIR


_api_docs: ApiDocs | None = None


def index_context() -> dict:
    version, active, projects = session_facts()
    try:
        root = mod_dir().resolve()
        gproj = next(root.glob("*.gproj"), None)
    except ToolError:
        root = gproj = None
    return {"schema": 2, "game_version": version, "project": str(root) if root else None, "active": active,
            "session_without_load_list": str(console_log()) if not projects else None,
            "project_hash": hashlib.sha256(gproj.read_bytes()).hexdigest() if gproj else None,
            "loaded_projects": [list(p) for p in projects]}


def script_index_path(context: dict) -> Path | None:
    if not context["game_version"] or not context["project_hash"] or not context["active"]:
        return None
    key = hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()[:24]
    return CACHE_DIR / f"scripts-{context['game_version']}-{key}.sqlite3"


def api_docs() -> ApiDocs:
    global _api_docs
    context = index_context()
    catalog = read_catalog(script_index_path(context), context)
    docs_dir = tools_dir() / "Workbench" / "docs"
    if _api_docs is None or _api_docs.docs_dir != docs_dir:
        _api_docs = ApiDocs(docs_dir, catalog)
        if not _api_docs.html_dirs:
            _api_docs = None
            raise ToolError(f"No API docs found in {docs_dir}. Set ENFUSION_TOOLS_DIR to your Arma Reforger Tools folder.")
    elif _api_docs.scripts is not catalog:
        _api_docs.attach_scripts(catalog)
    return _api_docs


# --- Live Workbench (NET API) ---------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
async def wb_status() -> dict[str, Any]:
    """Check that Workbench is running and reachable, and whether its scripts compiled.
    Call this first: every other wb_* tool needs Workbench open with the NET API on."""
    return await call_workbench("IsWorkbenchRunning")


@mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False})
async def wb_open_resource(
    resource_name: Annotated[
        str,
        Field(
            description="Resource to open, as shown in Workbench's Resource Browser, "
            "e.g. 'Prefabs/Weapons/Rifles/M16/Rifle_M16A2.et' or 'Worlds/MyWorld.ent'"
        ),
    ],
) -> dict[str, Any]:
    """Open a resource (prefab, world, config, script...) in its Workbench editor."""
    return await call_workbench("OpenResource", {"ResourceName": resource_name})


def mod_project_id(root: Path) -> str | None:
    """The ID from the mod's .gproj, which ValidateScripts reports as an entry's "addon"."""
    for gproj in root.glob("*.gproj"):
        if match := re.search(r'\bID\s+"([^"]+)"', gproj.read_text(encoding="utf-8", errors="replace")):
            return match.group(1)
    return None


@mcp.tool(annotations=READ_ONLY)
async def wb_diagnostics() -> dict[str, Any]:
    """Inspect the NET API, the project and dependencies recorded on disk, bridge revisions and offline index.
    The live status comes from Workbench. Paths, project selection and bridge revisions come from local files."""
    context = index_context()
    active = open_project_dir()
    root = Path(context["project"]) if context["project"] else None
    manifest = next(root.glob("*.gproj"), None) if root else None
    dependencies = None
    if manifest:
        body = manifest.read_text(encoding="utf-8", errors="replace")
        block = re.search(r"\bDependencies\s*\{([^}]*)\}", body)
        dependencies = re.findall(r'"([^"]+)"', block[1]) if block else []
    bridges = {}
    for bundled in sorted(Path(__file__).with_name("bridge").glob("RadioCheck_*.c")):
        installed = active / "Scripts" / "WorkbenchGame" / "RadioCheck" / bundled.name if active else None
        expected = hashlib.sha256(bundled.read_text(encoding="utf-8-sig").encode()).hexdigest()
        actual = None
        if installed and installed.is_file():
            actual = hashlib.sha256(installed.read_text(encoding="utf-8-sig", errors="replace").encode()).hexdigest()
        bridges[bundled.name] = {"bundled_sha256": expected, "project_sha256": actual,
                                 "status": ("matches" if expected == actual else "differs") if actual else "not_at_install_path"}
    path = script_index_path(context)
    try:
        live = {"reachable": True, **await workbench.call("IsWorkbenchRunning")}
    except WorkbenchError as e:
        live = {"reachable": False, "error": str(e)}
    return {"workbench": live, "profile": str(PROFILE_DIR), "console_log": str(console_log()) if console_log() else None,
            "game_version": context["game_version"], "project_from_log": str(active) if active else None,
            "selected_project": str(manifest) if manifest else None, "declared_dependencies": dependencies,
            "loaded_projects_from_log": [{"path": p, "guid": guid, "packed": packed}
                                         for p, guid, packed in context["loaded_projects"]],
            "bridge_sources": bridges, "compiled_bridge_revisions": "unknown",
            "cache": {"expected_path": str(path) if path else None, "valid": read_catalog(path, context) is not None}}


def dedupe(entries: list[dict]) -> list[dict]:
    """ValidateScripts can report the same problem more than once."""
    seen, unique = set(), []
    for entry in entries:
        key = (entry.get("error"), entry.get("file"), entry.get("line"))
        if key not in seen:
            seen.add(key)
            unique.append(entry)
    return unique


@mcp.tool(annotations=READ_ONLY)
async def wb_validate_scripts(
    configuration: Annotated[
        str, Field(description="Script configuration from project settings: WORKBENCH, PC, PLAYSTATION, XBOX...")
    ] = "WORKBENCH",
    scope: Annotated[
        Literal["mod", "all"], Field(description="mod = only your mod's problems (others are counted); all = everything")
    ] = "mod",
    include_warnings: Annotated[bool, Field(description="Also return warnings")] = True,
    limit: Annotated[int, Field(description="Maximum errors/warnings to return", ge=1, le=500)] = 50,
) -> dict[str, Any]:
    """Compile-check the project's scripts and return errors and warnings with file and line.
    By default only lists problems in your own mod; base-game ones are just counted.
    Use after editing .c script files to see whether they compile."""
    result = await call_workbench("ValidateScripts", {"Configuration": configuration})
    errors, warnings = dedupe(result.get("Errors", [])), dedupe(result.get("Warnings", []))
    summary: dict[str, Any] = {"success": result.get("Success", not errors)}
    if scope == "mod":
        try:
            root = mod_dir().resolve()
        except ToolError:
            root = None
            summary["note"] = "Couldn't tell which mod is yours, so this shows everything."
        if root:
            project_id = mod_project_id(root)

            def is_own(entry: dict) -> bool:
                if project_id and entry.get("addon") == project_id:
                    return True
                return bool(entry.get("fileAbs")) and Path(entry["fileAbs"]).resolve().is_relative_to(root)

            own_errors, own_warnings = [e for e in errors if is_own(e)], [w for w in warnings if is_own(w)]
            summary.update(mod=project_id or root.name,
                           other_errors=len(errors) - len(own_errors), other_warnings=len(warnings) - len(own_warnings))
            if own_errors and len(own_errors) < len(errors):
                summary["note"] = ("Errors outside your mod are often knock-on effects of your own errors. "
                                   "Fix yours first, then validate again.")
            elif len(errors) > len(own_errors):
                summary["note"] = "Your mod has no errors, but other scripts do. Use scope='all' to see them."
            errors, warnings = own_errors, own_warnings
    summary.update(error_count=len(errors), warning_count=len(warnings), errors=errors[:limit])
    if include_warnings:
        summary["warnings"] = warnings[:limit]
    return summary


@mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False})
async def wb_reload_scripts() -> dict[str, Any]:
    """Recompile and reload the open project's scripts without restarting Workbench.
    Use after adding or editing .c files, including new NET API handlers like the bridge.
    It also reloads the world open in the World Editor, which clears that world's undo history, map_* edits
    included. If the world has unsaved changes, Workbench first asks whether to save them and waits for an answer."""
    try:
        await slow_workbench.call("ReloadScripts")
    except WorkbenchError as e:
        if "did not answer" in str(e):
            raise ToolError(
                "Workbench didn't finish reloading within 30 seconds. Reloading scripts also reloads the world open in "
                "the World Editor, and if it has unsaved changes Workbench asks whether to save them and waits. "
                "Ask the user to check Workbench."
            ) from None
        hint = " Run wb_validate_scripts to see the errors." if "Compilation failed" in str(e) else ""
        raise ToolError(f"{e}{hint}") from None
    return {"reloaded": True}


@mcp.tool(annotations=READ_ONLY)
async def wb_radio_check(
    message: Annotated[str, Field(description="Text for Workbench to print to its console and echo back")] = "radio check",
) -> dict[str, Any]:
    """Call the custom RadioCheck_Ping endpoint from bridge/RadioCheck_Ping.c.
    Fails until that script is in the open project and scripts were reloaded."""
    return await call_bridge("RadioCheck_Ping", {"message": message}, "RadioCheck_Ping.c")


@mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False})
async def wb_evaluate_script(
    script: Annotated[
        str,
        Field(description="Enforce Script with an argument-less Main(), e.g. "
                          "'float Main() { return Math.Clamp(5, 0, 1); }'. Main() can return any type; a void "
                          "Main() comes back as \"unknown\". Helper functions and classes can sit alongside it."),
    ],
) -> dict[str, Any]:
    """Compile and run a snippet of Enforce Script inside Workbench. Returns Main()'s value as text plus
    any lines it Print()ed. For quick experiments, e.g. what a method actually returns.
    Needs bridge/RadioCheck_Eval.c in the open project. The snippet can do anything a Workbench script can,
    so keep it read-only unless a change is intended, and avoid long loops: Workbench freezes until it ends."""
    log = console_log()
    log_size = log.stat().st_size if log else 0
    reply = await call_bridge("RadioCheck_Eval", {"script": script}, "RadioCheck_Eval.c")
    result: dict[str, Any] = {
        "compiled": bool(reply.get("compiled")),
        "called": bool(reply.get("called")),
        "result": reply.get("result", ""),
    }
    if error := reply.get("error"):
        result["error"] = error
    if not result["compiled"]:
        line = int(reply.get("errorLine") or 0)  # Workbench counts lines from 0
        if line >= script.count("\n") + 1:  # past the snippet: the error is in the wrapper the bridge appends
            result["error"] = f"{error} (the snippet needs an argument-less Main() function)"
        else:
            result["error_line"] = line + 1
    if log:
        await asyncio.sleep(0.2)  # give Workbench a moment to flush its console log
        with log.open("rb") as f:
            f.seek(log_size)
            printed = f.read().decode("utf-8", errors="replace").splitlines()
        if printed:
            result["printed"] = printed[-50:]
    return result


# --- The game's own files (through Workbench and bridge/RadioCheck_Files.c) ----------------

GAME_CHUNK_BYTES = 150_000  # per call; Workbench drops replies over 512 KB, and JSON escaping adds some
GAME_MAX_BYTES = 5_000_000
RESOURCE_GUID = re.compile(r"^\{[0-9A-Fa-f]{16}\}")
FILE_SEARCH_BUSY = (
    "The first file search in a Workbench session makes Workbench ask 'Script Authorization Required', and it "
    "waits until someone clicks Allow, so ask the user to check Workbench. A very large folder can also take "
    "longer than 10 seconds: try a smaller one."
)


def game_path(path: str) -> str:
    """A path on the game's file systems. 'Game/X.c', as docs_class reports it, becomes 'scripts/Game/X.c',
    and a resource name's {GUID} prefix is dropped."""
    path = RESOURCE_GUID.sub("", path.strip().replace("\\", "/")).lstrip("/")
    file_system, colon, rest = path.partition(":")
    if colon and file_system.startswith("$"):  # '$ArmaReforger:scripts/...' looks in that file system only
        return f"{file_system}:{game_path(rest)}"
    if colon or ".." in path.split("/"):
        raise ToolError(f"'{path}' isn't a path in the game's data. Use paths like 'scripts/Game/...' or "
                        "'Prefabs/...'. For files in your mod folder, mod_read_file works too.")
    if path.lower().endswith(".c") and not path.lower().startswith("scripts/"):
        path = "scripts/" + path
    return path


async def find_game_files(folder: str, extension: str, contains: str | None, limit: int) -> dict:
    return await call_bridge(
        "RadioCheck_FindFiles",
        {"path": folder, "extension": extension, "contains": contains or "", "limit": limit},
        "RadioCheck_Files.c",
        FILE_SEARCH_BUSY,
    )


async def resolve_game_file(path: str) -> tuple[str, str | None]:
    """The file to read, plus the class it was found from when path is a class name."""
    name = path.strip()
    if not re.fullmatch(r"[A-Za-z_]\w*", name):
        return game_path(name), None
    docs = None
    try:
        docs = api_docs()
    except ToolError:
        pass  # no docs installed: search the scripts instead
    if docs and (doc := docs.class_doc(name)) and doc.script:
        return game_path(doc.script), doc.name
    # Not in the docs (a mod's class, or an undocumented one): look for a script named after it
    found = await find_game_files("scripts/", ".c", f"/{name}.c", 20)
    exact = [f for f in found.get("files", []) if f.lower().endswith(f"/{name.lower()}.c")]
    if exact:
        return exact[0], name
    similar = ", ".join(docs.similar_classes(name)) if docs else ""
    raise ToolError(f"No class or script named '{name}'."
                    + (f" Similar classes: {similar}." if similar else "")
                    + " Try docs_search or game_list_files.")


async def read_game_text(path: str) -> str:
    """The whole file, fetched in chunks that end on line breaks."""
    chunks, offset = [], 0
    while True:
        reply = await call_bridge(
            "RadioCheck_ReadFile", {"path": path, "offset": offset, "maxBytes": GAME_CHUNK_BYTES}, "RadioCheck_Files.c"
        )
        if not reply.get("found"):
            raise ToolError(f"No file '{path}' in the game's data. Use game_list_files to find it.")
        if reply.get("binary"):
            raise ToolError(f"'{path}' is a binary file, not text.")
        size = int(reply.get("size") or 0)
        if size > GAME_MAX_BYTES:
            raise ToolError(f"'{path}' is {size:,} bytes. game_read_file reads files up to {GAME_MAX_BYTES:,} bytes.")
        content = reply.get("content", "")
        chunks.append(content)
        next_offset = int(reply.get("nextOffset") or 0)
        if next_offset == size:
            break
        if not content or not offset < next_offset < size:
            raise ToolError(f"Workbench returned an incomplete chunk of '{path}' at byte {offset}.")
        offset = next_offset
    return "".join(chunks)


@mcp.tool(annotations=READ_ONLY)
async def game_read_file(
    path: Annotated[
        str,
        Field(description="A class name such as 'SCR_CharacterDamageManagerComponent'; the script path docs_class "
                          "reports, e.g. 'Game/Components/Damage/SCR_CharacterDamageManagerComponent.c'; or any path "
                          "in the game's data, e.g. 'Prefabs/Characters/Core/Character_Base.et' (a {GUID} prefix is "
                          "fine). Start with '$ArmaReforger:' to read the base game's copy of a file your mod overrides."),
    ],
    start_line: Annotated[int, Field(ge=1, description="First line to show")] = 1,
    max_lines: Annotated[int, Field(ge=1, le=5000, description="How many lines to show")] = 400,
    find: Annotated[
        str | None,
        Field(description="Jump to the first line at or after start_line that contains this text (case-insensitive), "
                          "e.g. 'void OnDamage'. All matching line numbers are listed too."),
    ] = None,
) -> dict[str, Any]:
    """Read a file from the game itself, as Workbench loads it: base-game and engine scripts, prefabs, configs and
    any loaded mod's files. Use it to see how Bohemia implemented a class or method before calling or overriding it.
    Lines come numbered. Needs bridge/RadioCheck_Files.c in the open project."""
    resolved, from_class = await resolve_game_file(path)
    lines = (await read_game_text(resolved)).splitlines()
    result: dict[str, Any] = {"path": resolved}
    if from_class:
        result["class"] = from_class
    result["total_lines"] = len(lines)
    start = start_line
    if find:
        needle = find.lower()
        matches = [n for n, line in enumerate(lines, 1) if needle in line.lower()]
        result.update(match_count=len(matches), matches=matches[:100])
        following = [n for n in matches if n >= start_line]
        if not following:
            where = f" at or after line {start_line}" if start_line > 1 else ""
            result["note"] = f"No line{where} contains '{find}'."
            return result
        # Start a few lines above, where the comment describing a method usually is, but keep the match in view
        start = max(1, following[0] - min(3, max_lines - 1))
    if start > len(lines):
        result["note"] = f"The file has {len(lines)} lines."
        return result
    window = lines[start - 1 : start - 1 + max_lines]
    end = start + len(window) - 1
    width = len(str(end))
    result.update(
        start_line=start,
        end_line=end,
        content="\n".join(f"{n:>{width}}\t{line}" for n, line in enumerate(window, start)),
    )
    if end < len(lines):
        result["more"] = f"Lines {end + 1}-{len(lines)} not shown. Pass start_line={end + 1} to continue."
    return result


@mcp.tool(annotations=READ_ONLY)
async def game_list_files(
    folder: Annotated[
        str,
        Field(description="Folder in the game's data, e.g. 'scripts/Game/Components', 'Prefabs/Weapons' or 'Configs'. "
                          "Subfolders are searched too."),
    ] = "scripts/Game",
    extension: Annotated[
        str, Field(description="Only files with this extension, e.g. '.c', '.et', '.conf'. Empty for all files and folders.")
    ] = ".c",
    contains: Annotated[str | None, Field(description="Only paths containing this text (case-insensitive), e.g. 'DamageManager'")] = None,
    limit: Annotated[int, Field(ge=1, le=2000)] = 200,
) -> dict[str, Any]:
    """List files in the game's data and every loaded mod, subfolders included, grouped by the file system they
    come from ('ArmaReforger' is the base game; a mod shows up under its project ID). A path listed under more
    than one is a file a mod overrides. The first search in a Workbench session makes Workbench ask
    'Script Authorization Required', and someone has to click Allow. Needs bridge/RadioCheck_Files.c."""
    folder = game_path(folder).rstrip("/")
    if not folder or folder.endswith(":"):
        raise ToolError("Pick a folder, e.g. 'scripts/Game' or 'Prefabs'. Searching every file in the game "
                        "keeps Workbench busy for a minute or more.")
    extension = extension.strip()
    if extension and not extension.startswith("."):
        extension = "." + extension
    reply = await find_game_files(folder + "/", extension, contains, limit)
    files, file_systems = reply.get("files", []), reply.get("fileSystems", [])
    by_file_system: dict[str, list[str]] = {}
    for file, file_system in zip(files, file_systems):
        by_file_system.setdefault(file_system or "unknown", []).append(file)
    result: dict[str, Any] = {
        "folder": folder,
        "total": reply.get("total", len(files)),
        "returned": len(files),
        "truncated": bool(reply.get("truncated")),
        "files_by_file_system": by_file_system,
    }
    if overridden := sorted(path for path, count in Counter(files).items() if count > 1):
        result["overridden"] = overridden
    if folders := reply.get("folders"):
        result["folders"] = folders
    if result["truncated"]:
        result["note"] = "More match than were returned. Narrow it with contains or a deeper folder, or raise limit."
    return result


# --- The map in the World Editor (through bridge/RadioCheck_Map.c) --------------------------

MAP_BRIDGE = "RadioCheck_Map.c"
NO_WORLD = "No world is open in Workbench's World Editor. Open one there first."
ENTITY_ID = re.compile(r"0x([0-9A-Fa-f]{8})([0-9A-Fa-f]{8})")
EDIT = {"readOnlyHint": False, "openWorldHint": False}
UNDO_NOTE = ("Undo it in the World Editor with Edit > Undo; Ctrl+Z works too when the World Editor window has focus. "
             "Reloading scripts reloads the world, which clears the undo history. Save the world in Workbench to keep the change.")
ENTITY_PARAM = Field(description="An entity's name, or its ID from map_find_entities (like '0x0000000100000002') "
                                 "for entities without a name")


def signed32(value: int) -> int:
    return value - (1 << 32) if value >= 1 << 31 else value


def entity_ref(entity: str) -> tuple[str, int, int]:
    """The bridge looks entities up by name, or by ID when the name is empty."""
    entity = entity.strip()
    if match := ENTITY_ID.fullmatch(entity):
        return "", signed32(int(match[1], 16)), signed32(int(match[2], 16))
    if not entity:
        raise ToolError("Give an entity's name, or its ID from map_find_entities.")
    return entity, 0, 0


def entity_fields(entity: str) -> dict:
    name, id_hi, id_lo = entity_ref(entity)
    return {"entity": name, "idHi": id_hi, "idLo": id_lo}


def entities_fields(entities: list[str]) -> dict:
    refs = [entity_ref(entity) for entity in entities]
    return {"entities": [r[0] for r in refs], "idHi": [r[1] for r in refs], "idLo": [r[2] for r in refs]}


def vector_text(values: list[float]) -> str:
    return " ".join(f"{v:g}" for v in values)


def parse_vector(text: str) -> list[float]:
    try:
        return [round(float(v), 3) for v in text.split()]
    except ValueError:
        return []


async def call_map(api_func: str, params: dict) -> dict:
    reply = await call_bridge(api_func, params, MAP_BRIDGE)
    if not reply.get("open"):
        raise ToolError(NO_WORLD)
    return reply


def entity_rows(reply: dict) -> list[dict]:
    columns = [reply.get(key, []) for key in ("ids", "names", "classes", "prefabs", "positions", "layers")]
    rows = []
    for entity_id, name, class_name, prefab, position, layer in zip(*columns):
        row = {"id": entity_id, "name": name, "class": class_name, "prefab": prefab,
               "position": parse_vector(position), "layer": layer}
        rows.append({k: v for k, v in row.items() if v not in ("", [])})
    return rows


@mcp.tool(annotations=READ_ONLY)
async def map_status() -> dict[str, Any]:
    """What Workbench's World Editor has open: the world file, how many entities it has, how many are selected,
    the layer new entities go into, and the terrain's extent. Needs bridge/RadioCheck_Map.c."""
    reply = await call_bridge("RadioCheck_MapInfo", {}, MAP_BRIDGE)
    if not reply.get("open"):
        return {"open": False, "note": NO_WORLD}
    mode = "play" if reply.get("gameMode") else "prefab edit" if reply.get("prefabEditMode") else "edit"
    result: dict[str, Any] = {
        "open": True,
        "world": reply.get("world", ""),
        "mode": mode,
        "entity_count": reply.get("entityCount", 0),
        "selected_count": reply.get("selectedCount", 0),
        "active_layer": reply.get("activeLayer", ""),
    }
    if reply.get("hasTerrain"):
        result["terrain"] = {"min": parse_vector(reply.get("terrainMin", "")),
                             "max": parse_vector(reply.get("terrainMax", ""))}
    if mode == "play":
        result["note"] = "The World Editor is in play mode. Stop it before editing the map."
    return result


@mcp.tool(annotations=READ_ONLY)
async def map_find_entities(
    name: Annotated[str | None, Field(description="Only entities whose name contains this (case-insensitive)")] = None,
    type: Annotated[
        str | None,
        Field(description="Only entities whose class or prefab contains this, e.g. 'Rifle_M16', 'Building' or 'SCR_AIGroup'"),
    ] = None,
    near: Annotated[
        list[float] | None,
        Field(description="Only entities near this point: [x, y, z], or [x, z] to measure along the ground", min_length=2, max_length=3),
    ] = None,
    radius: Annotated[float, Field(gt=0, description="Distance from 'near' in meters")] = 50,
    selected_only: Annotated[bool, Field(description="Only look at what's selected in the World Editor")] = False,
    limit: Annotated[int, Field(ge=1, le=1000)] = 50,
) -> dict[str, Any]:
    """Find entities in the world open in the World Editor, with their ID, name, class, prefab, position and layer.
    Use the ID (or name) with map_get_entity, map_set_property, map_select or map_delete_entities.
    Needs bridge/RadioCheck_Map.c."""
    params: dict[str, Any] = {
        "name": (name or "").lower(), "type": (type or "").lower(), "useNear": near is not None,
        "near": "", "nearXZ": False, "radius": radius, "selectedOnly": selected_only, "limit": limit,
    }
    if near is not None:
        params["nearXZ"] = len(near) == 2
        params["near"] = vector_text([near[0], 0, near[1]] if len(near) == 2 else near)
    reply = await call_map("RadioCheck_MapFind", params)
    entities = entity_rows(reply)
    result: dict[str, Any] = {"total": reply.get("total", len(entities)), "scanned": reply.get("scanned", 0),
                              "returned": len(entities), "truncated": bool(reply.get("truncated")), "entities": entities}
    if result["truncated"]:
        result["note"] = "More entities match. Narrow it with name, type or near, or raise limit."
    return result


@mcp.tool(annotations=READ_ONLY)
async def map_get_entity(
    entity: Annotated[str, ENTITY_PARAM],
    all_properties: Annotated[
        bool, Field(description="Also list inherited and default values, not just explicitly set ones")
    ] = False,
) -> dict[str, Any]:
    """Show one entity in the open world: class, prefab, position, layer, parent, and its properties and its
    components' properties. By default only explicitly set values are listed, not class defaults: for the entity,
    the ones set in the map; for its components, the ones the map or the prefab sets. Property names are what
    map_set_property takes. Needs bridge/RadioCheck_Map.c."""
    reply = await call_map("RadioCheck_MapEntity", {**entity_fields(entity), "allProperties": all_properties})
    if not reply.get("found"):
        raise ToolError(f"No entity '{entity}' in the open world. Use map_find_entities to look it up.")
    blocks: dict[str, dict[str, Any]] = {"": {"properties": {}}}
    for index, class_name in enumerate(reply.get("components", [])):
        blocks[f"{class_name}#{index}"] = {"component": class_name, "properties": {}}
    rows = zip(reply.get("propOwners", []), reply.get("propNames", []), reply.get("propValues", []),
               reply.get("propSetHere", []))
    for owner, prop, value, set_here in rows:
        if not set_here and value == "":
            continue  # unset script-event slots (EOnFrame, _WB_...) and empty strings only add noise
        block = blocks.setdefault(owner, {"component": owner, "properties": {}})
        block["properties"][prop] = value
        if all_properties and set_here:
            block.setdefault("set_on_this_entity", []).append(prop)
    entity_block = blocks.pop("")
    result: dict[str, Any] = {
        "id": reply.get("id"), "name": reply.get("name"), "class": reply.get("className"),
        "prefab": reply.get("prefab"), "position": parse_vector(reply.get("position", "")),
        "layer": reply.get("layer"), "parent": reply.get("parent"), "children": reply.get("children", 0),
        **entity_block, "components": list(blocks.values()),
    }
    if reply.get("truncated"):
        result["note"] = "Too many properties to list them all. The rest were left out."
    return {k: v for k, v in result.items() if v not in ("", None)}


@mcp.tool(annotations={**EDIT, "destructiveHint": False, "idempotentHint": False})
async def map_create_entity(
    prefab: Annotated[
        str,
        Field(description="A prefab, e.g. 'Prefabs/Vehicles/Wheeled/M151A2/M151A2.et' (the {GUID} is looked up if "
                          "missing), or an entity class such as 'GenericEntity'"),
    ],
    position: Annotated[
        list[float],
        Field(description="Where to put it: [x, y, z], or [x, z] to put it on the ground there", min_length=2, max_length=3),
    ],
    angles: Annotated[
        list[float] | None, Field(description="Rotation in degrees: [pitch, yaw, roll]", min_length=3, max_length=3)
    ] = None,
    name: Annotated[str, Field(description="Name for the new entity; empty leaves it unnamed")] = "",
    on_ground: Annotated[bool, Field(description="Snap the height to the terrain at x, z")] = False,
) -> dict[str, Any]:
    """Place a new entity in the world open in the World Editor, in its current layer. It is one undo step,
    labelled 'Radio Check: create entity': Edit > Undo in the World Editor removes it. The world isn't saved;
    save it in Workbench to keep the change. Needs bridge/RadioCheck_Map.c."""
    if len(position) == 2:
        position, on_ground = [position[0], 0, position[1]], True
    reply = await call_map("RadioCheck_MapCreate", {
        "prefab": prefab.strip().replace("\\", "/").lstrip("/"), "name": name, "position": vector_text(position),
        "angles": vector_text(angles or [0, 0, 0]), "onGround": on_ground,
    })
    if not reply.get("created"):
        raise ToolError(reply.get("error") or f"The World Editor couldn't create '{prefab}'.")
    rows = entity_rows(reply)
    return {"created": True, "entity": rows[0] if rows else {}, "note": UNDO_NOTE}


@mcp.tool(annotations={**EDIT, "destructiveHint": True, "idempotentHint": True})
async def map_set_property(
    entity: Annotated[str, ENTITY_PARAM],
    property: Annotated[
        str,
        Field(description="Property name as map_get_entity lists it, e.g. 'coords' ('x y z') to move an entity, "
                          "'angles' ('pitch yaw roll' in degrees) to turn it, 'scale', or a component property"),
    ],
    value: Annotated[
        str, Field(description="The new value as text: '12.5', 'true', 'x y z' for vectors, '{GUID}Path.et' for resources")
    ],
    component: Annotated[
        str | None, Field(description="Component class that has the property, e.g. 'MeshObject'; leave out for the entity's own")
    ] = None,
) -> dict[str, Any]:
    """Change one property of an entity in the world open in the World Editor, the same way the Object
    Properties panel does. Returns the old and new value. It is one undo step: Edit > Undo in the World Editor
    reverts it. The world isn't saved; save it in Workbench to keep the change. Needs bridge/RadioCheck_Map.c."""
    reply = await call_map("RadioCheck_MapSet", {
        **entity_fields(entity), "component": component or "", "property": property, "value": value,
    })
    if not reply.get("found"):
        raise ToolError(f"No entity '{entity}' in the open world. Use map_find_entities to look it up.")
    if error := reply.get("error"):
        raise ToolError(f"{error} Use map_get_entity with all_properties=true to see the property names and values.")
    return {"changed": True, "property": property, "old_value": reply.get("oldValue"), "new_value": reply.get("newValue"),
            "note": UNDO_NOTE}


@mcp.tool(annotations={**EDIT, "destructiveHint": True, "idempotentHint": False})
async def map_delete_entities(
    entities: Annotated[list[str], Field(description="Names or IDs of the entities to delete", min_length=1, max_length=500)],
) -> dict[str, Any]:
    """Delete entities from the world open in the World Editor. All of them go in one undo step: Edit > Undo in
    the World Editor brings them back. The world isn't saved; save it in Workbench to keep the change.
    Needs bridge/RadioCheck_Map.c."""
    reply = await call_map("RadioCheck_MapDelete", entities_fields(entities))
    if error := reply.get("error"):
        raise ToolError(error)
    missing = [entities[i] for i in reply.get("missing", []) if 0 <= i < len(entities)]
    if not reply.get("done"):
        raise ToolError(f"Nothing was deleted. Not found: {', '.join(missing) or 'the World Editor refused'}.")
    result: dict[str, Any] = {"deleted": reply["done"], "note": UNDO_NOTE}
    if missing:
        result["not_found"] = missing
    return result


@mcp.tool(annotations={**EDIT, "destructiveHint": False, "idempotentHint": True})
async def map_select(
    entities: Annotated[list[str], Field(description="Names or IDs to select; an empty list clears the selection", max_length=500)],
    focus: Annotated[bool, Field(description="Move the World Editor camera to look at the first one")] = True,
) -> dict[str, Any]:
    """Select entities in the World Editor, replacing the current selection, and optionally point the camera
    at the first one. Use it to show the user an entity you found. Doesn't change the world.
    Needs bridge/RadioCheck_Map.c."""
    reply = await call_map("RadioCheck_MapSelect", {**entities_fields(entities), "focus": focus})
    missing = [entities[i] for i in reply.get("missing", []) if 0 <= i < len(entities)]
    result: dict[str, Any] = {"selected": reply.get("done", 0)}
    if missing:
        result["not_found"] = missing
    return result


# --- Mod files and logs (no Workbench needed) --------------------------------------------


@mcp.tool(annotations=READ_ONLY)
def mod_list_files(
    pattern: Annotated[str, Field(description="Glob relative to the mod folder, e.g. '**/*.c' or 'Prefabs/**/*.et'")] = "**/*",
    limit: Annotated[int, Field(ge=1, le=2000)] = 200,
) -> dict[str, Any]:
    """List files in the mod (addon) folder."""
    root = mod_dir()
    files = sorted(p.relative_to(root).as_posix() for p in root.glob(pattern) if p.is_file())
    return {"mod_dir": str(root), "total": len(files), "files": files[:limit], "truncated": len(files) > limit}


@mcp.tool(annotations=READ_ONLY)
def mod_read_file(
    path: Annotated[str, Field(description="File path relative to the mod folder, e.g. 'Scripts/Game/MyComponent.c'")],
    max_chars: Annotated[int, Field(ge=1, le=200_000)] = 50_000,
) -> str:
    """Read a text file from the mod folder (scripts, prefabs, configs, .gproj)."""
    text = mod_file(path).read_text(encoding="utf-8", errors="replace")
    if len(text) > max_chars:
        return text[:max_chars] + f"\n\n[truncated: showing {max_chars} of {len(text)} characters]"
    return text


@mcp.tool(annotations=READ_ONLY)
def wb_read_log(
    log: Annotated[
        Literal["console", "error", "script"], Field(description="error = warnings/errors, script = compile output")
    ] = "error",
    tail_lines: Annotated[int, Field(ge=1, le=5000)] = 100,
    contains: Annotated[str | None, Field(description="Only keep lines containing this text (case-insensitive)")] = None,
) -> str:
    """Read the end of a log from the latest Workbench session. Works with Workbench closed."""
    session = latest_log_session()
    if not session:
        raise ToolError(f"No Workbench logs found in {PROFILE_DIR / 'logs'}.")
    log_file = session / f"{log}.log"
    if not log_file.is_file():
        raise ToolError(f"The latest session ({session.name}) has no {log}.log. Try log='console'.")
    lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
    if contains:
        lines = [line for line in lines if contains.lower() in line.lower()]
    return f"{log_file}\n" + "\n".join(lines[-tail_lines:])


# --- API docs (installed with Arma Reforger Tools, no Workbench needed) --------------------


@mcp.tool(annotations=READ_ONLY)
def docs_search(
    query: Annotated[
        str,
        Field(description="A name or part of one, e.g. 'RandomFloat' or 'SCR_Character'. "
                          "'Math.Clamp' searches the members of matching classes only."),
    ],
    kind: Annotated[
        Literal["any", "class", "method", "variable", "enum", "enum value", "typedef"], Field(description="Kind of symbol")
    ] = "any",
    limit: Annotated[int, Field(ge=1, le=200)] = 30,
) -> dict[str, Any]:
    """Search the Enforce Script API docs installed with Arma Reforger Tools, which match your Workbench version.
    Use before writing code to find the real names of classes, methods and enums. Results with api 'script' are
    missing from the HTML docs and come from the game's own scripts (after docs_index_scripts has run once)."""
    total, hits = api_docs().search(query, kind, limit)
    return {
        "total": total,
        "results": [
            {k: v for k, v in {"name": s.name, "kind": s.kind, "class": s.scope, "signature": s.detail,
                               "api": s.api, "source": s.page if s.api == "script" else None}.items() if v}
            for s in hits
        ],
    }


@mcp.tool(annotations=READ_ONLY)
def game_search_source(
    query: Annotated[str, Field(min_length=1, max_length=512, description="Literal text, e.g. a method call or class name")],
    scope: Literal["all", "mod", "indexed"] = "all",
    path_contains: Annotated[str, Field(description="Optional substring of the path or $fileSystem prefix")] = "",
    limit: Annotated[int, Field(ge=1, le=200)] = 30,
) -> dict[str, Any]:
    """Search Enforce Script source text across current mod files on disk and indexed game/add-on files.
    Returns file, 1-based line and excerpt for each matching line. Indexed searches work offline after docs_index_scripts."""
    if not query.strip():
        raise ToolError("Give some non-whitespace text to find.")
    needle, path_filter = query.casefold(), path_contains.replace("\\", "/").casefold()
    hits = []
    notes = []

    def collect(path: str, body: str, origin: str) -> bool:
        for line_number, line in enumerate(body.splitlines(), 1):
            offset = line.casefold().find(needle)
            if offset >= 0:
                if len(hits) == limit:
                    return True
                start = max(0, offset - 100)
                hits.append({"path": path, "line": line_number, "text": line[start:offset + len(query) + 180],
                             "source": origin})
        return False

    truncated = False
    if scope in ("mod", "all"):
        try:
            root = mod_dir().resolve()
            for script in sorted((root / "Scripts").rglob("*.c")):
                relative = script.relative_to(root).as_posix()
                if path_filter in relative.casefold() and script.resolve().is_relative_to(root) and script.is_file():
                    if collect(relative, script.read_text(encoding="utf-8", errors="replace"), "mod"):
                        truncated = True
                        break
        except (ToolError, OSError) as e:
            notes.append(str(e))
    if scope in ("indexed", "all") and not truncated:
        context = index_context()
        path = script_index_path(context)
        if not read_catalog(path, context):
            notes.append("Indexed sources unavailable for this project and version. Run docs_index_scripts in Workbench.")
        else:
            with closing(open_snapshot(path)) as db:
                for name, body in db.execute("SELECT path, body FROM sources ORDER BY path"):
                    if path_filter in name.casefold() and collect(name, body, "indexed"):
                        truncated = True
                        break
    return {"matches": hits, "truncated": truncated, "notes": notes}


@mcp.tool(annotations=READ_ONLY)
def docs_class(
    name: Annotated[str, Field(description="Class name, e.g. 'SCR_CharacterDamageManagerComponent' or 'IEntity'")],
    member_filter: Annotated[str | None, Field(description="Only members whose name contains this text")] = None,
    include_inherited: Annotated[bool, Field(description="Also list members inherited from parent classes")] = False,
    limit: Annotated[int, Field(ge=1, le=1000)] = 150,
) -> dict[str, Any]:
    """Show a class's documented methods and variables with exact signatures, its parent classes,
    and the game script it comes from. Use to confirm names and parameters before calling or overriding.
    Once docs_index_scripts has run, it also lists methods the HTML docs leave out (marked as such) and the
    class's real base-class chain, including engine classes the game docs don't link to."""
    docs = api_docs()
    doc = docs.class_doc(name)
    if not doc:
        similar = ", ".join(docs.similar_classes(name)) or "none"
        raise ToolError(f"No class '{name}' in the API docs. Similar names: {similar}. Try docs_search.")
    members = [m for m in doc.members if include_inherited or not m.inherited_from]
    if member_filter:
        members = [m for m in members if member_filter.lower() in m.name.lower()]
    return {
        "class": doc.name,
        "api": doc.api,
        "script": doc.script,
        "description": doc.description,
        "ancestors": doc.ancestors,
        "own_members": sum(not m.inherited_from for m in doc.members),
        "inherited_members": sum(bool(m.inherited_from) for m in doc.members),
        "members": [{k: v for k, v in asdict(m).items() if v} for m in members[:limit]],
        "truncated": len(members) > limit,
    }


@mcp.tool(annotations=READ_ONLY)
def docs_check_script(
    path: Annotated[str | None, Field(description="Script relative to the mod folder, e.g. 'Scripts/Game/MyComponent.c'")] = None,
    code: Annotated[str | None, Field(description="Enforce Script source to check instead of a file")] = None,
) -> dict[str, Any]:
    """Check a script against the API docs without compiling: base and modded class names, overridden
    methods, and Class.Method() / super.Method() calls. Errors are names that exist nowhere in the docs
    (usually invented); warnings are names that exist, but not on that class's documented chain.
    Once docs_index_scripts has run, it also checks against the game's own scripts, which the HTML docs
    don't fully cover. Run after writing a script, then wb_reload_scripts to let the compiler confirm."""
    if (path is None) == (code is None):
        raise ToolError("Pass either path or code, not both.")
    if path is not None:
        code = mod_file(path).read_text(encoding="utf-8", errors="replace")
    own_classes: dict[str, str | None] = {}
    try:
        for script in mod_dir().glob("Scripts/**/*.c"):
            own_classes.update(script_classes(script.read_text(encoding="utf-8", errors="replace")))
    except ToolError:
        pass  # no mod folder: only the code's own classes count
    own_classes.update(script_classes(code))
    result = check_script(code, api_docs(), own_classes)
    return {"file": path, **result} if path else result


SCRIPT_BATCH_BYTES = 200_000  # per RadioCheck_ReadFiles call, under Workbench's 512 KB reply limit


async def build_script_index(ctx: Context, context: dict, db: sqlite3.Connection) -> ScriptIndex:
    """Read every .c file the game loads, except the open mod's own (those change all the time)."""
    root = Path(context["project"])
    own_mod = mod_project_id(root)
    if not own_mod or root != open_project_dir():
        raise ToolError("The selected mod must match the unpacked project in the Workbench log and have a project ID.")
    entries: list[tuple[str, str]] = []
    skip = 0
    while True:
        reply = await call_bridge(
            "RadioCheck_FindFiles",
            {"path": "scripts/", "extension": ".c", "contains": "", "limit": 3000, "skip": skip},
            "RadioCheck_Files.c", FILE_SEARCH_BUSY,
        )
        files = reply.get("files", [])
        origins = reply.get("fileSystems", [])
        if len(origins) != len(files) or any(not fs for fs in origins):
            raise ToolError("Workbench did not identify the file system for every script. Indexing stopped.")
        page = list(zip(files, origins))
        if skip and page and page == entries[:len(page)]:  # an older bridge ignores 'skip'
            raise ToolError("The RadioCheck_Files.c in your mod is out of date. Copy the new bridge/RadioCheck_Files.c "
                            "over it, then run wb_reload_scripts.")
        entries.extend(page)
        if not reply.get("truncated") or not files:
            break
        skip += len(files) + len(reply.get("folders", []))
    paths = list(dict.fromkeys(f"${fs}:{path}" for path, fs in entries if fs.casefold() != own_mod.casefold()))
    index = ScriptIndex(info={
        "context": context, "game_version": context["game_version"],
        "file_systems": sorted({fs for _, fs in entries if fs != own_mod}),
        "files": len(paths),
    })
    done = 0
    while done < len(paths):
        reply = await call_bridge(
            "RadioCheck_ReadFiles", {"paths": paths[done:done + 600], "maxBytes": SCRIPT_BATCH_BYTES}, "RadioCheck_Files.c"
        )
        handled = int(reply.get("read") or 0)
        if not 0 < handled <= min(600, len(paths) - done):
            raise ToolError(f"Workbench couldn't read {paths[done]}.")
        contents, too_large = reply.get("contents", []), set(reply.get("tooLarge", []))
        if reply.get("missing") or len(contents) != handled:
            raise ToolError("Workbench returned missing scripts in the batch. Check the loaded add-ons and retry.")
        for k in range(handled):
            path = paths[done + k]
            text = await read_game_text(path) if k in too_large else contents[k]
            db.execute("INSERT INTO sources VALUES (?, ?)", (path, text))
            index.add_source(path, text)
        done += handled
        await ctx.report_progress(done, len(paths))
    return index


@mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False})
async def docs_index_scripts(
    ctx: Context,
    rebuild: Annotated[bool, Field(description="Read the scripts again even if this game version is already indexed")] = False,
) -> dict[str, Any]:
    """Read every script the game loads (engine bindings, base game, loaded mods; not your own mod) through
    Workbench, and index their classes, real base classes and methods. From then on docs_search, docs_class and
    docs_check_script also know what the HTML docs leave out, such as WorldEditorAPI.DeleteEntity, and follow
    inheritance from game classes into engine classes. Takes several seconds; the index is saved and reused,
    also with Workbench closed, until the game version changes. Needs bridge/RadioCheck_Files.c, and the first
    file search in a Workbench session makes Workbench ask 'Script Authorization Required'."""
    started = time.perf_counter()
    context = index_context()
    path = script_index_path(context)
    if not path:
        raise ToolError("Cannot identify the game version and project. Check wb_diagnostics and the Workbench profile.")
    index = None if rebuild else read_catalog(path, context)
    cached = index is not None
    if not cached:
        try:
            with rebuild_snapshot(path) as db:
                index = await build_script_index(ctx, context, db)
                if index_context() != context:
                    raise ToolError("Workbench project or version changed during indexing. Retry in the intended project.")
                db.execute("INSERT INTO catalog VALUES (?)", (json.dumps(index.to_json()),))
        except sqlite3.Error as exc:
            raise ToolError(f"Couldn't rebuild the local script database: {exc}") from None
    result: dict[str, Any] = {
        "game_version": context["game_version"],
        "reused_saved_index": cached,
        "files": index.info.get("files", 0),
        "classes": sum(t.kind == "class" for t in index.types.values()),
        "methods": index.method_count(),
        "saved_to": str(path),
    }
    try:
        docs = api_docs()
    except ToolError:
        result["note"] = "No HTML docs found, so there is nothing to compare against."
        return result
    documented = {s.name for s in docs.symbols if s.kind == "class"}
    extra = docs.script_symbols
    missing_methods = [s for s in extra if s.kind == "method" and s.scope in documented]
    examples = sorted(missing_methods, key=lambda s: (s.scope != "WorldEditorAPI", s.scope, s.name))[:10]
    result["not_in_html_docs"] = {
        "classes": sum(s.kind == "class" for s in extra),
        "methods_of_documented_classes": len(missing_methods),
        "methods_of_undocumented_classes": sum(s.kind == "method" and s.scope not in documented for s in extra),
        "examples": [f"{s.scope}.{s.name}" for s in examples],
    }
    result["seconds"] = round(time.perf_counter() - started, 1)
    return result


if __name__ == "__main__":
    mcp.run()
