"""Advisory per-artifact locks for managed publication.

Lock files are permanent. Administrators must verify advisory locking semantics
on the shared filesystem used by their site.
"""

import errno
import hashlib
import importlib
import os
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from dbmgr.filesystem import (
    _create_directory_path as _filesystem_create_directory_path,
)
from dbmgr.filesystem import (
    _require_directory as _filesystem_require_directory,
)
from dbmgr.filesystem import _validated_absolute_path
from dbmgr.identity import canonical_specification_bytes
from dbmgr.storage import StorageValidationError
from dbmgr.validation import validate_name_or_version

_RETRY_DELAY_SECONDS = 0.05


def _require_directory(path: Path) -> None:
    _filesystem_require_directory(path, error_type=StorageValidationError)


def _create_directory_path(path: Path) -> None:
    _filesystem_create_directory_path(path, error_type=StorageValidationError)


def _check_existing_lock_file(path: Path) -> None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return

    if not stat.S_ISREG(mode):
        raise StorageValidationError(f"{path}: lock file must be a regular file")


def _load_backend() -> tuple[str, Any]:
    if os.name == "posix":
        module_name = "fcntl"
    elif os.name == "nt":
        module_name = "msvcrt"
    else:
        raise OSError("advisory publication locking is unavailable on this platform")

    try:
        return module_name, importlib.import_module(module_name)
    except ImportError as error:
        raise OSError(
            f"advisory publication locking requires the {module_name} module"
        ) from error


def _windows_lock_contention(error: OSError) -> bool:
    winerror = getattr(error, "winerror", None)
    if winerror is not None:
        return winerror in (33, 36)
    return error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK)


def _acquire_lock(descriptor: int, backend_name: str, backend: Any) -> None:
    if backend_name == "fcntl":
        backend.flock(descriptor, backend.LOCK_EX)
        return

    if os.fstat(descriptor).st_size == 0:
        os.lseek(descriptor, 0, os.SEEK_SET)
        os.write(descriptor, b"\0")

    while True:
        os.lseek(descriptor, 0, os.SEEK_SET)
        try:
            backend.locking(descriptor, backend.LK_NBLCK, 1)
            return
        except OSError as error:
            if not _windows_lock_contention(error):
                raise
            time.sleep(_RETRY_DELAY_SECONDS)


def _release_lock(descriptor: int, backend_name: str, backend: Any) -> None:
    if backend_name == "fcntl":
        backend.flock(descriptor, backend.LOCK_UN)
    else:
        os.lseek(descriptor, 0, os.SEEK_SET)
        backend.locking(descriptor, backend.LK_UNLCK, 1)


@contextmanager
def artifact_publication_lock(
    root: str | Path, name: str, version: str
) -> Iterator[None]:
    """Hold the permanent advisory lock for a name/version until context exit."""

    root_path = _validated_absolute_path(
        root, label="root", error_type=StorageValidationError
    )
    validated_name = validate_name_or_version(name, "name", StorageValidationError)
    validated_version = validate_name_or_version(
        version, "version", StorageValidationError
    )
    digest = hashlib.sha256(
        canonical_specification_bytes(
            {"name": validated_name, "version": validated_version}
        )
    ).hexdigest()
    lock_directory = root_path / ".locks"
    _create_directory_path(lock_directory)
    lock_path = lock_directory / f"{digest}.lock"
    _check_existing_lock_file(lock_path)

    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(lock_path, flags, 0o666)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise StorageValidationError(
                f"{lock_path}: lock file must be a regular file"
            )

        backend_name, backend = _load_backend()
        _acquire_lock(descriptor, backend_name, backend)
        try:
            yield
        finally:
            _release_lock(descriptor, backend_name, backend)
    finally:
        os.close(descriptor)
