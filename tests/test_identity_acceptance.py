"""Acceptance tests for stable artifact identity across formats and changes."""

import json
from pathlib import Path
from typing import Any

import yaml

from dbmgr.identity import artifact_id, canonical_specification_bytes
from dbmgr.loading import _parse_document
from dbmgr.specification import validate_source_specification


def source_specification() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "kind": "source",
        "name": "example-source",
        "release": "1.8.0",
        "files": [
            {
                "path": "data/sequences.fasta.gz",
                "sha256": "a" * 64,
                "checksum_origin": "upstream",
            }
        ],
        "outputs": {
            "tool_path": {"path": "data", "type": "directory"},
            "required": [
                {"path": "data/sequences.fasta.gz", "type": "file"},
            ],
        },
    }


def test_canonical_serialization_matches_golden_vector() -> None:
    specification = {"a": 1}

    assert canonical_specification_bytes(specification) == b'{"a":1}'
    assert (
        artifact_id(specification) == "sha256:015abd7f5cc57a2dd94b7590f04ad808"
        "4273905ee33ec5cebeae62276a97f862"
    )


def test_changing_source_checksum_changes_artifact_id() -> None:
    original = source_specification()
    changed = source_specification()
    changed["files"][0]["sha256"] = "b" * 64

    assert artifact_id(original) != artifact_id(changed)


def test_equivalent_yaml_and_json_specifications_have_same_id(
    tmp_path: Path,
) -> None:
    specification = source_specification()
    yaml_path = tmp_path / "source.yaml"
    json_path = tmp_path / "source.json"

    yaml_path.write_text(yaml.safe_dump(specification), encoding="utf-8")
    json_path.write_text(json.dumps(specification), encoding="utf-8")

    yaml_specification = _parse_document(yaml_path, ValueError)
    json_specification = _parse_document(json_path, ValueError)
    validate_source_specification(yaml_specification)
    validate_source_specification(json_specification)

    assert artifact_id(yaml_specification) == artifact_id(json_specification)
