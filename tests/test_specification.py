from copy import deepcopy
import re
from typing import Any

import pytest

from dbmgr.identity import artifact_id
from dbmgr.specification import (
    SpecificationValidationError,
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

    with pytest.raises(
        SpecificationValidationError, match=re.escape(field_path)
    ):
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
