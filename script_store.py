"""Local SQLite snapshot of Workbench sources and their parsed symbols."""

import json
import sqlite3
from contextlib import closing, contextmanager
from functools import lru_cache
from pathlib import Path

from docs import ScriptIndex


def open_snapshot(path: Path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


@contextmanager
def rebuild_snapshot(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=0)) as db, db:
        # Publish sources and symbols together. Readers keep the previous snapshot until commit.
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS sources(path TEXT PRIMARY KEY, body TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS catalog(data TEXT NOT NULL)")
        db.execute("DELETE FROM sources")
        db.execute("DELETE FROM catalog")
        yield db


@lru_cache(maxsize=2)
def _read_catalog(path: Path, mtime_ns: int, size: int):
    with closing(open_snapshot(path)) as db:
        row = db.execute("SELECT data FROM catalog LIMIT 1").fetchone()
        return ScriptIndex.from_json(json.loads(row[0])) if row else None


def read_catalog(path: Path | None, context: dict):
    if path is None:
        return None
    try:
        stat = path.stat()
        catalog = _read_catalog(path, stat.st_mtime_ns, stat.st_size)
        if catalog and catalog.info.get("context") == context:
            return catalog
    except (OSError, sqlite3.Error, TypeError, ValueError, AttributeError, KeyError):
        pass
    return None
