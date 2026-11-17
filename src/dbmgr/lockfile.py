"""Validation for in-memory artifact lockfiles."""

import re
from collections.abc import Mapping
from typing import NoReturn, cast
from urllib.parse import urlsplit

from dbmgr.identity import artifact_id, canonical_specification_bytes
from dbmgr.specification import (
    SpecificationValidationError,
    validate_index_specification,
    validate_source_specification,
)


class LockfileValidationError(ValueError):
    """Raised when a lockfile does not match its schema or references."""


_ARTIFACT_ID_PATTERN = re.compile(r"sha256:[0-9a-f]{64}\Z")
_WINDOWS_DRIVE_PATTERN = re.compile(r"[A-Za-z]:")


def _fail(field_path: str, message: str) -> NoReturn:
    raise LockfileValidationError(f"{field_path}: {message}")


def _require_fields(
    value: object,
    required_fields: set[str],
    field_path: str,
    optional_fields: set[str] | None = None,
) -> Mapping[str, object]:
    if not isinstance(value, dict):
        _fail(field_path, "must be an object")

    mapping = cast(dict[str, object], value)
    optional = optional_fields or set()
    actual_fields = set(mapping)

    for field in sorted(actual_fields - required_fields - optional):
        _fail(f"{field_path}.{field}", "unknown field")
    for field in sorted(required_fields - actual_fields):
        _fail(f"{field_path}.{field}", "missing required field")

    return mapping


def _validate_relative_path(value: object, field_path: str) -> str:
    if not isinstance(value, str) or not value:
        _fail(field_path, "must be a nonempty relative POSIX path")
    if "\x00" in value:
        _fail(field_path, "must not contain NUL")
    if "\\" in value:
        _fail(field_path, "must use POSIX path separators")
    if value.startswith("/") or _WINDOWS_DRIVE_PATTERN.match(value):
        _fail(field_path, "must be relative")

    components = value.split("/")
    if any(component == "" for component in components):
        _fail(field_path, "must not contain empty path components")
    if any(component in (".", "..") for component in components):
        _fail(field_path, "must not contain '.' or '..' path components")

    return value


def _validate_url(value: object, field_path: str) -> None:
    if not isinstance(value, str) or not value:
        _fail(field_path, "must be a nonempty HTTP(S) URL")
    if any(character.isspace() or ord(character) < 32 for character in value):
        _fail(field_path, "must not contain whitespace or control characters")

    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        # Accessing port also validates malformed port syntax.
        _port = parsed.port
    except ValueError:
        _fail(field_path, "must be a valid HTTP(S) URL")

    if (
        parsed.scheme.lower() not in ("http", "https")
        or not parsed.netloc
        or not hostname
    ):
        _fail(field_path, "must be an absolute HTTP(S) URL")
    if parsed.username is not None or parsed.password is not None:
        _fail(field_path, "must not contain embedded credentials")


def _validate_acquisition(
    acquisition: object,
    field_path: str,
    declared_source_paths: set[str],
) -> None:
    acquisition_mapping = _require_fields(
        acquisition,
        {"files"},
        field_path,
    )
    files = acquisition_mapping["files"]
    if not isinstance(files, list) or not files:
        _fail(f"{field_path}.files", "must be a nonempty list")

    seen_paths: set[str] = set()
    for index, file_entry in enumerate(files):
        entry_path = f"{field_path}.files[{index}]"
        entry = _require_fields(file_entry, {"path", "urls"}, entry_path)

        path = _validate_relative_path(entry["path"], f"{entry_path}.path")
        if path in seen_paths:
            _fail(f"{entry_path}.path", "duplicates a previous acquisition path")
        seen_paths.add(path)

        if path not in declared_source_paths:
            _fail(
                f"{entry_path}.path",
                "must match a path declared by the source specification",
            )

        urls = entry["urls"]
        if not isinstance(urls, list) or not urls:
            _fail(f"{entry_path}.urls", "must be a nonempty list")
        for url_index, url in enumerate(urls):
            _validate_url(url, f"{entry_path}.urls[{url_index}]")


def _validate_artifact_specification(
    specification: object,
    field_path: str,
) -> str:
    if not isinstance(specification, dict):
        _fail(field_path, "must be an object")

    kind = specification.get("kind")
    try:
        if kind == "source":
            validate_source_specification(specification)
        elif kind == "index":
            validate_index_specification(specification)
        else:
            _fail(f"{field_path}.kind", 'must be either "source" or "index"')
    except SpecificationValidationError as error:
        detail = str(error)
        if detail.startswith("$"):
            detail = field_path + detail[1:]
        else:
            detail = f"{field_path}: {detail}"
        raise LockfileValidationError(detail) from error

    return cast(str, kind)


