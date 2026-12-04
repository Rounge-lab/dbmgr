"""Shared helpers for safely inspecting and creating directories."""

import stat
from pathlib import Path


def _require_directory(path: Path, *, error_type: type[ValueError]) -> None:
    mode = path.lstat().st_mode
    if not stat.S_ISDIR(mode):
        raise error_type(f"{path}: expected a nonsymlink directory")


def _create_directory_path(path: Path, *, error_type: type[ValueError]) -> None:
    """Create missing components and reject symlinks or nondirectories."""

    absolute = path.absolute()
    if ".." in absolute.parts:
        raise error_type(f"{path}: traversal components are not allowed")

    current = Path(absolute.anchor)
    _require_directory(current, error_type=error_type)
    for component in absolute.parts[1:]:
        current = current / component
        try:
            _require_directory(current, error_type=error_type)
        except FileNotFoundError:
            try:
                current.mkdir()
            except FileExistsError:
                # Another publisher may have created the component.
                pass
            _require_directory(current, error_type=error_type)
