"""Acceptance tests for validated declaration equality and canonical serialization."""

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml

from dbmgr.identity import canonical_specification_bytes
from dbmgr.loading import load_definition


def declaration() -> dict[str, Any]:
    return {
        "name": "example-source",
        "version": "1.8.0",
        "downloads": [
            {
                "path": "input.txt",
                "url": "https://example.org/input.txt",
                "sha256": "a" * 64,
            }
        ],
    }


def test_canonical_serialization_matches_golden_vector() -> None:
    value = {"a": 1}

    assert canonical_specification_bytes(value) == b'{"a":1}'


def test_changing_download_checksum_changes_canonical_bytes() -> None:
    original = declaration()
    changed = declaration()
    changed["downloads"][0]["sha256"] = "b" * 64

    assert canonical_specification_bytes(original) != canonical_specification_bytes(
        changed
    )


def test_equivalent_yaml_and_json_declarations(tmp_path: Path) -> None:
    definition = declaration()
    yaml_path = tmp_path / "declaration.yaml"
    json_path = tmp_path / "declaration.json"

    yaml_path.write_text(yaml.safe_dump(definition), encoding="utf-8")
    json_path.write_text(json.dumps(definition), encoding="utf-8")

    yaml_definition = load_definition(yaml_path)
    json_definition = load_definition(json_path)

    assert yaml_definition == json_definition
    assert canonical_specification_bytes(yaml_definition) == (
        canonical_specification_bytes(json_definition)
    )


def test_changing_download_url_changes_canonical_bytes() -> None:
    original = declaration()
    changed = declaration()
    changed["downloads"][0]["url"] = "https://example.org/other-input.txt"

    assert canonical_specification_bytes(original) != canonical_specification_bytes(
        changed
    )


def test_reversing_download_order_changes_canonical_bytes() -> None:
    original = declaration()
    original["downloads"].append(
        {
            "path": "other.txt",
            "url": "https://example.org/other.txt",
            "sha256": "b" * 64,
        }
    )
    reversed_declaration = deepcopy(original)
    reversed_declaration["downloads"].reverse()

    assert canonical_specification_bytes(original) != canonical_specification_bytes(
        reversed_declaration
    )
