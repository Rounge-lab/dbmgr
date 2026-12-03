"""Validate site catalog objects without accessing the filesystem."""

from pathlib import Path
from typing import TypedDict, cast

from dbmgr.identity import canonical_specification_bytes
from dbmgr.storage import StorageValidationError, _artifact_hex


class CatalogValidationError(ValueError):
    """Raised when a site catalog fails schema validation."""


class _Catalog(TypedDict):
    schema_version: object
    artifacts: object


class _CatalogEntry(TypedDict):
    id: object
    root: object
    manifest: object


def _validate_fields(value: object, path: str, fields: set[str]) -> None:
    if not isinstance(value, dict):
        raise CatalogValidationError(f"{path}: must be an object")

    mapping = cast(dict[str, object], value)
    for field in sorted(fields - mapping.keys()):
        raise CatalogValidationError(f"{path}.{field}: missing required field")
    for field in sorted(mapping.keys() - fields):
        raise CatalogValidationError(f"{path}.{field}: unknown field")


def _validate_path(value: object, field_path: str) -> None:
    if not isinstance(value, str) or not value:
        raise CatalogValidationError(f"{field_path}: must be a nonempty string")
    if "\x00" in value:
        raise CatalogValidationError(f"{field_path}: must not contain NUL")

    path = Path(value)
    if not path.is_absolute():
        raise CatalogValidationError(f"{field_path}: must be an absolute path")
    if ".." in path.parts:
        raise CatalogValidationError(f"{field_path}: must not contain '..' components")


def validate_catalog(catalog: object) -> None:
    """Validate a catalog without modifying it or inspecting its locations."""

    try:
        canonical_specification_bytes(catalog)
    except (TypeError, ValueError) as error:
        raise CatalogValidationError(f"$: {error}") from error

    _validate_fields(catalog, "$", {"schema_version", "artifacts"})
    validated = cast(_Catalog, catalog)
    version = validated["schema_version"]
    if type(version) is not int or version != 1:
        raise CatalogValidationError("$.schema_version: must be the integer 1")

    artifacts = validated["artifacts"]
    if not isinstance(artifacts, list):
        raise CatalogValidationError("$.artifacts: must be a list")

    for index, value in enumerate(cast(list[object], artifacts)):
        entry_path = f"$.artifacts[{index}]"
        _validate_fields(value, entry_path, {"id", "root", "manifest"})
        entry = cast(_CatalogEntry, value)

        try:
            _artifact_hex(cast(str, entry["id"]))
        except StorageValidationError as error:
            raise CatalogValidationError(f"{entry_path}.id: {error}") from error

        _validate_path(entry["root"], f"{entry_path}.root")
        _validate_path(entry["manifest"], f"{entry_path}.manifest")
