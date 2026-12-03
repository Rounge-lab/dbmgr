"""Create and validate artifact manifests without filesystem access."""

from copy import deepcopy
from typing import cast

from dbmgr.identity import artifact_id, canonical_specification_bytes
from dbmgr.specification import (
    SpecificationValidationError,
    _SHA256_PATTERN,
    _validate_path,
    validate_index_specification,
    validate_source_specification,
)
from dbmgr.storage import StorageValidationError
from dbmgr.verification import (
    FileInventoryEntry,
    StageVerificationResult,
    inventory_content_digest,
    validate_storage_specification_paths,
)


class ManifestValidationError(ValueError):
    """Raised when an artifact manifest fails validation."""


_FIELDS = frozenset(
    {
        "schema_version",
        "artifact_id",
        "specification",
        "inventory",
        "content_digest",
        "tool_path",
    }
)
_INVENTORY_FIELDS = frozenset({"path", "size", "sha256"})
_RESERVED_ROOT_NAMES = frozenset({"stage.json", "manifest.json", "receipt.json"})


def _exact_fields(
    value: object, fields: frozenset[str], field_path: str
) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ManifestValidationError(f"{field_path}: must be an object")

    mapping = cast(dict[str, object], value)
    for field in sorted(set(mapping) - fields):
        raise ManifestValidationError(f"{field_path}.{field}: unknown field")
    for field in sorted(fields - set(mapping)):
        raise ManifestValidationError(f"{field_path}.{field}: missing required field")
    return mapping


def _validate_specification(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ManifestValidationError("$.specification: must be an object")

    specification = cast(dict[str, object], value)
    kind = specification.get("kind")
    try:
        if kind == "source":
            validate_source_specification(specification)
        elif kind == "index":
            validate_index_specification(specification)
        else:
            raise ManifestValidationError(
                '$.specification.kind: must be either "source" or "index"'
            )
    except SpecificationValidationError as error:
        message = str(error)
        if message.startswith("$"):
            message = "$.specification" + message[1:]
        raise ManifestValidationError(message) from error

    try:
        validate_storage_specification_paths(specification)
    except StorageValidationError as error:
        raise ManifestValidationError(str(error)) from error

    return specification


def _validate_inventory_entry(value: object, index: int) -> FileInventoryEntry:
    field_path = f"$.inventory[{index}]"
    entry = _exact_fields(value, _INVENTORY_FIELDS, field_path)
    try:
        path = _validate_path(entry["path"], f"{field_path}.path")
    except SpecificationValidationError as error:
        raise ManifestValidationError(str(error)) from error

    if path.split("/", 1)[0] in _RESERVED_ROOT_NAMES:
        raise ManifestValidationError(
            f"{field_path}.path: uses a reserved root metadata name"
        )

    size = entry["size"]
    if type(size) is not int or size < 0:
        raise ManifestValidationError(
            f"{field_path}.size: must be a nonnegative integer"
        )

    checksum = entry["sha256"]
    if not isinstance(checksum, str) or not _SHA256_PATTERN.fullmatch(checksum):
        raise ManifestValidationError(
            f"{field_path}.sha256: must be 64 lowercase hexadecimal characters"
        )

    return FileInventoryEntry(path, size, checksum)


def _validate_inventory(value: object) -> tuple[FileInventoryEntry, ...]:
    if not isinstance(value, list):
        raise ManifestValidationError("$.inventory: must be a list")

    entries: list[FileInventoryEntry] = []
    seen: set[str] = set()
    previous: str | None = None
    for index, item in enumerate(value):
        entry = _validate_inventory_entry(item, index)
        if previous is not None and entry.path <= previous:
            raise ManifestValidationError(
                f"$.inventory[{index}].path: paths must be strictly increasing"
            )
        components = entry.path.split("/")
        for end in range(1, len(components)):
            if "/".join(components[:end]) in seen:
                raise ManifestValidationError(
                    f"$.inventory[{index}].path: has a regular-file ancestor"
                )
        seen.add(entry.path)
        entries.append(entry)
        previous = entry.path

    return tuple(entries)


def _validate_source_inventory(
    specification: dict[str, object], inventory: tuple[FileInventoryEntry, ...]
) -> None:
    if specification["kind"] != "source":
        return

    entries = {entry.path: entry for entry in inventory}
    files = cast(list[dict[str, object]], specification["files"])
    for index, source in enumerate(files):
        path = cast(str, source["path"])
        entry = entries.get(path)
        if entry is None:
            raise ManifestValidationError(
                f"$.specification.files[{index}].path: source file missing from inventory"
            )
        if entry.sha256 != source["sha256"]:
            raise ManifestValidationError(
                f"$.specification.files[{index}].sha256: "
                "does not match inventory checksum"
            )


def validate_manifest(manifest: object) -> None:
    """Validate a manifest's schema, identity, inventory, and content digest.

    This operation does not access the filesystem or establish how an artifact
    was built. The supplied object is not modified.
    """

    try:
        canonical_specification_bytes(manifest)
    except (TypeError, ValueError) as error:
        raise ManifestValidationError(f"$: {error}") from error

    mapping = _exact_fields(manifest, _FIELDS, "$")
    version = mapping["schema_version"]
    if type(version) is not int or version != 1:
        raise ManifestValidationError("$.schema_version: must be the integer 1")

    specification = _validate_specification(mapping["specification"])
    if mapping["artifact_id"] != artifact_id(specification):
        raise ManifestValidationError("$.artifact_id: does not match specification")

    inventory = _validate_inventory(mapping["inventory"])
    outputs = cast(dict[str, object], specification["outputs"])
    if mapping["tool_path"] != outputs["tool_path"]:
        raise ManifestValidationError(
            "$.tool_path: does not match specification tool path"
        )
    if mapping["content_digest"] != inventory_content_digest(inventory):
        raise ManifestValidationError("$.content_digest: does not match inventory")

    _validate_source_inventory(specification, inventory)


def create_manifest(
    specification: object,
    verification: StageVerificationResult,
) -> dict[str, object]:
    """Create a validated manifest from a specification and verification result.

    Neither argument is modified. The returned specification and tool path
    are independent copies of the caller's objects.
    """

    validated = _validate_specification(specification)
    if artifact_id(validated) != verification.artifact_id:
        raise ManifestValidationError(
            "$.artifact_id: does not match specification"
        )

    outputs = cast(dict[str, object], validated["outputs"])
    manifest: dict[str, object] = {
        "schema_version": 1,
        "artifact_id": verification.artifact_id,
        "specification": deepcopy(validated),
        "inventory": [
            {"path": entry.path, "size": entry.size, "sha256": entry.sha256}
            for entry in verification.inventory
        ],
        "content_digest": verification.content_digest,
        "tool_path": deepcopy(outputs["tool_path"]),
    }
    validate_manifest(manifest)
    return manifest
