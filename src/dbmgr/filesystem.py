"""Shared helpers for safely inspecting and creating directories."""

import os
import stat
from pathlib import Path


def _validated_absolute_path(
    value: str | Path,
    *,
    label: str,
    error_type: type[ValueError],
) -> Path:
    text = str(value)
    if not text or "\x00" in text:
        raise error_type(f"{label}: must not be empty or contain NUL")

    normalized = text
    if os.altsep:
        normalized = normalized.replace(os.altsep, os.sep)
    if any(component in (".", "..") for component in normalized.split(os.sep)):
        raise error_type(f"{label}: traversal components are not allowed")

    return Path(value).absolute()


def _require_directory(path: Path, *, error_type: type[ValueError]) -> None:
    mode = path.lstat().st_mode
    if not stat.S_ISDIR(mode):
        raise error_type(f"{path}: expected a nonsymlink directory")


def _require_directory_path(path: Path, *, error_type: type[ValueError]) -> None:
    """Inspect every directory component without creating anything."""

    absolute = _validated_absolute_path(path, label=str(path), error_type=error_type)
    current = Path(absolute.anchor)
    _require_directory(current, error_type=error_type)
    for component in absolute.parts[1:]:
        current = current / component
        _require_directory(current, error_type=error_type)


def _create_directory_path(path: Path, *, error_type: type[ValueError]) -> None:
    """Create missing components and reject symlinks or nondirectories."""

    absolute = _validated_absolute_path(path, label=str(path), error_type=error_type)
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
