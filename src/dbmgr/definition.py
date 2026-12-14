"""Validation for in-memory artifact declarations."""

from typing import NoReturn, cast

from dbmgr.identity import canonical_specification_bytes
from dbmgr.validation import (
    validate_http_url,
    validate_name_or_version,
    validate_relative_path,
    validate_sha256,
)


class DefinitionValidationError(ValueError):
    """Raised when a definition does not match its schema."""


def _fail(field_path: str, message: str) -> NoReturn:
    raise DefinitionValidationError(f"{field_path}: {message}")


def _exact_fields(
    value: object,
    fields: set[str],
    field_path: str,
) -> dict[str, object]:
    if not isinstance(value, dict):
        _fail(field_path, "must be an object")

    mapping = cast(dict[str, object], value)
    actual_fields = set(mapping)
    for field in sorted(actual_fields - fields):
        _fail(f"{field_path}.{field}", "unknown field")
    for field in sorted(fields - actual_fields):
        _fail(f"{field_path}.{field}", "missing required field")

    return mapping


def _validate_definition_fields(definition: object) -> None:  # noqa: C901
    if not isinstance(definition, dict):
        _fail("$", "must be an object")

    external = "acquisition" in definition
    if external and "downloads" in definition:
        _fail("$", "downloads and acquisition are mutually exclusive")

    fields = {"name", "version", "acquisition" if external else "downloads"}
    declaration = _exact_fields(definition, fields, "$")

    for field in ("name", "version"):
        validate_name_or_version(
            declaration[field],
            f"$.{field}",
            DefinitionValidationError,
        )

    if external:
        acquisition = _exact_fields(
            declaration["acquisition"],
            {"schema_version", "mode"},
            "$.acquisition",
        )
        acquisition_version = acquisition["schema_version"]
        if type(acquisition_version) is not int or acquisition_version != 1:
            _fail("$.acquisition.schema_version", "must be integer 1")
        if acquisition["mode"] != "external":
            _fail("$.acquisition.mode", 'must be "external"')
        return

    downloads = declaration["downloads"]
    if not isinstance(downloads, list) or not downloads:
        _fail("$.downloads", "must be a nonempty list")

    paths: list[str] = []
    seen_paths: set[str] = set()
    for index, download in enumerate(downloads):
        field_path = f"$.downloads[{index}]"
        entry = _exact_fields(download, {"path", "url", "sha256"}, field_path)
        path_field = f"{field_path}.path"
        path = validate_relative_path(
            entry["path"], path_field, DefinitionValidationError
        )
        if path in seen_paths:
            _fail(path_field, "duplicates a previous download path")

        validate_http_url(entry["url"], f"{field_path}.url", DefinitionValidationError)
        validate_sha256(
            entry["sha256"], f"{field_path}.sha256", DefinitionValidationError
        )
        paths.append(path)
        seen_paths.add(path)

    for index, path in enumerate(paths):
        components = path.split("/")
        for length in range(1, len(components)):
            if "/".join(components[:length]) in seen_paths:
                _fail(
                    f"$.downloads[{index}].path",
                    "has a declared download file ancestor",
                )


def validate_definition(definition: object) -> None:
    """Validate a small artifact declaration without modifying it.

    Validation does not access the filesystem, resolve references, or calculate
    identities.
    """

    try:
        canonical_specification_bytes(definition)
    except (TypeError, ValueError) as error:
        raise DefinitionValidationError(f"$: {error}") from error

    _validate_definition_fields(definition)
