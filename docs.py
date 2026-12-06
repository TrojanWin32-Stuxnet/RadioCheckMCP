"""Search, read and check against the Enforce Script API docs that ship with Arma Reforger Tools.

The docs are Doxygen HTML in two sets that don't overlap: EnfusionScriptAPI (engine classes such
as IEntity, Math, NetApiHandler) and ArmaReforgerScriptAPIPublic (game classes, mostly SCR_*).
Each set has a search index (html/search/<kind>_N.js) listing every symbol and its page.
Doxygen drops inheritance links that cross between the two sets, so a game class's documented
ancestor chain can stop before its engine base class.

The HTML also leaves members out (WorldEditorAPI.DeleteEntity, for one). A ScriptIndex, parsed from
the script files the game itself loads, fills those gaps when one is attached; its symbols carry
api="script".
"""

import ast
import difflib
import html
import re
from dataclasses import dataclass, field
from pathlib import Path

DOC_SETS = {"game": "ArmaReforgerScriptAPIPublic", "engine": "EnfusionScriptAPI"}
SEARCH_KINDS = {
    "classes": "class",
    "functions": "method",
    "variables": "variable",
    "enums": "enum",
    "enumvalues": "enum value",
    "typedefs": "typedef",
}
UNIVERSAL_CLASSES = ("Class", "Managed")  # every script class inherits Cast, Type, ClassName...
SCRIPT_SECTION = "Not in the HTML docs (read from the game's scripts)"


@dataclass(frozen=True)
class Symbol:
    name: str
    kind: str
    scope: str  # owning class, "" for globals
    api: str
    page: str
    detail: str = ""  # e.g. "RandomFloat(float min, float max)" when the index gives a signature


def _split_scope(label: str) -> tuple[str, str]:
    """'SCR_Math.RandomFloat(float min, float max)' -> ('SCR_Math', 'RandomFloat(float min, float max)').
    The index only qualifies a member like that when its name exists in several classes."""
    qualified = label.split("(", 1)[0]
    if "." not in qualified:
        return label, ""
    scope = qualified.rpartition(".")[0]
    return scope, label[len(scope) + 1:]


@dataclass
class Member:
    name: str
    kind: str
    signature: str
    brief: str = ""
    section: str = ""
    inherited_from: str | None = None
    source: str = ""


@dataclass
class ClassDoc:
    name: str
    api: str
    script: str | None
    description: str
    ancestors: list[str]
    members: list[Member] = field(default_factory=list)


def _text(fragment: str) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", "", fragment)).replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def _member_kind(key: str) -> str:
    if "methods" in key:
        return "method"
    if "attribs" in key:
        return "variable"
    return "type" if "types" in key else "other"


_SEARCH_DATA = re.compile(r"var searchData\s*=\s*(\[.*\])\s*;?\s*$", re.S)

_CLASS_ROW = re.compile(
    r'<tr class="heading">(?P<heading>.*?)</tr>'
    r'|<tr class="inherit_header (?P<inherit_key>\w+)"(?P<inherit_body>.*?)</tr>'
    r'|<tr class="memitem:(?P<item_id>\w+)(?: inherit (?P<item_key>\w+))?"[^>]*>(?P<item>.*?)</tr>'
    r'|<tr class="memdesc:(?P<desc_id>\w+)[^"]*"[^>]*>(?P<desc>.*?)</tr>',
    re.S,
)


