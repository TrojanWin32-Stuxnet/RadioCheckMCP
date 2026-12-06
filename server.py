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

def default_profiles() -> Path:
    documents = Path.home() / "Documents"
    if os.name == "nt" and documents.exists():
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
                documents = Path(winreg.expandvars(winreg.QueryValueEx (key, "Personal")[0]))
        except OSError:
            pass 
        return documents / "My Games" / "ArmaReforgerWorkbench"
    