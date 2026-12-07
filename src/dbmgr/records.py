"""Atomic, no-clobber publication of optional JSON records.

Publication guarantees atomic visibility and no-clobber behavior, not
universal crash durability.
"""

import errno
import json
import os
import tempfile
from collections.abc import Sequence
from pathlib import Path

from dbmgr.filesystem import _require_directory

_UNSUPPORTED_LINK_ERRNOS = frozenset(
    value
    for name in ("ENOSYS", "ENOTSUP", "EOPNOTSUPP", "EINVAL")
    if (value := getattr(errno, name, None)) is not None
)


def _absolute_path(value: str | Path, label: str) -> Path:
    text = str(value)
    if not text or "\x00" in text:
        raise OSError(f"{label} must not be empty or contain NUL")

    path = Path(value)
    if ".." in path.parts:
        raise OSError(f"{label} must not contain traversal components")
    return path.absolute()


def _validate_exclusions(
    destination: Path,
    database_roots: Sequence[str | Path],
    forbidden_paths: Sequence[str | Path],
) -> None:
    canonical_destination = destination.resolve(strict=False)

    for value in database_roots:
        root = _absolute_path(value, "database root")
        canonical_root = root.resolve(strict=False)
        if destination.is_relative_to(root) or canonical_destination.is_relative_to(
            canonical_root
        ):
            raise OSError(f"{destination}: record location is inside a database root")

    for value in forbidden_paths:
        forbidden = _absolute_path(value, "forbidden input path")
        if destination == forbidden or canonical_destination == forbidden.resolve(
            strict=False
        ):
            raise OSError(f"{destination}: record location is a forbidden input path")


def _check_parent(parent: Path) -> None:
    current = Path(parent.anchor)
    try:
        _require_directory(current, error_type=ValueError)
        for component in parent.parts[1:]:
            current = current / component
            _require_directory(current, error_type=ValueError)
    except ValueError as error:
        raise OSError(
            f"{parent}: record parents must be real nonsymlink directories"
        ) from error


def _check_destination(destination: Path) -> None:
    try:
        destination.lstat()
    except FileNotFoundError:
        return
    raise FileExistsError(
        errno.EEXIST, "record destination already exists", destination
    )


def _link_record(temporary: Path, destination: Path) -> None:
    try:
        os.link(temporary, destination)
    except FileExistsError, PermissionError:
        raise
    except NotImplementedError as error:
        raise OSError(
            "atomic no-clobber records require filesystem hard-link support"
        ) from error
    except OSError as error:
        if error.errno in _UNSUPPORTED_LINK_ERRNOS:
            raise OSError(
                "atomic no-clobber records require filesystem hard-link support"
            ) from error
        raise


def write_record(
    destination: str | Path,
    payload: object,
    *,
    database_roots: Sequence[str | Path] = (),
    forbidden_paths: Sequence[str | Path] = (),
) -> None:
    """Serialize and atomically publish a new record without replacing entries.

    The parent must already exist and have no symlink components. A completed
    sibling temporary file is linked into place, then its temporary name is
    removed. No directory creation or replacement fallback is performed.
    """

    try:
        contents = (
            json.dumps(
                payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
            + "\n"
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as error:
        raise OSError(f"record serialization failed: {error}") from error

    target = _absolute_path(destination, "record destination")
    _validate_exclusions(target, database_roots, forbidden_paths)
    _check_parent(target.parent)
    _check_destination(target)

    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".dbmgr-record-", dir=target.parent
    )
    temporary = Path(temporary_name)
    try:
        try:
            stream = os.fdopen(descriptor, "wb")
        except BaseException:
            os.close(descriptor)
            raise
        with stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        _link_record(temporary, target)
    except BaseException as error:
        try:
            temporary.unlink()
        except OSError as cleanup_error:
            raise OSError(
                f"record temporary-file cleanup failed; retained temporary file: "
                f"{temporary}: {cleanup_error}"
            ) from error
        raise

    try:
        temporary.unlink()
    except OSError as error:
        raise OSError(
            "record was published successfully, but temporary-file cleanup failed; "
            f"record: {target}; retained temporary file: {temporary}"
        ) from error
