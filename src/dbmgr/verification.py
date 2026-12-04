"""Read-only verification of staged artifact outputs.

Verification is not a race-free snapshot. Workflows must not modify staged
data concurrently with verification.
"""

import hashlib
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from dbmgr.filesystem import _require_directory
from dbmgr.identity import artifact_id, canonical_specification_bytes
from dbmgr.loading import _parse_document
from dbmgr.specification import (
    SpecificationValidationError,
    validate_acquisition,
    validate_index_specification,
    validate_source_specification,
)
from dbmgr.storage import StorageValidationError, _artifact_hex
from dbmgr.validation import validate_relative_path

_RESERVED_ROOT_NAMES = frozenset({"stage.json", "manifest.json", "receipt.json"})
_CHUNK_SIZE = 1024 * 1024


class VerificationError(ValueError):
    """Raised when staged output data fails verification."""


@dataclass(frozen=True)
class FileInventoryEntry:
    path: str
    size: int
    sha256: str


@dataclass(frozen=True)
class DirectoryInventoryResult:
    directories: tuple[str, ...]
    inventory: tuple[FileInventoryEntry, ...]


@dataclass(frozen=True)
class StageVerificationResult:
    artifact_id: str
    path: Path
    inventory: tuple[FileInventoryEntry, ...]
    content_digest: str


def _reject_traversal_components(value: str, label: str) -> None:
    normalized = value
    if os.altsep:
        normalized = normalized.replace(os.altsep, os.sep)
    if any(component in (".", "..") for component in normalized.split(os.sep)):
        raise StorageValidationError(f"{label}: traversal components are not allowed")


def _validated_stage_path(stage: str | Path) -> Path:
    text = str(stage)
    if not text or "\x00" in text:
        raise StorageValidationError("stage: must not be empty or contain NUL")

    if isinstance(stage, str):
        _reject_traversal_components(stage, "stage")
    elif ".." in stage.parts:
        raise StorageValidationError("stage: traversal components are not allowed")

    return Path(stage).absolute()


def _check_stage_directory(stage: Path) -> None:
    current = Path(stage.anchor)
    _require_directory(current, error_type=StorageValidationError)
    for component in stage.parts[1:]:
        current = current / component
        _require_directory(current, error_type=StorageValidationError)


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
    required = {"schema_version", "artifact_id", "specification", "install_root"}
    allowed = required | {"acquisition"}
    for field in sorted(set(result) - allowed):
        raise StorageValidationError(f"$.{field}: unknown field")
    for field in sorted(required - set(result)):
        raise StorageValidationError(f"$.{field}: missing required field")

    version = result["schema_version"]
    if type(version) is not int or version != 1:
        raise StorageValidationError("$.schema_version: must be the integer 1")

    recorded_id = result["artifact_id"]
    if not isinstance(recorded_id, str):
        raise StorageValidationError("$.artifact_id: must be a string")
    try:
        _artifact_hex(recorded_id)
    except StorageValidationError as error:
        raise StorageValidationError(f"$.artifact_id: {error}") from error

    root = result["install_root"]
    if (
        not isinstance(root, str)
        or not root
        or "\x00" in root
        or not Path(root).is_absolute()
    ):
        raise StorageValidationError("$.install_root: must be a nonempty absolute path")

    return result


def _validate_specification(metadata: dict[str, object]) -> dict[str, object]:
    value = metadata["specification"]
    if not isinstance(value, dict):
        raise StorageValidationError("$.specification: must be an object")

    specification = cast(dict[str, object], value)
    kind = specification.get("kind")
    try:
        if kind == "source":
            validate_source_specification(specification)
        elif kind == "index":
            validate_index_specification(specification)
        else:
            raise StorageValidationError(
                '$.specification.kind: must be either "source" or "index"'
            )
    except SpecificationValidationError as error:
        message = str(error)
        if message.startswith("$"):
            message = "$.specification" + message[1:]
        raise StorageValidationError(message) from error

    if artifact_id(specification) != metadata["artifact_id"]:
        raise StorageValidationError("$.artifact_id: does not match $.specification")

    if "acquisition" in metadata:
        if kind != "source":
            raise StorageValidationError("$.acquisition: not allowed for an index")
        files = cast(list[dict[str, object]], specification["files"])
        paths = {cast(str, entry["path"]) for entry in files}
        validate_acquisition(
            metadata["acquisition"],
            "$.acquisition",
            paths,
            StorageValidationError,
        )

    return specification


def _reject_reserved_path(path: str, field: str) -> None:
    if path.split("/", 1)[0] in _RESERVED_ROOT_NAMES:
        raise StorageValidationError(f"{field}: uses a reserved root metadata name")


def validate_storage_specification_paths(specification: dict[str, object]) -> None:
    """Reject reserved root metadata names in an already validated specification.

    Source file paths and declared tool and required output paths may not have
    ``stage.json``, ``manifest.json``, or ``receipt.json`` as their first
    component. Violations raise ``StorageValidationError``.
    """

    if specification["kind"] == "source":
        files = cast(list[dict[str, object]], specification["files"])
        for index, entry in enumerate(files):
            _reject_reserved_path(
                cast(str, entry["path"]), f"$.specification.files[{index}].path"
            )

    outputs = cast(dict[str, object], specification["outputs"])
    tool_path = cast(dict[str, object], outputs["tool_path"])
    _reject_reserved_path(
        cast(str, tool_path["path"]), "$.specification.outputs.tool_path.path"
    )
    required = cast(list[dict[str, object]], outputs["required"])
    for index, entry in enumerate(required):
        _reject_reserved_path(
            cast(str, entry["path"]),
            f"$.specification.outputs.required[{index}].path",
        )


