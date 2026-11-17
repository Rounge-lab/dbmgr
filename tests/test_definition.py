from copy import deepcopy
from typing import Any

import pytest

from dbmgr.definition import DefinitionValidationError, validate_definition


def source_definition() -> dict[str, Any]:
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


def index_definition() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "kind": "index",
        "name": "example-tool-x-index",
        "release": "1.8.0",
        "inputs": [{"name": "sequences", "artifact": "example-source"}],
        "builder": {
            "name": "tool-x",
            "version": "2.4",
            "parameters": {"mode": "sensitive"},
        },
        "constraints": {"index_format": "tool-x-v2"},
        "outputs": {
            "tool_path": {"path": "data/index", "type": "prefix"},
            "required": [
                {"path": "data/index.lookup", "type": "file"},
                {"path": "data/index.data", "type": "file"},
            ],
        },
    }


def test_validates_source_definition() -> None:
    validate_definition(source_definition())


def test_validates_source_acquisition() -> None:
    definition = source_definition()
    definition["acquisition"] = {
        "files": [
            {
                "path": "data/sequences.fasta.gz",
                "urls": ["https://example.org/sequences.fasta.gz"],
            }
        ]
    }

    validate_definition(definition)


@pytest.mark.parametrize(
    ("acquisition", "message"),
    [
        ({"files": []}, "nonempty list"),
        (
            {
                "files": [
                    {"path": "other.file", "urls": ["https://example.org/file"]}
                ]
            },
            "must match a path declared",
        ),
        (
            {
                "files": [
                    {
                        "path": "data/sequences.fasta.gz",
                        "urls": ["https://user:password@example.org/file"],
                    }
                ]
            },
            "embedded credentials",
        ),
        (
            {
                "files": [
                    {
                        "path": "data/sequences.fasta.gz",
                        "urls": ["file:///tmp/file"],
                    }
                ]
            },
            "absolute HTTP",
        ),
        ({"files": [{"path": "../outside", "urls": ["https://example.org/file"]}]},
         "must not contain '.' or '..'"),
    ],
)
def test_rejects_invalid_source_acquisition(
    acquisition: object,
    message: str,
) -> None:
    definition = source_definition()
    definition["acquisition"] = acquisition

    with pytest.raises(DefinitionValidationError, match=message):
        validate_definition(definition)


def test_validates_index_definition_with_unresolved_input_name() -> None:
    definition = index_definition()
    definition["inputs"][0]["artifact"] = "definition-that-is-not-resolved"

    validate_definition(definition)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            lambda definition: definition.update({"unknown": "value"}),
            "unknown field",
        ),
        (
            lambda definition: definition.update({"schema_version": True}),
            r"\$\.schema_version",
        ),
        (
            lambda definition: definition.update({"kind": "other"}),
            r"\$\.kind",
        ),
        (
            lambda definition: definition["inputs"][0].update({"artifact": ""}),
            "nonempty string",
        ),
        (
            lambda definition: definition["inputs"][0].update({"id": "unexpected"}),
            "unknown field",
        ),
        (
            lambda definition: definition.update(
                {"acquisition": {"files": []}}
            ),
            "unknown field",
        ),
        (
            lambda definition: definition["builder"].update({"unknown": "value"}),
            "unknown field",
        ),
        (
            lambda definition: definition.update({"constraints": []}),
            r"\$\.constraints",
        ),
    ],
)
def test_rejects_invalid_or_unknown_index_definition_fields(
    mutate,
    message: str,
) -> None:
    definition = index_definition()
    mutate(definition)

    with pytest.raises(DefinitionValidationError, match=message):
        validate_definition(definition)


def test_rejects_duplicate_index_input_names() -> None:
    definition = index_definition()
    definition["inputs"].append(
        {"name": definition["inputs"][0]["name"], "artifact": "another-source"}
    )

    with pytest.raises(DefinitionValidationError, match="duplicates"):
        validate_definition(definition)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda definition: definition.update({"unknown": 1.5}),
        lambda definition: definition.update({1: "invalid-key"}),
        lambda definition: definition.update({"invalid": "\ud800"}),
        lambda definition: definition.update({"cycle": definition}),
    ],
    ids=["float", "non-string-key", "invalid-unicode", "cyclic-container"],
)
def test_rejects_canonical_domain_errors(mutate) -> None:
    definition = source_definition()
    mutate(definition)

    with pytest.raises(DefinitionValidationError, match=r"\$:"):
        validate_definition(definition)


@pytest.mark.parametrize(
    ("definition", "message"),
    [
        ({"schema_version": 1, "kind": "source"}, "missing required field"),
        (
            {
                "schema_version": 1,
                "kind": "index",
                "name": "index",
                "release": "1",
                "inputs": [],
                "builder": {"name": "tool", "version": "1", "parameters": {}},
                "outputs": {
                    "tool_path": {"path": "index", "type": "prefix"},
                    "required": [{"path": "index.data", "type": "file"}],
                },
            },
            "nonempty list",
        ),
    ],
)
def test_rejects_missing_or_invalid_definition_fields(
    definition: dict[str, Any],
    message: str,
) -> None:
    with pytest.raises(DefinitionValidationError, match=message):
        validate_definition(definition)


def test_validation_does_not_mutate_definition() -> None:
    definition = source_definition()
    definition["acquisition"] = {
        "files": [
            {
                "path": "data/sequences.fasta.gz",
                "urls": ["https://example.org/sequences.fasta.gz"],
            }
        ]
    }
    original = deepcopy(definition)

    validate_definition(definition)

    assert definition == original


def test_index_validation_does_not_mutate_definition() -> None:
    definition = index_definition()
    original = deepcopy(definition)

    validate_definition(definition)

    assert definition == original
