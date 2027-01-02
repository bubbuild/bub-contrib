from __future__ import annotations

import asyncio
import os
import sqlite3
import stat
from pathlib import Path

import typer
from bub.core.tape import TapeEntry, TapeQuery
from typer.testing import CliRunner

import bub_tapestore_sqlite.plugin as plugin
from bub_tapestore_sqlite.store import SQLiteTapeStore


def _seed_legacy_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        conn.executescript(
            """
            PRAGMA journal_mode = WAL;
            CREATE TABLE tapes (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE tape_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tape_id INTEGER NOT NULL REFERENCES tapes(id) ON DELETE CASCADE,
                kind TEXT NOT NULL, text TEXT, anchor_name TEXT,
                payload_json TEXT NOT NULL, meta_json TEXT NOT NULL,
                entry_date TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX idx_tape_entries_text ON tape_entries (tape_id, text, id) WHERE text IS NOT NULL;
            INSERT INTO tapes (id, name) VALUES (1, 'session__1');
            """
        )
        big = "payload-line " * 400
        for i in range(30):
            conn.execute(
                "INSERT INTO tape_entries (tape_id, kind, text, payload_json, meta_json, entry_date) "
                "VALUES (1, 'message', ?, ?, '{}', '2026-01-01T00:00:00+00:00')",
                (f"entry {i} {big}", f'{{"content": "entry {i} {big}"}}'),
            )
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


def _cli_app() -> typer.Typer:
    root = typer.Typer()
    plugin.register_cli_commands(root)
    return root


def test_cli_info_and_compact_in_place_reclaims_legacy_storage(
    tmp_path: Path, monkeypatch
) -> None:
    db_path = tmp_path / "tapes.sqlite3"
    _seed_legacy_db(db_path)
    monkeypatch.setenv("BUB_SQLITE_PATH", str(db_path))

    runner = CliRunner()
    app = _cli_app()
    before_size = db_path.stat().st_size

    info_before = runner.invoke(app, ["tapestore", "sqlite", "info"])
    assert info_before.exit_code == 0, info_before.output
    assert "legacy: text_column=True, text_index=True" in info_before.output

    compact_res = runner.invoke(app, ["tapestore", "sqlite", "compact"])
    assert compact_res.exit_code == 0, compact_res.output
    assert db_path.stat().st_size < before_size

    info_after = runner.invoke(app, ["tapestore", "sqlite", "info"])
    assert info_after.exit_code == 0, info_after.output
    assert "legacy:" not in info_after.output

    async def verify() -> None:
        store = SQLiteTapeStore(db_path)
        await store.append("session__1", TapeEntry.message({"content": "after"}))
        assert len(list(await TapeQuery("session__1", store).all())) == 31
        await store.close()

    asyncio.run(verify())


def test_cli_compact_output_exports_smaller_copy(tmp_path: Path) -> None:
    db_path = tmp_path / "tapes.sqlite3"
    out_path = tmp_path / "compact.sqlite3"
    _seed_legacy_db(db_path)
    os.chmod(db_path, 0o600)

    res = CliRunner().invoke(
        _cli_app(),
        [
            "tapestore",
            "sqlite",
            "compact",
            "--path",
            str(db_path),
            "--output",
            str(out_path),
        ],
    )
    assert res.exit_code == 0, res.output
    assert out_path.stat().st_size < db_path.stat().st_size
    assert stat.S_IMODE(out_path.stat().st_mode) == 0o600

    async def verify() -> None:
        store = SQLiteTapeStore(out_path)
        assert len(list(await TapeQuery("session__1", store).all())) == 30
        await store.close()

    asyncio.run(verify())