def parse_class_page(source: str, name: str, api: str) -> ClassDoc:
    script = re.search(r"generated from the following file:.*?<li>(.*?)</li>", source, re.S)
    details = re.search(r'id="details".*?<div class="textblock">(.*?)</div>', source, re.S)
    doc = ClassDoc(
        name=name,
        api=api,
        script=_text(script.group(1)) if script else None,
        description=_text(details.group(1))[:500] if details else "",
        ancestors=[],
    )
    section, section_kind = "", "other"
    inherited: dict[str, tuple[str, str]] = {}  # inherit key -> (section title, ancestor)
    by_id: dict[str, Member] = {}
    for row in _CLASS_ROW.finditer(source):
        if row["heading"] is not None:
            anchor = re.search(r'<a id="([\w-]+)"', row["heading"])
            section, section_kind = _text(row["heading"]), _member_kind(anchor.group(1) if anchor else "")
        elif row["inherit_key"]:
            title, _, ancestor = _text(row["inherit_body"]).partition(" inherited from ")
            inherited[row["inherit_key"]] = (title, ancestor)
            if ancestor and ancestor not in doc.ancestors:
                doc.ancestors.append(ancestor)
        elif row["item_id"]:
            cells = dict(re.findall(r'<td class="(memItemLeft|memItemRight)"[^>]*>(.*?)</td>', row["item"], re.S))
            right = _text(cells.get("memItemRight", ""))
            member_name = re.match(r"[~\w]+", right)
            if not member_name:
                continue
            signature = re.sub(r"\s+\(", "(", f"{_text(cells.get('memItemLeft', ''))} {right}".strip())
            if row["item_key"]:
                title, ancestor = inherited.get(row["item_key"], ("", None))
                member = Member(member_name.group(), _member_kind(row["item_key"]), signature, "", title, ancestor)
            else:
                member = Member(member_name.group(), section_kind, signature, "", section)
            doc.members.append(member)
            by_id[row["item_id"]] = member
        elif row["desc_id"] in by_id:
            brief = re.search(r'<td class="mdescRight">(.*?)</td>', row["desc"], re.S)
            by_id[row["desc_id"]].brief = _text(brief.group(1)) if brief else ""
    return doc


# --- the game's own scripts --------------------------------------------------------------------

_NOISE = re.compile(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\\n])*"', re.S)
_TYPE_DECL = re.compile(
    r"^\s*(?P<modded>modded\s+)?(?:sealed\s+)?(?P<kind>class|enum)\s+(?P<name>\w+)"
    r"(?:\s*<[^>{]*>)?(?:\s*(?::|extends)\s*(?P<base>\w+))?"
)
_TYPEDEF = re.compile(r"^\s*typedef\s+(?P<target>\w+)\b[^;]*?\b(?P<name>\w+)\s*;")
_METHOD_DECL = re.compile(r"^\s*(?P<head>(?:[\w<>,\[\]]+\s+)+?)(?P<name>~?\w+)\s*\(")
_NOT_A_TYPE = {"return", "new", "delete", "if", "while", "for", "foreach", "switch", "else", "case", "thread",
               "typedef", "class", "enum", "throw"}


def _blank_noise(source: str) -> str:
    """Remove comments and string contents but keep line numbers."""
    return _NOISE.sub(lambda m: '""' if m.group().startswith('"') else "\n" * m.group().count("\n"), source)


def _method_signature(original: list[str], masked: list[str], line: int, opening: int) -> str | None:
    """Keep the declaration through its closing ')', including multiline and nested default arguments."""
    depth = 0
    for end in range(line, len(masked)):
        for token in re.compile(r"[()]").finditer(masked[end], opening if end == line else 0):
            depth += 1 if token[0] == "(" else -1
            if depth == 0:
                parts = [*original[line:end], original[end][:token.end()]]
                signature = "\n".join(parts)
                signature = _NOISE.sub(lambda m: m[0] if m[0].startswith('"') else " ", signature)
                return " ".join(s.strip() for s in signature.splitlines())
    return None


@dataclass
class ScriptType:
    name: str
    kind: str  # class, enum or typedef
    base: str | None
    file: str
    # Name -> (declaration, qualified source path) pairs. Modded classes can span files.
    methods: dict[str, list[list[str]]] = field(default_factory=dict)


