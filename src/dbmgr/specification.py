"""Validation for source artifact specifications."""

import re
from collections.abc import Mapping
from typing import NoReturn, cast

from dbmgr.identity import canonical_specification_bytes


class SpecificationValidationError(ValueError):
    """Raised when an artifact specification does not match its schema."""


_SHA256_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
_WINDOWS_DRIVE_PATTERN = re.compile(r"[A-Za-z]:")


def _fail(field_path: str, message: str) -> NoReturn:
    raise SpecificationValidationError(f"{field_path}: {message}")


def _require_exact_fields(
    value: object,
    expected_fields: set[str],
    field_path: str,
) -> Mapping[str, object]:
    if not isinstance(value, dict):
        _fail(field_path, "must be an object")

    mapping = cast(dict[str, object], value)
    actual_fields = set(mapping)
    for field in sorted(actual_fields - expected_fields):
        _fail(f"{field_path}.{field}", "unknown field")
    for field in sorted(expected_fields - actual_fields):
        _fail(f"{field_path}.{field}", "missing required field")

    return mapping


def _validate_path(value: object, field_path: str) -> str:
    if not isinstance(value, str) or not value:
        _fail(field_path, "must be a nonempty relative POSIX path")

    if "\x00" in value:
        _fail(field_path, "must not contain NUL")
    if "\\" in value:
        _fail(field_path, "must use POSIX path separators")
    if value.startswith("/"):
        _fail(field_path, "must be relative")
    if _WINDOWS_DRIVE_PATTERN.match(value):
        _fail(field_path, "must not have a Windows drive prefix")

    components = value.split("/")
    if any(component == "" for component in components):
        _fail(field_path, "must not contain empty path components")
    if any(component in (".", "..") for component in components):
        _fail(field_path, "must not contain '.' or '..' path components")

    return value


def _validate_path_declaration(
    value: object,
    field_path: str,
    allowed_types: set[str],
) -> str:
    declaration = _require_exact_fields(value, {"path", "type"}, field_path)
    path = _validate_path(declaration["path"], f"{field_path}.path")

    declaration_type = declaration["type"]
    if not isinstance(declaration_type, str) or declaration_type not in allowed_types:
        allowed = ", ".join(sorted(allowed_types))
        _fail(f"{field_path}.type", f"must be one of: {allowed}")

    return path


def _validate_source_metadata(top_level: Mapping[str, object]) -> None:
    schema_version = top_level["schema_version"]
    if type(schema_version) is not int or schema_version != 1:
        _fail("$.schema_version", "must be the integer 1")

    kind = top_level["kind"]
    if kind != "source" or not isinstance(kind, str):
        _fail("$.kind", 'must be "source"')

    for field in ("name", "release"):
        value = top_level[field]
        if not isinstance(value, str) or not value:
            _fail(f"$.{field}", "must be a nonempty string")


def _validate_source_files(files: object) -> None:
    if not isinstance(files, list) or not files:
        _fail("$.files", "must be a nonempty list")

    seen_file_paths: set[str] = set()
    for index, file_entry in enumerate(files):
        field_path = f"$.files[{index}]"
        entry = _require_exact_fields(
            file_entry,
            {"path", "sha256", "checksum_origin"},
            field_path,
        )

        file_path = _validate_path(entry["path"], f"{field_path}.path")
        if file_path in seen_file_paths:
            _fail(f"{field_path}.path", "duplicates a previous file path")
        seen_file_paths.add(file_path)

        checksum = entry["sha256"]
        if not isinstance(checksum, str) or not _SHA256_PATTERN.fullmatch(checksum):
            _fail(
                f"{field_path}.sha256",
                "must be 64 lowercase hexadecimal characters",
            )

        checksum_origin = entry["checksum_origin"]
        if checksum_origin not in ("upstream", "local"):
            _fail(
                f"{field_path}.checksum_origin",
                'must be "upstream" or "local"',
            )


def _validate_outputs(value: object) -> None:
    outputs = _require_exact_fields(value, {"tool_path", "required"}, "$.outputs")
    _validate_path_declaration(
        outputs["tool_path"],
        "$.outputs.tool_path",
        {"file", "directory", "prefix"},
    )

    required = outputs["required"]
    if not isinstance(required, list) or not required:
        _fail("$.outputs.required", "must be a nonempty list")

    seen_required_paths: set[str] = set()
    for index, declaration in enumerate(required):
        field_path = f"$.outputs.required[{index}]"
        required_path = _validate_path_declaration(
            declaration,
            field_path,
            {"file", "directory"},
        )
        if required_path in seen_required_paths:
            _fail(f"{field_path}.path", "duplicates a previous required path")
        seen_required_paths.add(required_path)


def validate_source_specification(specification: object) -> None:
    """Validate a source artifact specification without modifying it.

    This validates the source schema and canonical JSON value domain. It does
    not access the filesystem or validate acquisition metadata.
    """

    try:
        canonical_specification_bytes(specification)
    except (TypeError, ValueError) as error:
        raise SpecificationValidationError(f"$: {error}") from error

    top_level = _require_exact_fields(
        specification,
        {"schema_version", "kind", "name", "release", "files", "outputs"},
        "$",
    )
    _validate_source_metadata(top_level)
    _validate_source_files(top_level["files"])
    _validate_outputs(top_level["outputs"])
