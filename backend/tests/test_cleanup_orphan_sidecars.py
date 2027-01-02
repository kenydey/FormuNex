"""Audit 13 F-02: cleanup_orphan_sidecars --delete needs confirmation and
an empty-known-set guard (wrong/empty DB would orphan every sidecar)."""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "cleanup_orphan_sidecars.py"
KNOWN_ID = "12345678-1234-1234-1234-123456789abc"


def _setup(tmp_path: Path, known: list[str]) -> tuple[Path, Path]:
    tables = tmp_path / "source_tables"
    tables.mkdir()
    (tables / f"{KNOWN_ID}.json").write_text("{}", encoding="utf-8")
    (tables / "deadbeef.json").write_text("{}", encoding="utf-8")
    db = tmp_path / "app.db"
    # Bootstrap the real schema through the script itself (list mode), then
    # seed known ids: a hand-made partial table trips make_engine's
    # schema-drift guard, as it should.
    r = _run(tables, db)
    assert r.returncode == 0, r.stdout + r.stderr
    with sqlite3.connect(db) as con:
        con.executemany(
            "INSERT INTO source_documents (id, filename, title, source_kind, content_hash,"
            " raw_text_chars, extraction_status, archived, created_at)"
            " VALUES (?, 'f.pdf', 't', 'upload', 'h', 0, 'done', 0, '2027-01-01 00:00:00')",
            [(k,) for k in known],
        )
    return tables, db


def _run(tables: Path, db: Path, *args: str, stdin: str = "") -> subprocess.CompletedProcess:
    env = {**os.environ, "FORMUNEX_TABLES_DIR": str(tables)}
    env.pop("FORMUNEX_DB_URL", None)
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--db", str(db), *args],
        input=stdin, capture_output=True, text=True, env=env, timeout=120,
    )


def test_delete_refused_when_db_empty(tmp_path):
    tables, db = _setup(tmp_path, known=[])
    r = _run(tables, db, "--delete", "--yes")
    assert r.returncode == 2
    assert (tables / "deadbeef.json").is_file()
    assert (tables / f"{KNOWN_ID}.json").is_file()


def test_delete_requires_yes_confirmation(tmp_path):
    tables, db = _setup(tmp_path, known=[KNOWN_ID])
    r = _run(tables, db, "--delete", stdin="no\n")
    assert r.returncode == 1
    assert (tables / "deadbeef.json").is_file()


def test_delete_with_yes_keeps_known_sidecar(tmp_path):
    tables, db = _setup(tmp_path, known=[KNOWN_ID])
    r = _run(tables, db, "--delete", stdin="YES\n")
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (tables / "deadbeef.json").exists()
    assert (tables / f"{KNOWN_ID}.json").is_file()
