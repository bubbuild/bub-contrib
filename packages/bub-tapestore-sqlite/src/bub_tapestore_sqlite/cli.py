"""CLI maintenance commands for the SQLite tape store."""

from __future__ import annotations

import contextlib
import os
import sqlite3
import stat
from collections.abc import Generator
from pathlib import Path
from typing import Annotated

import bub
import typer

from bub_tapestore_sqlite.plugin import SQLiteTapeStoreSettings
from bub_tapestore_sqlite.store import SCHEMA_VERSION, _SCHEMA_INDEXES, _SCHEMA_TABLES

app = typer.Typer(
    name="sqlite",
    help="Inspect and compact the SQLite tape store database.",
    no_args_is_help=True,
)

PathOption = Annotated[
    Path | None,
    typer.Option(
        "--path",
        exists=True,
        dir_okay=False,
        resolve_path=True,
        help="SQLite database path (defaults to configured path).",
    ),
]


def _resolve_settings(path: Path | None) -> tuple[Path, int]:
    settings = bub.ensure_config(SQLiteTapeStoreSettings)
    db_path = (
        path or settings.path or Path(bub.home).expanduser() / "tapes.sqlite3"
    ).resolve()
    if not db_path.exists():
        raise FileNotFoundError(f"SQLite tape store not found: {db_path}")
    return db_path, settings.busy_timeout_ms


def _total_bytes(path: Path) -> int:
    wal = Path(f"{path}-wal")
    return path.stat().st_size + (wal.stat().st_size if wal.exists() else 0)


def _validate_db(conn: sqlite3.Connection, path: Path) -> int:
    tables = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('tapes', 'tape_entries')"
        )
    }
    if tables != {"tapes", "tape_entries"}:
        raise RuntimeError(f"Not a Bub SQLite tape store database: {path}")
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version > SCHEMA_VERSION:
        raise RuntimeError(
            f"SQLite tape store schema version {version} is newer than supported version {SCHEMA_VERSION}."
        )
    return version


def _drop_legacy_and_vacuum(conn: sqlite3.Connection) -> None:
    conn.execute("DROP INDEX IF EXISTS idx_tape_entries_text")
    if "text" in {r[1] for r in conn.execute("PRAGMA table_info(tape_entries)")}:
        conn.execute("ALTER TABLE tape_entries DROP COLUMN text")
    for stmt in _SCHEMA_TABLES:
        conn.execute(stmt)
    for stmt in _SCHEMA_INDEXES:
        conn.execute(stmt)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.execute("VACUUM")
    if str(conn.execute("PRAGMA journal_mode").fetchone()[0]).upper() == "WAL":
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


@contextlib.contextmanager
def _handle_errors() -> Generator[None, None, None]:
    try:
        yield
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        typer.secho(f"Error: {exc}", fg="red", err=True)
        raise typer.Exit(1) from None


@app.command("info")
def info_command(path: PathOption = None) -> None:
    """Inspect size, schema version, and legacy storage status."""
    with _handle_errors():
        db_path, _ = _resolve_settings(path)
        with contextlib.closing(
            sqlite3.connect(
                f"{db_path.as_uri()}?mode=ro", uri=True, isolation_level=None
            )
        ) as conn:
            version = _validate_db(conn, db_path)
            tapes = int(conn.execute("SELECT COUNT(*) FROM tapes").fetchone()[0])
            entries = int(
                conn.execute("SELECT COUNT(*) FROM tape_entries").fetchone()[0]
            )
            freelist = int(conn.execute("PRAGMA page_size").fetchone()[0]) * int(
                conn.execute("PRAGMA freelist_count").fetchone()[0]
            )
            has_text = "text" in {
                r[1] for r in conn.execute("PRAGMA table_info(tape_entries)")
            }
            has_text_idx = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_tape_entries_text'"
                ).fetchone()
                is not None
            )

    file_bytes = db_path.stat().st_size
    wal = Path(f"{db_path}-wal")
    wal_bytes = wal.stat().st_size if wal.exists() else 0
    typer.echo(f"path: {db_path}")
    typer.echo(f"schema_version: {version} (tapes: {tapes:,}, entries: {entries:,})")
    typer.echo(
        f"size: {(file_bytes + wal_bytes) / 1_048_576:.1f} MiB "
        f"(db {file_bytes / 1_048_576:.1f} MiB, wal {wal_bytes / 1_048_576:.1f} MiB, "
        f"freelist {freelist / 1_048_576:.1f} MiB)"
    )
    if has_text or has_text_idx:
        typer.echo(f"legacy: text_column={has_text}, text_index={has_text_idx}")


@app.command("compact")
def compact_command(
    path: PathOption = None,
    output: Annotated[
        Path | None,
        typer.Option(
            "--output",
            dir_okay=False,
            resolve_path=True,
            help="Write compacted copy to a new file via VACUUM INTO (online-safe).",
        ),
    ] = None,
) -> None:
    """Drop legacy text storage and compact the database with SQLite VACUUM."""
    with _handle_errors():
        db_path, busy_timeout_ms = _resolve_settings(path)
        before = _total_bytes(db_path)

        if output is not None:
            if output == db_path:
                raise typer.BadParameter(
                    "--output must differ from the source database path."
                )
            if output.exists():
                raise FileExistsError(f"Output file already exists: {output}")
            output.parent.mkdir(parents=True, exist_ok=True)
            try:
                with contextlib.closing(
                    sqlite3.connect(
                        f"{db_path.as_uri()}?mode=ro", uri=True, isolation_level=None
                    )
                ) as src:
                    _validate_db(src, db_path)
                    src.execute("VACUUM INTO ?", (str(output),))
                os.chmod(output, stat.S_IMODE(db_path.stat().st_mode))
                with contextlib.closing(
                    sqlite3.connect(output, isolation_level=None)
                ) as dst:
                    has_text = "text" in {
                        r[1] for r in dst.execute("PRAGMA table_info(tape_entries)")
                    }
                    if (
                        has_text
                        or int(dst.execute("PRAGMA user_version").fetchone()[0])
                        < SCHEMA_VERSION
                    ):
                        _drop_legacy_and_vacuum(dst)
            except Exception:
                output.unlink(missing_ok=True)
                raise
            dest = output
        else:
            with contextlib.closing(
                sqlite3.connect(db_path, isolation_level=None)
            ) as conn:
                conn.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
                _validate_db(conn, db_path)
                _drop_legacy_and_vacuum(conn)
            dest = db_path

        after = _total_bytes(dest)

    delta = after - before
    pct = (delta / before * 100.0) if before else 0.0
    typer.echo(f"path: {dest}")
    typer.echo(
        f"size: {before / 1_048_576:.1f} MiB -> {after / 1_048_576:.1f} MiB "
        f"({delta / 1_048_576:+.1f} MiB, {pct:+.1f}%)"
    )


def register_sqlite_cli(root: typer.Typer) -> None:
    for group in root.registered_groups:
        inst = group.typer_instance
        name = group.name or (inst.info.name if inst is not None else None)
        if name == "tapestore" and inst is not None:
            inst.add_typer(app, name="sqlite")
            return
    tapestore_app = typer.Typer(
        name="tapestore",
        help="Manage tape store backends.",
        no_args_is_help=True,
    )
    tapestore_app.add_typer(app, name="sqlite")
    root.add_typer(tapestore_app, name="tapestore")
