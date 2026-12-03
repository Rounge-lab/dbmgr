"""Validation for source and index artifact specifications."""

import re
from collections.abc import Mapping, Set
from typing import NoReturn, cast
from urllib.parse import urlsplit

from dbmgr.identity import canonical_specification_bytes


class SpecificationValidationError(ValueError):
    """Raised when an artifact specification does not match its schema."""


_SHA256_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
_ARTIFACT_ID_PATTERN = re.compile(r"sha256:[0-9a-f]{64}\Z")
_WINDOWS_DRIVE_PATTERN = re.compile(r"[A-Za-z]:")


def _fail(field_path: str, message: str) -> NoReturn:
    raise SpecificationValidationError(f"{field_path}: {message}")


def _require_exact_fields(
    value: object,
    expected_fields: set[str],
    field_path: str,
    allowed_fields: Set[str] = frozenset(),
) -> Mapping[str, object]:
    if not isinstance(value, dict):
        _fail(field_path, "must be an object")

    mapping = cast(dict[str, object], value)
    actual_fields = set(mapping)
    permitted_fields = expected_fields | set(allowed_fields)
    for field in sorted(actual_fields - permitted_fields):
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


def _validate_metadata(
    top_level: Mapping[str, object],
    expected_kind: str,
) -> None:
    schema_version = top_level["schema_version"]
    if type(schema_version) is not int or schema_version != 1:
        _fail("$.schema_version", "must be the integer 1")

    kind = top_level["kind"]
    if not isinstance(kind, str) or kind != expected_kind:
        _fail("$.kind", f'must be "{expected_kind}"')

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


def _validate_builder(value: object) -> None:
    builder = _require_exact_fields(
        value,
        {"name", "version", "parameters"},
        "$.builder",
    )

    for field in ("name", "version"):
        field_value = builder[field]
        if not isinstance(field_value, str) or not field_value:
            _fail(f"$.builder.{field}", "must be a nonempty string")

    if not isinstance(builder["parameters"], dict):
        _fail("$.builder.parameters", "must be an object")


def _validate_constraints(top_level: Mapping[str, object]) -> None:
    if "constraints" in top_level and not isinstance(top_level["constraints"], dict):
        _fail("$.constraints", "must be an object")


def _validate_canonical_domain(specification: object) -> None:
    try:
        canonical_specification_bytes(specification)
    except (TypeError, ValueError) as error:
        raise SpecificationValidationError(f"$: {error}") from error


def _require_acquisition_fields(
    value: object,
    expected_fields: set[str],
    field_path: str,
    error_type: type[ValueError],
) -> Mapping[str, object]:
    try:
        return _require_exact_fields(value, expected_fields, field_path)
    except SpecificationValidationError as error:
        raise error_type(str(error)) from error


def _validate_acquisition_path(
    value: object,
    field_path: str,
    error_type: type[ValueError],
) -> str:
    try:
        return _validate_path(value, field_path)
    except SpecificationValidationError as error:
        raise error_type(str(error)) from error


def _validate_acquisition_url(
    url: object,
    field_path: str,
    error_type: type[ValueError],
) -> None:
    def fail(message: str) -> NoReturn:
        raise error_type(f"{field_path}: {message}")

    if not isinstance(url, str) or not url:
        fail("must be a nonempty HTTP(S) URL")
    if any(character.isspace() or ord(character) < 32 for character in url):
        fail("must not contain whitespace or control characters")

    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as error:
        raise error_type(f"{field_path}: must be a valid HTTP(S) URL") from error

    if (
        parsed.scheme.lower() not in ("http", "https")
        or not parsed.netloc
        or not hostname
        or (port is not None and not 0 <= port <= 65535)
    ):
        fail("must be an absolute HTTP(S) URL")
    if parsed.username is not None or parsed.password is not None:
        fail("must not contain embedded credentials")