class ScriptIndex:
    """Classes, their real base classes and their methods, parsed from the scripts the game loads.
    Complete where the HTML docs aren't, but without descriptions."""

    def __init__(self, types: dict[str, ScriptType] | None = None, info: dict | None = None):
        self.types: dict[str, ScriptType] = types or {}
        self.info: dict = info or {}

    def add_source(self, path: str, source: str) -> None:
        original = source.splitlines()
        current: ScriptType | None = None
        depth = 0
        # Preserve columns so a closing parenthesis in the masked text maps to the source.
        masked = _NOISE.sub(lambda m: re.sub(r"[^\r\n]", " ", m[0]), source).splitlines()
        for number, line in enumerate(masked):
            if depth == 0:
                if decl := _TYPE_DECL.match(line):
                    entry = self.types.get(decl["name"])
                    if not entry:
                        entry = self.types[decl["name"]] = ScriptType(decl["name"], decl["kind"], None, path)
                    forward = line.rstrip().endswith(";")  # 'class Foo;' only announces it
                    if not decl["modded"] and not forward:  # 'modded class' adds methods, keeps the original base
                        entry.kind, entry.base, entry.file = decl["kind"], decl["base"], path
                    current = entry if decl["kind"] == "class" and not forward else None
                elif typedef := _TYPEDEF.match(line):
                    self.types.setdefault(typedef["name"], ScriptType(typedef["name"], "typedef", typedef["target"], path))
            elif depth == 1 and current and not line.lstrip().startswith("["):
                method = _METHOD_DECL.match(line)
                if method and not set(method["head"].split()) & _NOT_A_TYPE:
                    declaration = _method_signature(original, masked, number, method.end() - 1)
                    overloads = current.methods.setdefault(method["name"], [])
                    if declaration and [declaration, path] not in overloads:
                        overloads.append([declaration, path])
            depth = max(0, depth + line.count("{") - line.count("}"))
            if depth == 0 and "}" in line:
                current = None

    def chain(self, name: str) -> list[str]:
        """Base classes, nearest first."""
        ancestors, seen = [], {name}
        base = self.types[name].base if name in self.types else None
        while base and base not in seen:
            ancestors.append(base)
            seen.add(base)
            base = self.types[base].base if base in self.types else None
        return ancestors

    def method_count(self) -> int:
        return sum(len(entries) for t in self.types.values() for entries in t.methods.values())

    def to_json(self) -> dict:
        return {**self.info, "types": {n: [t.kind, t.base, t.file, t.methods] for n, t in self.types.items()}}

    @classmethod
    def from_json(cls, data: dict) -> "ScriptIndex":
        types = {name: ScriptType(name, kind, base, file, methods)
                 for name, (kind, base, file, methods) in data.get("types", {}).items()}
        return cls(types, {k: v for k, v in data.items() if k != "types"})


def _call_detail(name: str, declaration: str) -> str:
    """'proto external bool DeleteEntity(notnull IEntitySource ent)' -> 'DeleteEntity(notnull IEntitySource ent)'."""
    match = re.search(r"\b" + re.escape(name) + r"\s*\(", declaration)
    return name + "(" + declaration[match.end():] if match else name + "()"


def _signature_key(declaration: str) -> str:
    return re.sub(r"\s+", "", declaration)


