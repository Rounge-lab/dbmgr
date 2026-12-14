"""Create and validate schema-2 artifact manifests without filesystem access."""

from copy import deepcopy
from typing import cast

from dbmgr.definition import DefinitionValidationError, validate_definition
from dbmgr.identity import canonical_specification_bytes
from dbmgr.outputs import (
    OutputSelector,
    validate_output_inventory,
    validate_output_selectors,
)
from dbmgr.validation import validate_relative_path, validate_sha256
from dbmgr.verification import DirectoryInventoryResult, FileInventoryEntry


class ManifestValidationError(ValueError):
    """Raised when an artifact manifest fails validation."""


_FIELDS = frozenset(
    {"schema_version", "declaration", "outputs", "directories", "inventory"}
)
_INVENTORY_FIELDS = frozenset({"path", "size", "sha256"})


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


def _validate_declaration(value: object) -> dict[str, object]:
    try:
        validate_definition(value)
    except DefinitionValidationError as error:
        message = str(error)
        if message.startswith("$"):
            message = "$.declaration" + message[1:]
        else:
            message = f"$.declaration: {message}"
        raise ManifestValidationError(message) from error

    return cast(dict[str, object], value)


def _validate_inventory_entry(value: object, index: int) -> FileInventoryEntry:
    field_path = f"$.inventory[{index}]"
    entry = _exact_fields(value, _INVENTORY_FIELDS, field_path)
    path = validate_relative_path(
        entry["path"], f"{field_path}.path", ManifestValidationError
    )

    size = entry["size"]
    if type(size) is not int or size < 0:
        raise ManifestValidationError(
            f"{field_path}.size: must be a nonnegative integer"
        )

    checksum = validate_sha256(
        entry["sha256"],
        f"{field_path}.sha256",
        ManifestValidationError,
    )
    return FileInventoryEntry(path, size, checksum)


def _validate_inventory(value: object) -> tuple[FileInventoryEntry, ...]:
    if not isinstance(value, list):
        raise ManifestValidationError("$.inventory: must be a list")

    return tuple(
        _validate_inventory_entry(item, index) for index, item in enumerate(value)
    )


def _validate_directories(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ManifestValidationError("$.directories: must be a list")

    return tuple(
        validate_relative_path(item, f"$.directories[{index}]", ManifestValidationError)
        for index, item in enumerate(value)
    )


def validate_manifest(manifest: object) -> None:
    """Validate a manifest without accessing the filesystem or modifying it."""

    try:
        canonical_specification_bytes(manifest)
    except (TypeError, ValueError) as error:
        raise ManifestValidationError(f"$: {error}") from error

    if not isinstance(manifest, dict):
        raise ManifestValidationError("$: must be an object")

    mapping = cast(dict[str, object], manifest)
    if "schema_version" not in mapping:
        raise ManifestValidationError("$.schema_version: missing required field")

    version = mapping["schema_version"]
    if type(version) is not int:
        raise ManifestValidationError("$.schema_version: must be an integer")
    if version != 2:
        raise ManifestValidationError(
            f"$.schema_version: unsupported manifest format {version}; expected 2"
        )

    mapping = _exact_fields(mapping, _FIELDS, "$")
    _validate_declaration(mapping["declaration"])

    selectors = validate_output_selectors(
        mapping["outputs"], error_type=ManifestValidationError
    )
    sorted_outputs = [
        {"path": selector.path, "type": selector.type} for selector in selectors
    ]
    if mapping["outputs"] != sorted_outputs:
        raise ManifestValidationError("$.outputs: selectors must be sorted by path")

    directories = _validate_directories(mapping["directories"])
    inventory = _validate_inventory(mapping["inventory"])
    validate_output_inventory(
        selectors,
        directories,
        inventory,
        error_type=ManifestValidationError,
    )


def create_manifest(
    declaration: object,
    selectors: tuple[OutputSelector, ...],
    inventory: DirectoryInventoryResult,
) -> dict[str, object]:
    """Create a validated manifest with independent copies of its inputs."""

    validated = _validate_declaration(declaration)
    manifest: dict[str, object] = {
        "schema_version": 2,
        "declaration": deepcopy(validated),
        "outputs": [
            {"path": selector.path, "type": selector.type}
            for selector in sorted(selectors, key=lambda selector: selector.path)
        ],
        "directories": sorted(inventory.directories),
        "inventory": [
            {"path": entry.path, "size": entry.size, "sha256": entry.sha256}
            for entry in sorted(inventory.inventory, key=lambda entry: entry.path)
        ],
    }
    validate_manifest(manifest)
    return manifest
