"""Canonical policy for files reachable from persisted SAIVerse paths."""
from __future__ import annotations

import os
from pathlib import Path

from saiverse.data_paths import PROJECT_ROOT, USER_DATA_DIR, get_saiverse_home


def allowed_file_roots(home: Path | None = None) -> tuple[Path, ...]:
    roots = [
        home or get_saiverse_home(),
        USER_DATA_DIR,
        PROJECT_ROOT / "assets",
        PROJECT_ROOT / "builtin_data",
        PROJECT_ROOT / "expansion_data",
        PROJECT_ROOT / "user_data",
    ]
    configured = os.getenv("SAIVERSE_EXTERNAL_FILE_ROOTS", "")
    roots.extend(
        Path(value.strip()).expanduser()
        for value in configured.split(os.pathsep)
        if value.strip()
    )
    return tuple(root.resolve() for root in roots)


def safe_child_path(parent: Path, relative: str) -> Path:
    """Join *relative* under *parent*; the result must stay inside *parent*.

    Raises ValueError for an empty value, a NUL byte, an absolute path, a drive
    or UNC prefix, ``..`` that leaves *parent*, a symlink that resolves outside
    *parent*, and for *parent* itself. Returns the resolved path.
    """
    if not isinstance(relative, str):
        raise ValueError("Child path must be a string")
    if not relative.strip():
        raise ValueError("Child path is empty")
    if "\x00" in relative:
        raise ValueError("Child path contains a NUL byte")
    relative_path = Path(relative)
    # pathlib joins a same-drive "C:x" as a relative child on Windows, so an
    # anchor (drive / root / UNC share) is rejected before joining.
    if relative_path.is_absolute() or relative_path.drive or relative_path.root:
        raise ValueError("Child path must be relative")
    try:
        root = parent.resolve()
        resolved = (root / relative_path).resolve()
    except (OSError, ValueError) as exc:
        raise ValueError(f"Child path cannot be resolved: {exc}") from exc
    if resolved == root or not resolved.is_relative_to(root):
        raise ValueError("Child path is outside its parent directory")
    return resolved


def enforce_allowed_file_path(path: Path, *, home: Path | None = None) -> Path:
    resolved = path.expanduser().resolve()
    if not any(
        resolved == root or resolved.is_relative_to(root)
        for root in allowed_file_roots(home)
    ):
        raise ValueError("File path is outside configured storage roots")
    return resolved
