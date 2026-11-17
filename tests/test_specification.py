import re
from copy import deepcopy
from typing import Any

import pytest

from dbmgr.identity import artifact_id
from dbmgr.specification import (
    SpecificationValidationError,
    validate_index_specification,
    validate_source_specification,
)


def valid_source_specification(
    checksum_origin: str = "upstream",
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "kind": "source",
        "name": "example-source",
        "release": "1.8.0",
        "files": [
            {
                "path": "data/sequences.fasta.gz",
                "sha256": "a" * 64,
                "checksum_origin": checksum_origin,
            }
        ],
        "outputs": {
            "tool_path": {"path": "data", "type": "directory"},
            "required": [
                {"path": "data/sequences.fasta.gz", "type": "file"},
            ],
        },
    }


def valid_index_specification(
    *,
    include_constraints: bool = False,
    parameters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    specification: dict[str, Any] = {
        "schema_version": 1,
        "kind": "index",
        "name": "example-tool-x-index",
        "release": "1.8.0",
        "inputs": [
            {
                "name": "sequences",
                "artifact_id": "sha256:" + "a" * 64,
            }
        ],
        "builder": {
            "name": "tool-x",
            "version": "2.4",
            "parameters": parameters
            if parameters is not None
            else {"mode": "sensitive"},
        },
        "outputs": {
            "tool_path": {"path": "data/index", "type": "prefix"},
            "required": [
                {"path": "data/index.lookup", "type": "file"},
                {"path": "data/index.data", "type": "file"},
            ],
        },
    }
    if include_constraints:
        specification["constraints"] = {"index_format": "tool-x-v2"}
    return specification


def test_valid_source_specification() -> None:
    validate_source_specification(valid_source_specification())


@pytest.mark.parametrize("checksum_origin", ["upstream", "local"])
def test_accepts_both_checksum_origins(checksum_origin: str) -> None:
    validate_source_specification(valid_source_specification(checksum_origin))


@pytest.mark.parametrize(
    ("mutate", "field_path"),
    [
        (
            lambda spec: spec.update({"extra": "value"}),
            "$.extra",
        ),
        (
            lambda spec: spec.pop("release"),
            "$.release",
        ),
        (
            lambda spec: spec.update({"schema_version": True}),
            "$.schema_version",
        ),
        (
            lambda spec: spec.update({"kind": "index"}),
            "$.kind",
        ),
        (
            lambda spec: spec.update({"name": ""}),
            "$.name",
        ),
        (
            lambda spec: spec.update({"release": 1}),
            "$.release",
        ),
        (
            lambda spec: spec.update({"files": []}),
            "$.files",
        ),
        (
            lambda spec: spec["files"][0].update({"unknown": "value"}),
            "$.files[0].unknown",
        ),
        (
            lambda spec: spec["files"][0].pop("checksum_origin"),
            "$.files[0].checksum_origin",
        ),
        (
            lambda spec: spec["files"][0].update({"sha256": "A" * 64}),
            "$.files[0].sha256",
        ),
        (
            lambda spec: spec["files"][0].update({"checksum_origin": "unknown"}),
            "$.files[0].checksum_origin",
        ),
        (
            lambda spec: spec["outputs"].update({"unknown": "value"}),
            "$.outputs.unknown",
        ),
        (
            lambda spec: spec["outputs"]["tool_path"].update({"type": "unknown"}),
            "$.outputs.tool_path.type",
        ),
        (
            lambda spec: spec["outputs"].update({"required": []}),
            "$.outputs.required",
        ),
        (
            lambda spec: spec["outputs"]["required"][0].update({"type": "prefix"}),
            "$.outputs.required[0].type",
        ),
    ],
)
def test_rejects_invalid_specifications(mutate, field_path: str) -> None:
    specification = valid_source_specification()
    mutate(specification)

    with pytest.raises(SpecificationValidationError, match=re.escape(field_path)):
        validate_source_specification(specification)


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/absolute/path",
        "data//file",
        "data/",
        "./data/file",
        "data/./file",
        "../file",
        "data/../file",
        r"data\file",
        "C:/data/file",
        "C:data/file",
        "data/\x00file",
    ],
)
def test_rejects_invalid_file_paths(path: str) -> None:
    specification = valid_source_specification()
    specification["files"][0]["path"] = path

    with pytest.raises(SpecificationValidationError, match=r"\$\.files\[0\]\.path"):
        validate_source_specification(specification)


def test_rejects_duplicate_file_paths() -> None:
    specification = valid_source_specification()
    specification["files"].append(deepcopy(specification["files"][0]))

    with pytest.raises(SpecificationValidationError, match="duplicates"):
        validate_source_specification(specification)


def test_rejects_duplicate_required_paths() -> None:
    specification = valid_source_specification()
    specification["outputs"]["required"].append(
        deepcopy(specification["outputs"]["required"][0])
    )

    with pytest.raises(SpecificationValidationError, match="duplicates"):
        validate_source_specification(specification)


