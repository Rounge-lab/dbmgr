"""Validation for in-memory source and index artifact definitions."""

from typing import NoReturn, cast

from dbmgr.identity import canonical_specification_bytes
from dbmgr.specification import (
    SpecificationValidationError,
    _require_exact_fields,
    _validate_builder,
    _validate_constraints,
    _validate_index_inputs,
    _validate_metadata,
    _validate_outputs,
    _validate_source_files,
    validate_acquisition,
)


class DefinitionValidationError(ValueError):
    """Raised when a definition does not match its schema."""


def _fail(field_path: str, message: str) -> NoReturn:
    raise DefinitionValidationError(f"{field_path}: {message}")


def _validate_definition_fields(definition: object) -> None:
    if not isinstance(definition, dict):
        _fail("$", "must be an object")

    definition_mapping = cast(dict[str, object], definition)
    kind = definition_mapping.get("kind")
    if kind == "source":
        source = _require_exact_fields(
            definition,
            {"schema_version", "kind", "name", "release", "files", "outputs"},
            "$",
            allowed_fields={"acquisition"},
        )
        _validate_metadata(source, "source")
        _validate_source_files(source["files"])
        _validate_outputs(source["outputs"])

        if "acquisition" in source:
            file_entries = cast(list[dict[str, object]], source["files"])
            declared_paths = {cast(str, entry["path"]) for entry in file_entries}
            validate_acquisition(
                source["acquisition"],
                "$.acquisition",
                declared_paths,
                DefinitionValidationError,
            )
        return

    if kind == "index":
        index = _require_exact_fields(
            definition,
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
        _validate_metadata(index, "index")
        _validate_index_inputs(index["inputs"], artifact_field="artifact")
        _validate_builder(index["builder"])
        _validate_constraints(index)
        _validate_outputs(index["outputs"])
        return

    _fail("$.kind", 'must be either "source" or "index"')


def validate_definition(definition: object) -> None:
    """Validate a pipeline source or index definition without modifying it.

    Input names on index definitions remain unresolved artifact names. This
    function does not calculate identities, resolve references, or access the
    filesystem.
    """

    try:
        canonical_specification_bytes(definition)
    except (TypeError, ValueError) as error:
        raise DefinitionValidationError(f"$: {error}") from error

    try:
        _validate_definition_fields(definition)
    except SpecificationValidationError as error:
        raise DefinitionValidationError(str(error)) from error
