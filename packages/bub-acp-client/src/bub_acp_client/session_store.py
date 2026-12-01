from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock

SESSIONS_FILE = ".bub-acp-client-sessions.json"
_write_lock = Lock()


def _read(path: Path) -> dict[str, dict[str, str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    result: dict[str, dict[str, str]] = {}
    for profile_id, entries in data.items():
        if not isinstance(profile_id, str) or not isinstance(entries, dict):
            continue
        cleaned = {
            key: value
            for key, value in entries.items()
            if isinstance(key, str) and isinstance(value, str) and value
        }
        if cleaned:
            result[profile_id] = cleaned
    return result


def load_session_id(
    workspace: Path, profile_id: str, bub_session_id: str
) -> str | None:
    return _read(workspace / SESSIONS_FILE).get(profile_id, {}).get(bub_session_id)


def save_session_id(
    workspace: Path, profile_id: str, bub_session_id: str, acp_session_id: str
) -> None:
    path = workspace / SESSIONS_FILE
    with _write_lock:
        sessions = _read(path)
        profile_sessions = sessions.setdefault(profile_id, {})
        if profile_sessions.get(bub_session_id) == acp_session_id:
            return
        profile_sessions[bub_session_id] = acp_session_id
        temporary: Path | None = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=workspace, delete=False
            ) as pending:
                temporary = Path(pending.name)
                json.dump(sessions, pending, indent=2)
                pending.write("\n")
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