def _validate_stage_location(stage: Path, metadata: dict[str, object]) -> None:
    root_string = cast(str, metadata["install_root"])
    _reject_traversal_components(root_string, "$.install_root")
    root = Path(root_string)
    if stage.parent != root / ".staging":
        raise StorageValidationError(
            "stage must be directly beneath the recorded installation root's "
            ".staging directory"
        )

    digest = _artifact_hex(cast(str, metadata["artifact_id"]))
    prefix = f"sha256-{digest}-"
    if not stage.name.startswith(prefix) or len(stage.name) == len(prefix):
        raise StorageValidationError("stage name does not match its artifact ID")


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
        specification = _validate_specification(metadata)
        validate_storage_specification_paths(specification)
        _validate_stage_location(stage_path, metadata)
    except StorageValidationError as error:
        raise StorageValidationError(f"{metadata_path}: {error}") from error

    return metadata


def _check_declared_path(stage: Path, relative: str, expected_type: str) -> None:
    components = relative.split("/")
    current = stage
    for index, component in enumerate(components):
        current = current / component
        final = index == len(components) - 1
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError as error:
            if final and expected_type == "prefix":
                return
            raise VerificationError(f"{relative}: declared path is missing") from error

        if not final:
            if not stat.S_ISDIR(mode):
                raise VerificationError(f"{relative}: parent is not a directory")
            continue

        if expected_type == "file" and stat.S_ISREG(mode):
            return
        if expected_type == "directory" and stat.S_ISDIR(mode):
            return
        if expected_type == "prefix" and (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
            return
        raise VerificationError(f"{relative}: expected {expected_type}")


def _check_declared_outputs(stage: Path, specification: dict[str, object]) -> None:
    outputs = cast(dict[str, object], specification["outputs"])
    required = cast(list[dict[str, object]], outputs["required"])
    for declaration in required:
        _check_declared_path(
            stage,
            cast(str, declaration["path"]),
            cast(str, declaration["type"]),
        )

    tool_path = cast(dict[str, object], outputs["tool_path"])
    _check_declared_path(
        stage, cast(str, tool_path["path"]), cast(str, tool_path["type"])
    )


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

    directory_text = str(directory)
    if not directory_text or "\x00" in directory_text:
        raise VerificationError("directory must not be empty or contain NUL")
    path = Path(directory)
    if ".." in path.parts:
        raise VerificationError("directory: traversal components are not allowed")

    root = path.absolute()
    current = Path(root.anchor)
    _require_directory(current, error_type=VerificationError)
    for component in root.parts[1:]:
        current = current / component
        _require_directory(current, error_type=VerificationError)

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


def _check_source_files(
    specification: dict[str, object], inventory: tuple[FileInventoryEntry, ...]
) -> None:
    if specification["kind"] != "source":
        return

    entries = {entry.path: entry for entry in inventory}
    files = cast(list[dict[str, object]], specification["files"])
    for source in files:
        path = cast(str, source["path"])
        expected = cast(str, source["sha256"])
        entry = entries.get(path)
        if entry is None:
            raise VerificationError(f"{path}: source file is missing from inventory")
        if entry.sha256 != expected:
            raise VerificationError(
                f"{path}: checksum mismatch: expected {expected}, actual {entry.sha256}"
            )


def _verify_output_directory(
    directory: Path,
    specification: dict[str, object],
    excluded_root_names: frozenset[str],
) -> tuple[FileInventoryEntry, ...]:
    """Verify declared outputs and return the sorted, checksummed inventory."""

    _check_declared_outputs(directory, specification)
    result = inventory_directory(
        directory,
        excluded_root_names=excluded_root_names,
        reserved_root_names=_RESERVED_ROOT_NAMES,
    )
    inventory = result.inventory
    _check_source_files(specification, inventory)
    return inventory


def inventory_content_digest(inventory: tuple[FileInventoryEntry, ...]) -> str:
    """Hash inventory entries in their supplied order using canonical JSON.

    Entries are serialized as objects with path, size, and sha256 fields, with
    sorted keys, compact separators, UTF-8 Unicode, and no trailing newline.
    The result is prefixed with ``sha256:``. This function does not validate
    or sort the entries.
    """

    payload = [
        {"path": entry.path, "size": entry.size, "sha256": entry.sha256}
        for entry in inventory
    ]
    serialized = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(serialized).hexdigest()}"


def verify_stage(stage: str | Path) -> StageVerificationResult:
    """Verify staged outputs without modifying them or accessing the network.

    This operation is not a race-free snapshot. The caller must ensure that
    staged data is not modified concurrently.
    """

    stage_path = _validated_stage_path(stage)
    metadata = load_stage_metadata(stage_path)
    recorded_id = cast(str, metadata["artifact_id"])
    specification = cast(dict[str, object], metadata["specification"])
    inventory = _verify_output_directory(
        stage_path, specification, frozenset({"stage.json"})
    )

    return StageVerificationResult(
        artifact_id=recorded_id,
        path=stage_path,
        inventory=inventory,
        content_digest=inventory_content_digest(inventory),
    )