class ApiDocs:
    def __init__(self, docs_dir: Path, scripts: ScriptIndex | None = None):
        self.docs_dir = docs_dir
        self.html_dirs = {
            api: docs_dir / folder / "html" for api, folder in DOC_SETS.items() if (docs_dir / folder / "html").is_dir()
        }
        self._symbols: list[Symbol] | None = None
        self.scripts: ScriptIndex | None = None
        self.attach_scripts(scripts)

    def attach_scripts(self, scripts: ScriptIndex | None) -> None:
        """Use (or stop using) a script index alongside the HTML docs."""
        self.scripts = scripts
        self._script_symbols: list[Symbol] | None = None
        self._classes: dict[str, Symbol] | None = None
        self._member_scopes: dict[str, set[str]] | None = None
        self._pages: dict[str, ClassDoc] = {}

    # --- search index --------------------------------------------------------------------

    @property
    def symbols(self) -> list[Symbol]:
        if self._symbols is None:
            self._symbols = []
            for api, html_dir in self.html_dirs.items():
                for js in sorted((html_dir / "search").glob("*.js")):
                    kind = SEARCH_KINDS.get(js.stem.rsplit("_", 1)[0])
                    match = _SEARCH_DATA.search(js.read_text(encoding="utf-8", errors="replace")) if kind else None
                    if not match:
                        continue
                    for _key, (name, *refs) in ast.literal_eval(match.group(1)):
                        for ref in refs:  # [page, flag, scope]
                            if isinstance(ref, list) and len(ref) >= 3:
                                scope, detail = _split_scope(html.unescape(ref[2]))
                                page = ref[0].removeprefix("../")
                                self._symbols.append(Symbol(html.unescape(name), kind, scope, api, page, detail))
        return self._symbols

    @property
    def script_symbols(self) -> list[Symbol]:
        """Types and methods the script index has but the HTML docs don't."""
        if self._script_symbols is None:
            self._script_symbols = []
            if self.scripts:
                documented_types = {s.name.split("<")[0].strip() for s in self.symbols if s.kind in ("class", "enum", "typedef")}
                documented_methods: dict[tuple[str, str], set[str]] = {}
                for s in self.symbols:
                    if s.kind == "method":
                        documented_methods.setdefault((s.scope, s.name), set()).add(_signature_key(s.detail))
                class_pages = {s.name: s for s in self.symbols if s.kind == "class"}
                html_signatures = {}
                for script_type in self.scripts.types.values():
                    page = script_type.file
                    if script_type.name not in documented_types:
                        kind = "class" if script_type.kind == "class" else script_type.kind
                        self._script_symbols.append(Symbol(script_type.name, kind, "", "script", page))
                    for method, overloads in script_type.methods.items():
                        known = documented_methods.get((script_type.name, method), set())
                        # Doxygen sometimes puts only the class name in its search index.
                        # For overloads, consult the class page to see which signatures are already documented.
                        if "" in known:
                            if len(overloads) == 1 and len(known) == 1:
                                continue
                            if script_type.name not in html_signatures and script_type.name in class_pages:
                                symbol = class_pages[script_type.name]
                                file = self.html_dirs[symbol.api] / symbol.page.partition("#")[0]
                                page_doc = parse_class_page(file.read_text(encoding="utf-8", errors="replace"),
                                                            symbol.name, symbol.api)
                                html_signatures[script_type.name] = {
                                    _signature_key(_call_detail(m.name, m.signature)) for m in page_doc.members
                                }
                            known = known | html_signatures.get(script_type.name, set())
                        for declaration, origin in overloads:
                            detail = _call_detail(method, declaration)
                            if _signature_key(detail) in known:
                                continue
                            self._script_symbols.append(Symbol(method, "method", script_type.name, "script", origin,
                                                               detail))
        return self._script_symbols

    @property
    def all_symbols(self) -> list[Symbol]:
        return self.symbols + self.script_symbols

    @property
    def classes(self) -> dict[str, Symbol]:
        if self._classes is None:
            self._classes = {}
            for symbol in self.all_symbols:
                if symbol.kind == "class" or (symbol.api == "script" and symbol.kind == "typedef"):
                    self._classes.setdefault(symbol.name, symbol)
                    self._classes.setdefault(symbol.name.split("<")[0].strip(), symbol)  # array<T> -> array
        return self._classes

    @property
    def member_scopes(self) -> dict[str, set[str]]:
        """Member name -> classes that have a method or variable with that name."""
        if self._member_scopes is None:
            self._member_scopes = {}
            for symbol in self.all_symbols:
                if symbol.kind in ("method", "variable"):
                    self._member_scopes.setdefault(symbol.name, set()).add(symbol.scope)
        return self._member_scopes

    def find_class(self, name: str) -> Symbol | None:
        if name in self.classes:
            return self.classes[name]
        lowered = name.lower()
        return next((s for n, s in self.classes.items() if n.lower() == lowered), None)

    def similar_classes(self, name: str, n: int = 5) -> list[str]:
        return difflib.get_close_matches(name, list(self.classes), n=n, cutoff=0.6)

    def search(self, query: str, kind: str = "any", limit: int = 30) -> tuple[int, list[Symbol]]:
        """Case-insensitive name search. 'Scope.name' narrows to members of matching classes."""
        scope_query, _, name_query = query.lower().rpartition(".")
        ranked: dict[tuple, tuple[tuple, Symbol]] = {}
        for symbol in self.all_symbols:
            if kind != "any" and symbol.kind != kind:
                continue
            name = symbol.name.lower()
            if name_query not in name or (scope_query and scope_query not in symbol.scope.lower()):
                continue
            rank = (0 if name == name_query else 1 if name.startswith(name_query) else 2,
                    symbol.kind != "class", len(symbol.name), symbol.name, symbol.scope)
            key = (symbol.name, symbol.kind, symbol.scope, symbol.detail, symbol.page if symbol.api == "script" else "")
            if key not in ranked or rank < ranked[key][0]:
                ranked[key] = (rank, symbol)
        hits = [symbol for _, symbol in sorted(ranked.values(), key=lambda item: item[0])]
        return len(hits), hits[:limit]

    # --- class pages ---------------------------------------------------------------------

    def class_doc(self, name: str) -> ClassDoc | None:
        symbol = self.find_class(name)
        if not symbol:
            return None
        if symbol.name not in self._pages:
            if symbol.api == "script":
                doc = ClassDoc(symbol.name, "script", None, "Not in the HTML docs: read from the game's scripts.", [])
            else:
                page = self.html_dirs[symbol.api] / symbol.page.partition("#")[0]
                doc = parse_class_page(page.read_text(encoding="utf-8", errors="replace"), symbol.name, symbol.api)
            self._add_script_members(doc)
            self._pages[symbol.name] = doc
        return self._pages[symbol.name]

    def _add_script_members(self, doc: ClassDoc) -> None:
        """Fill in what the HTML leaves out: the real base-class chain, and methods missing from the page."""
        script_type = self.scripts.types.get(doc.name) if self.scripts else None
        if not script_type:
            return
        chain = self.scripts.chain(doc.name)
        doc.ancestors = chain + [a for a in doc.ancestors if a not in chain]
        doc.script = doc.script or script_type.file.removeprefix("scripts/")
        known = {_signature_key(_call_detail(m.name, m.signature)) for m in doc.members if m.kind == "method"}
        for owner in [doc.name, *chain]:
            source_type = self.scripts.types.get(owner)
            if not source_type:
                continue
            for method, overloads in source_type.methods.items():
                for declaration, origin in overloads:
                    key = _signature_key(_call_detail(method, declaration))
                    if key not in known:
                        doc.members.append(Member(method, "method", declaration, "", SCRIPT_SECTION,
                                                  owner if owner != doc.name else None, origin))
                        known.add(key)

    def member_names(self, class_name: str) -> set[str]:
        """Everything callable on a class: its members, inherited ones, and Class/Managed."""
        names: set[str] = set()
        lineage = [class_name, *UNIVERSAL_CLASSES]
        if self.scripts and (symbol := self.find_class(class_name)):
            lineage += self.scripts.chain(symbol.name)  # the real chain, past where the HTML docs stop
        for name in lineage:
            doc = self.class_doc(name)
            if doc:
                names.update(member.name for member in doc.members)
        return names