def _validate_requirements(
    requirements: object,
    artifact_ids: set[str],
) -> None:
    if not isinstance(requirements, dict):
        _fail("$.requirements", "must be an object")

    for requirement_name, requirement_value in requirements.items():
        if not isinstance(requirement_name, str) or not requirement_name:
            _fail("$.requirements", "requirement names must be nonempty strings")

        field_path = f"$.requirements.{requirement_name}"
        requirement = _require_fields(
            requirement_value,
            {"acceptable"},
            field_path,
        )
        acceptable = requirement["acceptable"]
        if not isinstance(acceptable, list) or not acceptable:
            _fail(f"{field_path}.acceptable", "must be a nonempty list")

        seen_ids: set[str] = set()
        for index, candidate in enumerate(acceptable):
            candidate_path = f"{field_path}.acceptable[{index}]"
            if not isinstance(candidate, str) or not _ARTIFACT_ID_PATTERN.fullmatch(
                candidate
            ):
                _fail(
                    candidate_path,
                    "must be sha256: followed by 64 lowercase hexadecimal characters",
                )
            if candidate in seen_ids:
                _fail(candidate_path, "duplicates a previous acceptable artifact ID")
            seen_ids.add(candidate)
            if candidate not in artifact_ids:
                _fail(
                    candidate_path, "references an artifact missing from the lockfile"
                )


def _validate_artifacts(
    artifacts_value: object,
) -> tuple[set[str], dict[str, Mapping[str, object]]]:
    if not isinstance(artifacts_value, dict):
        _fail("$.artifacts", "must be an object")

    artifacts = cast(dict[str, object], artifacts_value)
    artifact_ids: set[str] = set(artifacts)
    specifications: dict[str, Mapping[str, object]] = {}

    for artifact_id_value, artifact_value in artifacts.items():
        artifact_path = f"$.artifacts.{artifact_id_value}"
        if not isinstance(artifact_id_value, str) or not _ARTIFACT_ID_PATTERN.fullmatch(
            artifact_id_value
        ):
            _fail(
                "$.artifacts",
                "keys must be sha256: followed by 64 lowercase hexadecimal characters",
            )

        artifact_entry = _require_fields(
            artifact_value,
            {"specification"},
            artifact_path,
            optional_fields={"acquisition"},
        )
        specification_value = artifact_entry["specification"]
        kind = _validate_artifact_specification(
            specification_value,
            f"{artifact_path}.specification",
        )
        specification = cast(Mapping[str, object], specification_value)

        calculated_id = artifact_id(specification_value)
        if calculated_id != artifact_id_value:
            _fail(
                f"{artifact_path}.specification",
                f"ID mismatch; specification calculates to {calculated_id}",
            )

        if "acquisition" in artifact_entry:
            if kind != "source":
                _fail(
                    f"{artifact_path}.acquisition",
                    "is only valid for source artifacts",
                )
            source_paths = {
                cast(str, file_entry["path"])
                for file_entry in cast(list[dict[str, object]], specification["files"])
            }
            _validate_acquisition(
                artifact_entry["acquisition"],
                f"{artifact_path}.acquisition",
                source_paths,
            )

        specifications[artifact_id_value] = specification

    return artifact_ids, specifications


def _validate_input_references(
    specifications: Mapping[str, Mapping[str, object]],
    artifact_ids: set[str],
) -> None:
    for artifact_id_value, specification in specifications.items():
        if specification.get("kind") != "index":
            continue
        inputs = cast(list[dict[str, object]], specification["inputs"])
        for input_index, input_entry in enumerate(inputs):
            input_id = cast(str, input_entry["artifact_id"])
            if input_id not in artifact_ids:
                _fail(
                    f"$.artifacts.{artifact_id_value}.specification.inputs"
                    f"[{input_index}].artifact_id",
                    "references an artifact missing from the lockfile",
                )


def _reject_input_cycles(
    specifications: Mapping[str, Mapping[str, object]],
) -> None:
    state: dict[str, int] = {}
    active_stack: list[str] = []

    def visit(artifact: str) -> None:
        artifact_state = state.get(artifact, 0)
        if artifact_state == 2:
            return
        if artifact_state == 1:
            cycle_start = active_stack.index(artifact)
            cycle = active_stack[cycle_start:] + [artifact]
            _fail(
                f"$.artifacts.{artifact}.specification.inputs",
                "input cycle detected: " + " -> ".join(cycle),
            )

        state[artifact] = 1
        active_stack.append(artifact)
        specification = specifications[artifact]
        if specification.get("kind") == "index":
            inputs = cast(list[dict[str, object]], specification["inputs"])
            for input_entry in inputs:
                input_id = cast(str, input_entry["artifact_id"])
                if input_id not in specifications:
                    # Missing references are reported before cycle detection.
                    continue
                visit(input_id)
        active_stack.pop()
        state[artifact] = 2

    for artifact_id_value in specifications:
        visit(artifact_id_value)


def validate_lockfile(lockfile: object) -> None:
    """Validate an in-memory lockfile without loading or modifying it.

    This checks the canonical JSON value domain, artifact specifications and
    IDs, strict acquisition metadata, requirement candidates, input references,
    and cycles in the input graph.
    """

    try:
        canonical_specification_bytes(lockfile)
    except (TypeError, ValueError) as error:
        raise LockfileValidationError(f"$: {error}") from error

    top_level = _require_fields(
        lockfile,
        {"schema_version", "artifacts", "requirements"},
        "$",
    )
    schema_version = top_level["schema_version"]
    if type(schema_version) is not int or schema_version != 1:
        _fail("$.schema_version", "must be the integer 1")

    artifact_ids, specifications = _validate_artifacts(top_level["artifacts"])
    _validate_input_references(specifications, artifact_ids)
    _validate_requirements(top_level["requirements"], artifact_ids)
    _reject_input_cycles(specifications)