def _validate_acquisition_urls(
    urls: object,
    field_path: str,
    error_type: type[ValueError],
) -> None:
    if not isinstance(urls, list) or not urls:
        raise error_type(f"{field_path}: must be a nonempty list")

    for url_index, url in enumerate(urls):
        _validate_acquisition_url(url, f"{field_path}[{url_index}]", error_type)


def validate_acquisition(
    acquisition: object,
    field_path: str,
    declared_source_paths: set[str],
    error_type: type[ValueError],
) -> None:
    """Validate source acquisition metadata using the requested error type."""

    acquisition_mapping = _require_acquisition_fields(
        acquisition,
        {"files"},
        field_path,
        error_type,
    )
    files = acquisition_mapping["files"]
    files_path = f"{field_path}.files"
    if not isinstance(files, list) or not files:
        raise error_type(f"{files_path}: must be a nonempty list")

    seen_paths: set[str] = set()
    for index, file_entry in enumerate(files):
        entry_path = f"{files_path}[{index}]"
        entry = _require_acquisition_fields(
            file_entry,
            {"path", "urls"},
            entry_path,
            error_type,
        )

        path_field = f"{entry_path}.path"
        path = _validate_acquisition_path(entry["path"], path_field, error_type)
        if path in seen_paths:
            raise error_type(f"{path_field}: duplicates a previous acquisition path")
        seen_paths.add(path)

        if path not in declared_source_paths:
            raise error_type(
                f"{path_field}: must match a path declared by the source specification"
            )

        _validate_acquisition_urls(
            entry["urls"],
            f"{entry_path}.urls",
            error_type,
        )


def _validate_index_inputs(
    inputs: object,
    artifact_field: str = "artifact_id",
) -> None:
    if not isinstance(inputs, list) or not inputs:
        _fail("$.inputs", "must be a nonempty list")

    seen_names: set[str] = set()
    for index, input_entry in enumerate(inputs):
        field_path = f"$.inputs[{index}]"
        entry = _require_exact_fields(
            input_entry,
            {"name", artifact_field},
            field_path,
        )

        name = entry["name"]
        if not isinstance(name, str) or not name:
            _fail(f"{field_path}.name", "must be a nonempty string")
        if name in seen_names:
            _fail(f"{field_path}.name", "duplicates a previous input name")
        seen_names.add(name)

        input_value = entry[artifact_field]
        if artifact_field == "artifact_id":
            if not isinstance(input_value, str) or not _ARTIFACT_ID_PATTERN.fullmatch(
                input_value
            ):
                _fail(
                    f"{field_path}.{artifact_field}",
                    "must be sha256: followed by 64 lowercase hexadecimal characters",
                )
        elif not isinstance(input_value, str) or not input_value:
            _fail(
                f"{field_path}.{artifact_field}",
                "must be a nonempty string",
            )


def validate_source_specification(specification: object) -> None:
    """Validate a source artifact specification without modifying it.

    This validates the source schema and canonical JSON value domain. It does
    not access the filesystem or validate acquisition metadata.
    """

    _validate_canonical_domain(specification)

    top_level = _require_exact_fields(
        specification,
        {"schema_version", "kind", "name", "release", "files", "outputs"},
        "$",
    )
    _validate_metadata(top_level, "source")
    _validate_source_files(top_level["files"])
    _validate_outputs(top_level["outputs"])


def validate_index_specification(specification: object) -> None:
    """Validate an index artifact specification without modifying it.

    This validates the index schema and canonical JSON value domain. It does
    not access the filesystem, resolve input artifacts, or interpret
    constraints.
    """

    _validate_canonical_domain(specification)

    top_level = _require_exact_fields(
        specification,
        {
            "schema_version",
            "kind",
            "name",
            "release",
            "inputs",
            "builder",
            "outputs",
        },
        "$",
        allowed_fields={"constraints"},
    )
    _validate_metadata(top_level, "index")
    _validate_index_inputs(top_level["inputs"])
    _validate_builder(top_level["builder"])
    _validate_constraints(top_level)
    _validate_outputs(top_level["outputs"])
