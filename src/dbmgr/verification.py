"""Read-only validation of stage metadata and artifact inventories.

Verification is not a race-free snapshot. Workflows must not modify inspected
data concurrently with verification.
"""

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from dbmgr.definition import DefinitionValidationError, validate_definition
from dbmgr.filesystem import _require_directory_path, _validated_absolute_path
from dbmgr.identity import canonical_specification_bytes
from dbmgr.loading import _parse_document
from dbmgr.storage import StorageValidationError
from dbmgr.validation import validate_relative_path

_CHUNK_SIZE = 1024 * 1024


class VerificationError(ValueError):
    """Raised when artifact metadata or data fails integrity verification."""


@dataclass(frozen=True)
class FileInventoryEntry:
    path: str
    size: int
    sha256: str


@dataclass(frozen=True)
class DirectoryInventoryResult:
    directories: tuple[str, ...]
    inventory: tuple[FileInventoryEntry, ...]


def _validated_stage_path(stage: str | Path) -> Path:
    return _validated_absolute_path(
        stage,
        label="stage",
        error_type=StorageValidationError,
    )


def _check_stage_directory(stage: Path) -> None:
    _require_directory_path(stage, error_type=StorageValidationError)


def _check_metadata_file(path: Path) -> None:
    mode = path.lstat().st_mode
    if not stat.S_ISREG(mode):
        raise StorageValidationError(f"{path}: stage metadata must be a regular file")


def _validate_metadata_fields(metadata: object) -> dict[str, object]:
    try:
        canonical_specification_bytes(metadata)
    except (TypeError, ValueError) as error:
        raise StorageValidationError(f"$: {error}") from error

    if not isinstance(metadata, dict):
        raise StorageValidationError("$: metadata must be an object")

    result = cast(dict[str, object], metadata)
    required = {"schema_version", "declaration", "install_root"}

    if "schema_version" not in result:
        raise StorageValidationError("$.schema_version: missing required field")

    version = result["schema_version"]
    if type(version) is not int:
        raise StorageValidationError("$.schema_version: must be an integer")
    if version != 2:
        raise StorageValidationError(
            f"$.schema_version: unsupported stage format {version}; expected 2"
        )

    for field in sorted(set(result) - required):
        raise StorageValidationError(f"$.{field}: unknown field")
    for field in sorted(required - set(result)):
        raise StorageValidationError(f"$.{field}: missing required field")

    try:
        validate_definition(result["declaration"])
    except DefinitionValidationError as error:
        message = str(error)
        if message.startswith("$"):
            message = "$.declaration" + message[1:]
        else:
            message = f"$.declaration: {message}"
        raise StorageValidationError(message) from error

    root = result["install_root"]
    if (
        not isinstance(root, str)
        or not root
        or "\x00" in root
        or not Path(root).is_absolute()
    ):
        raise StorageValidationError("$.install_root: must be a nonempty absolute path")

    return result


def _validate_stage_location(stage: Path, metadata: dict[str, object]) -> None:
    root_string = cast(str, metadata["install_root"])
    root = _validated_absolute_path(
        root_string,
        label="$.install_root",
        error_type=StorageValidationError,
    )
    if stage.parent != root / ".staging":
        raise StorageValidationError(
            "stage must be directly beneath the recorded installation root's "
            ".staging directory"
        )

    declaration = cast(dict[str, object], metadata["declaration"])
    name = cast(str, declaration["name"])
    version = cast(str, declaration["version"])
    prefix = f"stage-{name}-{version}-"
    if not stage.name.startswith(prefix) or len(stage.name) == len(prefix):
        raise StorageValidationError("stage name does not match its declaration")


def load_stage_metadata(stage: str | Path) -> dict[str, object]:
    """Load and validate all metadata for a staging directory.

    Filesystem errors propagate. Validation errors include the metadata filename
    where applicable.
    """

    stage_path = _validated_stage_path(stage)
    _check_stage_directory(stage_path)
    metadata_path = stage_path / "stage.json"
    _check_metadata_file(metadata_path)
    parsed = _parse_document(metadata_path, StorageValidationError)
    try:
        metadata = _validate_metadata_fields(parsed)
        _validate_stage_location(stage_path, metadata)
    except StorageValidationError as error:
        raise StorageValidationError(f"{metadata_path}: {error}") from error

    return metadata


def _hash_file(path: Path, relative: str) -> FileInventoryEntry:
    mode = path.lstat().st_mode
    if not stat.S_ISREG(mode):
        raise VerificationError(f"{relative}: output is not a regular file")

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    try:
        file_stat = os.fstat(descriptor)
        if not stat.S_ISREG(file_stat.st_mode):
            raise VerificationError(f"{relative}: output is not a regular file")

        digest = hashlib.sha256()
        bytes_read = 0
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = -1
            while chunk := stream.read(_CHUNK_SIZE):
                digest.update(chunk)
                bytes_read += len(chunk)
    finally:
        if descriptor != -1:
            os.close(descriptor)

    if bytes_read != file_stat.st_size:
        raise VerificationError(f"{relative}: file size changed during verification")

    return FileInventoryEntry(relative, file_stat.st_size, digest.hexdigest())


def _check_utf8_path(relative: str) -> None:
    try:
        relative.encode("utf-8")
    except UnicodeEncodeError as error:
        raise VerificationError(
            f"output path cannot be represented as UTF-8: {relative!r}"
        ) from error


def _walk_inventory(
    root: Path,
    directory: Path,
    inventory: list[FileInventoryEntry],
    directories: list[str],
    excluded_root_names: frozenset[str],
    reserved_root_names: frozenset[str],
) -> None:
    for child in directory.iterdir():
        relative = child.relative_to(root).as_posix()
        _check_utf8_path(relative)
        validate_relative_path(relative, relative, VerificationError)
        mode = child.lstat().st_mode

        if directory == root:
            if child.name in excluded_root_names:
                if not stat.S_ISREG(mode):
                    raise VerificationError(
                        f"{relative}: excluded metadata must be a regular file"
                    )
                continue
            if child.name in reserved_root_names:
                raise VerificationError(f"{relative}: reserved root metadata name")

        if stat.S_ISDIR(mode):
            directories.append(relative)
            _walk_inventory(
                root,
                child,
                inventory,
                directories,
                excluded_root_names,
                reserved_root_names,
            )
        elif stat.S_ISREG(mode):
            inventory.append(_hash_file(child, relative))
        else:
            raise VerificationError(f"{relative}: unsafe output entry")


def inventory_directory(
    directory: str | Path,
    *,
    excluded_root_names: frozenset[str] = frozenset(),
    reserved_root_names: frozenset[str] = frozenset(),
) -> DirectoryInventoryResult:
    """Collect a read-only inventory, hashing every included file in full.

    Unsafe paths, symlinks, and special entries are rejected. This operation
    is not a race-free snapshot; callers must prevent concurrent modification.
    """

    root = _validated_absolute_path(
        directory,
        label="directory",
        error_type=VerificationError,
    )
    _require_directory_path(root, error_type=VerificationError)

    for name in excluded_root_names | reserved_root_names:
        validate_relative_path(name, "metadata name", VerificationError)
        if "/" in name:
            raise VerificationError("metadata name: must be a single path component")

    entries: list[FileInventoryEntry] = []
    directories: list[str] = []
    _walk_inventory(
        root,
        root,
        entries,
        directories,
        excluded_root_names,
        reserved_root_names,
    )
    return DirectoryInventoryResult(
        directories=tuple(sorted(directories)),
        inventory=tuple(sorted(entries, key=lambda entry: entry.path)),
    )
