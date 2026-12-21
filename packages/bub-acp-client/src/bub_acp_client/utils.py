from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, suppress
from importlib.util import find_spec
from pathlib import Path
from threading import Lock

_skill_lock = Lock()
_active_skills: dict[Path, tuple[int, dict[Path, Path]]] = {}


def _link_bub_skills(workspace: Path, links: dict[Path, Path]) -> None:
    spec = find_spec("skills")
    if spec is None or not spec.submodule_search_locations:
        return

    target_dir = workspace / ".agents" / "skills"
    for root in spec.submodule_search_locations:
        for skill in Path(root).iterdir():
            if not (skill / "SKILL.md").is_file():
                continue
            target_dir.mkdir(parents=True, exist_ok=True)
            link = target_dir / skill.name
            try:
                link.symlink_to(skill, target_is_directory=True)
            except FileExistsError:
                continue
            links[link] = skill


def _unlink_bub_skills(links: dict[Path, Path]) -> None:
    for link, skill in links.items():
        with suppress(FileNotFoundError):
            if link.is_symlink() and link.readlink() == skill:
                link.unlink(missing_ok=True)


@contextmanager
def with_bub_skills(workspace: Path) -> Iterator[None]:
    """Expose installed Bub skills while at least one ACP turn uses the workspace."""
    workspace = workspace.resolve()
    with _skill_lock:
        count, links = _active_skills.get(workspace, (0, {}))
        if not count:
            try:
                _link_bub_skills(workspace, links)
            except OSError:
                _unlink_bub_skills(links)
                raise
        _active_skills[workspace] = (count + 1, links)
    try:
        yield
    finally:
        with _skill_lock:
            count, links = _active_skills[workspace]
            if count == 1:
                del _active_skills[workspace]
                _unlink_bub_skills(links)
            else:
                _active_skills[workspace] = (count - 1, links)