def test_rejects_invalid_tool_path_and_required_paths() -> None:
    specification = valid_source_specification()
    specification["outputs"]["tool_path"]["path"] = "data/../sequences"

    with pytest.raises(
        SpecificationValidationError,
        match=r"\$\.outputs\.tool_path\.path",
    ):
        validate_source_specification(specification)

    specification = valid_source_specification()
    specification["outputs"]["required"][0]["path"] = "/absolute/file"

    with pytest.raises(
        SpecificationValidationError,
        match=r"\$\.outputs\.required\[0\]\.path",
    ):
        validate_source_specification(specification)


def test_validation_does_not_mutate_input() -> None:
    specification = valid_source_specification()
    original = deepcopy(specification)

    validate_source_specification(specification)

    assert specification == original


def test_checksum_origin_is_part_of_artifact_identity() -> None:
    upstream = valid_source_specification("upstream")
    local = valid_source_specification("local")

    validate_source_specification(upstream)
    validate_source_specification(local)

    assert artifact_id(upstream) != artifact_id(local)


@pytest.mark.parametrize("include_constraints", [False, True])
def test_valid_index_specification(include_constraints: bool) -> None:
    validate_index_specification(
        valid_index_specification(include_constraints=include_constraints)
    )


def test_index_accepts_empty_parameters_and_constraints() -> None:
    specification = valid_index_specification(
        include_constraints=True,
        parameters={},
    )
    specification["constraints"] = {}

    validate_index_specification(specification)


@pytest.mark.parametrize(
    ("mutate", "field_path"),
    [
        (
            lambda spec: spec.pop("release"),
            "$.release",
        ),
        (
            lambda spec: spec.update({"unexpected": "value"}),
            "$.unexpected",
        ),
        (
            lambda spec: spec.update({"schema_version": True}),
            "$.schema_version",
        ),
        (
            lambda spec: spec.update({"kind": "source"}),
            "$.kind",
        ),
        (
            lambda spec: spec.update({"name": ""}),
            "$.name",
        ),
        (
            lambda spec: spec.update({"release": ""}),
            "$.release",
        ),
        (
            lambda spec: spec.update({"inputs": []}),
            "$.inputs",
        ),
        (
            lambda spec: spec["inputs"][0].pop("artifact_id"),
            "$.inputs[0].artifact_id",
        ),
        (
            lambda spec: spec["inputs"][0].update({"extra": "value"}),
            "$.inputs[0].extra",
        ),
        (
            lambda spec: spec["inputs"][0].update({"name": ""}),
            "$.inputs[0].name",
        ),
        (
            lambda spec: spec["inputs"][0].update({"artifact_id": "invalid"}),
            "$.inputs[0].artifact_id",
        ),
        (
            lambda spec: spec["builder"].pop("version"),
            "$.builder.version",
        ),
        (
            lambda spec: spec["builder"].update({"unknown": "value"}),
            "$.builder.unknown",
        ),
        (
            lambda spec: spec["builder"].update({"name": ""}),
            "$.builder.name",
        ),
        (
            lambda spec: spec["builder"].update({"version": ""}),
            "$.builder.version",
        ),
        (
            lambda spec: spec["builder"].update({"parameters": []}),
            "$.builder.parameters",
        ),
        (
            lambda spec: spec.update({"constraints": []}),
            "$.constraints",
        ),
        (
            lambda spec: spec["outputs"]["required"].clear(),
            "$.outputs.required",
        ),
        (
            lambda spec: spec["outputs"]["tool_path"].update({"type": "unknown"}),
            "$.outputs.tool_path.type",
        ),
    ],
)
def test_rejects_invalid_index_specifications(mutate, field_path: str) -> None:
    specification = valid_index_specification()
    mutate(specification)

    with pytest.raises(SpecificationValidationError, match=re.escape(field_path)):
        validate_index_specification(specification)


def test_rejects_duplicate_index_input_names() -> None:
    specification = valid_index_specification()
    specification["inputs"].append(
        {
            "name": specification["inputs"][0]["name"],
            "artifact_id": "sha256:" + "b" * 64,
        }
    )

    with pytest.raises(
        SpecificationValidationError,
        match=r"\$\.inputs\[1\]\.name: duplicates",
    ):
        validate_index_specification(specification)


def test_rejects_noncanonical_nested_index_values() -> None:
    specification = valid_index_specification()
    specification["builder"]["parameters"]["threshold"] = 1.5

    with pytest.raises(SpecificationValidationError, match=r"\$:"):
        validate_index_specification(specification)


def test_index_validation_does_not_mutate_input() -> None:
    specification = valid_index_specification(include_constraints=True)
    original = deepcopy(specification)

    validate_index_specification(specification)

    assert specification == original


@pytest.mark.parametrize(
    "mutate",
    [
        lambda spec: spec["builder"].update({"version": "2.5"}),
        lambda spec: spec["builder"]["parameters"].update({"mode": "fast"}),
        lambda spec: spec["inputs"][0].update({"artifact_id": "sha256:" + "b" * 64}),
        lambda spec: spec["outputs"]["required"][0].update(
            {"path": "data/index.other"}
        ),
    ],
)
def test_identity_changes_when_index_specification_changes(mutate) -> None:
    original = valid_index_specification()
    changed = deepcopy(original)
    mutate(changed)

    validate_index_specification(original)
    validate_index_specification(changed)

    assert artifact_id(original) != artifact_id(changed)