# --- checking a script -------------------------------------------------------------------

_CLASS_DECL = re.compile(r"\b(?P<modded>modded\s+)?(?:sealed\s+)?class\s+(?P<name>\w+)(?:\s*(?::|extends)\s*(?P<base>\w+))?")
_OVERRIDE = re.compile(r"\boverride\s+(?:[\w<>,\s]+?\s+)?(?P<method>\w+)\s*\(")
_QUALIFIED_CALL = re.compile(r"\b(?P<target>[A-Z]\w*|super)\s*\.\s*(?P<method>\w+)\s*\(")
_NEW = re.compile(r"\bnew\s+(?P<name>\w+)\s*[(<]")


def script_classes(source: str) -> dict[str, str | None]:
    """Classes a script defines (not modded ones): name -> base class name."""
    return {
        m["name"]: m["base"] for m in _CLASS_DECL.finditer(_blank_noise(source)) if not m["modded"]
    }


def check_script(source: str, docs: ApiDocs, own_classes: dict[str, str | None]) -> dict:
    """Check a script's class names, overrides and Class.Method() calls against the docs."""
    problems: list[dict] = []
    counts = {"classes": 0, "overrides": 0, "calls": 0}
    sources = "the API docs or the game's scripts" if docs.scripts else "the API docs"

    def resolve(name: str | None) -> tuple[str | None, bool]:
        """Follow the mod's own classes down to a documented class. Returns (class, went_through_mod)."""
        through_mod, seen = False, set()
        while name and name in own_classes and not docs.find_class(name) and name not in seen:
            seen.add(name)
            name, through_mod = own_classes[name], True
        return (docs.find_class(name).name if name and docs.find_class(name) else None), through_mod

    def check_member(line: int, code: str, class_name: str, method: str, through_mod: bool, what: str) -> None:
        if method in docs.member_names(class_name):
            return
        elsewhere = sorted(docs.member_scopes.get(method, set()) - {""})
        if through_mod:
            issue, severity = f"{what} '{method}' isn't in {class_name}'s docs; it may be defined in your own classes", "warning"
        elif elsewhere:
            shown = ", ".join(elsewhere[:5]) + (f" and {len(elsewhere) - 5} more" if len(elsewhere) > 5 else "")
            issue = (f"{what} '{method}' isn't in {class_name}'s documented chain. It exists on: {shown}. "
                     "That's fine if one of those is an engine base class the game docs don't link to.")
            severity = "warning"
        else:
            issue, severity = f"{what} '{method}' doesn't exist anywhere in {sources}", "error"
        problems.append({
            "line": line, "severity": severity, "code": code, "issue": issue,
            "did_you_mean": difflib.get_close_matches(method, docs.member_names(class_name), n=3, cutoff=0.6),
        })

    def require_class(line: int, code: str, name: str, role: str) -> None:
        counts["classes"] += 1
        if not docs.find_class(name) and name not in own_classes:
            problems.append({
                "line": line, "severity": "error", "code": code,
                "issue": f"{role} '{name}' isn't in {sources} or your mod",
                "did_you_mean": docs.similar_classes(name, 3),
            })

    depth, current_base, through_mod = 0, None, False
    for number, line in enumerate(_blank_noise(source).splitlines(), start=1):
        code = line.strip()
        declaration = _CLASS_DECL.search(line) if depth == 0 else None
        if declaration:
            if declaration["modded"]:
                require_class(number, code, declaration["name"], "Modded class")
                current_base, through_mod = resolve(declaration["name"])
            elif declaration["base"]:
                require_class(number, code, declaration["base"], "Base class")
                current_base, through_mod = resolve(declaration["base"])
            else:
                current_base, through_mod = None, False
        if depth > 0 or declaration:
            for match in _OVERRIDE.finditer(line):
                counts["overrides"] += 1
                if current_base:
                    check_member(number, code, current_base, match["method"], through_mod, "Overridden method")
        for match in _QUALIFIED_CALL.finditer(line):
            if match["target"] == "super":
                if current_base:
                    counts["calls"] += 1
                    check_member(number, code, current_base, match["method"], through_mod, "super method")
            elif match["target"] in docs.classes:  # exact name only, so variables don't match
                counts["calls"] += 1
                check_member(number, code, match["target"], match["method"], False, "Method")
        for match in _NEW.finditer(line):
            require_class(number, code, match["name"], "Class")
        depth = max(0, depth + line.count("{") - line.count("}"))
        if depth == 0 and "}" in line:
            current_base, through_mod = None, False

    errors = sum(p["severity"] == "error" for p in problems)
    if docs.scripts:
        version = docs.scripts.info.get("game_version", "unknown")
        note = (f"Checked against the HTML docs and the game's own scripts (game version {version}). "
                "Workbench's compiler (wb_reload_scripts, wb_validate_scripts) has the final say.")
    else:
        note = ("Checked against the HTML docs only, which leave some engine methods out. Run docs_index_scripts once "
                "with Workbench open to check against the game's own scripts too. Workbench's compiler has the final say.")
    return {
        "checked": counts,
        "errors": errors,
        "warnings": len(problems) - errors,
        "problems": problems,
        "note": note,
    }
