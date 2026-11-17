import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from dbmgr.identity import artifact_id
from dbmgr.loading import (
    DefinitionLoadError,
    LockfileLoadError,
    load_definition,
    load_lockfile,
)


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


def valid_lockfile() -> dict[str, Any]:
    specification = source_specification()
    source_id = artifact_id(specification)
    return {
        "schema_version": 1,
        "artifacts": {
            source_id: {
                "specification": specification,
                "acquisition": {
                    "files": [
                        {
                            "path": "data/sequences.fasta.gz",
                            "urls": [
                                "https://example.org/sequences.fasta.gz",
                            ],
                        }
                    ]
                },
            }
        },
        "requirements": {
            "example-source": {"acceptable": [source_id]},
        },
    }


def source_definition() -> dict[str, Any]:
    return source_specification()


def index_definition() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "kind": "index",
        "name": "example-index",
        "release": "1.8.0",
        "inputs": [{"name": "source", "artifact": "example-source"}],
        "builder": {
            "name": "tool-x",
            "version": "2.4",
            "parameters": {"mode": "sensitive"},
        },
        "outputs": {
            "tool_path": {"path": "data/index", "type": "prefix"},
            "required": [{"path": "data/index.data", "type": "file"}],
        },
    }


def test_loads_valid_yaml_lockfile(tmp_path: Path) -> None:
    path = tmp_path / "databases.YAML"
    lockfile = valid_lockfile()
    path.write_text(yaml.safe_dump(lockfile), encoding="utf-8")

    assert load_lockfile(path) == lockfile


def test_loads_valid_json_lockfile(tmp_path: Path) -> None:
    path = tmp_path / "databases.JSON"
    lockfile = valid_lockfile()
    path.write_text(json.dumps(lockfile), encoding="utf-8")

    assert load_lockfile(path) == lockfile


def test_rejects_nested_duplicate_yaml_keys(tmp_path: Path) -> None:
    path = tmp_path / "duplicate.yaml"
    path.write_text(
        "schema_version: 1\n"
        "artifacts: {}\n"
        "requirements:\n"
        "  example:\n"
        "    acceptable: []\n"
        "    acceptable: []\n",
        encoding="utf-8",
    )

    with pytest.raises(LockfileLoadError, match=r"duplicate\.yaml.*line 6, column"):
        load_lockfile(path)


def test_rejects_nested_duplicate_json_keys(tmp_path: Path) -> None:
    path = tmp_path / "duplicate.json"
    path.write_text(
        '{"schema_version":1,"artifacts":{},'
        '"requirements":{"example":{"acceptable":[],"acceptable":[]}}}',
        encoding="utf-8",
    )

    with pytest.raises(
        LockfileLoadError, match=r"duplicate\.json.*duplicate mapping key"
    ):
        load_lockfile(path)


def test_rejects_non_string_yaml_mapping_keys(tmp_path: Path) -> None:
    path = tmp_path / "non-string-key.yaml"
    path.write_text(
        "schema_version: 1\nartifacts: {}\nrequirements:\n  7:\n    acceptable: []\n",
        encoding="utf-8",
    )

    with pytest.raises(
        LockfileLoadError,
        match=r"non-string-key\.yaml.*mapping keys must be strings",
    ):
        load_lockfile(path)


def test_rejects_yaml_merge_keys(tmp_path: Path) -> None:
    path = tmp_path / "merge.yaml"
    path.write_text(
        "defaults: &defaults\n"
        "  acceptable: []\n"
        "schema_version: 1\n"
        "artifacts: {}\n"
        "requirements:\n"
        "  example:\n"
        "    <<: *defaults\n",
        encoding="utf-8",
    )

    with pytest.raises(
        LockfileLoadError,
        match=r"merge\.yaml.*YAML merge keys are not supported",
    ):
        load_lockfile(path)


@pytest.mark.parametrize(
    ("filename", "contents", "expected_location"),
    [
        ("malformed.yaml", "schema_version: [\n", r"line 2, column"),
        ("malformed.json", '{"schema_version": }', r"line 1, column"),
    ],
)
def test_reports_malformed_input_with_filename_and_location(
    tmp_path: Path,
    filename: str,
    contents: str,
    expected_location: str,
) -> None:
    path = tmp_path / filename
    path.write_text(contents, encoding="utf-8")

    with pytest.raises(LockfileLoadError, match=expected_location) as error:
        load_lockfile(path)

    assert str(path) in str(error.value)


def test_rejects_unsupported_extension(tmp_path: Path) -> None:
    path = tmp_path / "databases.toml"
    path.write_text("", encoding="utf-8")

    with pytest.raises(LockfileLoadError, match=r"databases\.toml.*unsupported"):
        load_lockfile(path)


def test_reports_invalid_utf8_with_filename(tmp_path: Path) -> None:
    path = tmp_path / "invalid.yaml"
    path.write_bytes(b"schema_version: \xff")

    with pytest.raises(LockfileLoadError, match=r"invalid\.yaml.*UTF-8"):
        load_lockfile(path)


def test_schema_error_includes_filename_and_field_path(tmp_path: Path) -> None:
    lockfile = valid_lockfile()
    lockfile["schema_version"] = 2
    path = tmp_path / "invalid-schema.json"
    path.write_text(json.dumps(lockfile), encoding="utf-8")

    with pytest.raises(
        LockfileLoadError,
        match=r"invalid-schema\.json: \$\.schema_version: must be the integer 1",
    ):
        load_lockfile(path)


def test_loading_does_not_access_the_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lockfile = valid_lockfile()
    path = tmp_path / "offline.yaml"
    path.write_text(yaml.safe_dump(lockfile), encoding="utf-8")

    def fail_if_network_is_used(*args: object, **kwargs: object) -> None:
        raise AssertionError("lockfile loading must not access the network")

    monkeypatch.setattr("socket.create_connection", fail_if_network_is_used)
    monkeypatch.setattr("urllib.request.urlopen", fail_if_network_is_used)

    assert load_lockfile(path) == lockfile


def test_loads_valid_yaml_source_definition(tmp_path: Path) -> None:
    path = tmp_path / "source.yaml"
    definition = source_definition()
    path.write_text(yaml.safe_dump(definition), encoding="utf-8")

    assert load_definition(path) == definition


def test_loads_valid_json_index_definition(tmp_path: Path) -> None:
    path = tmp_path / "index.json"
    definition = index_definition()
    path.write_text(json.dumps(definition), encoding="utf-8")

    assert load_definition(path) == definition


def test_rejects_nested_duplicate_definition_yaml_keys(tmp_path: Path) -> None:
    path = tmp_path / "duplicate-definition.yaml"
    path.write_text(
        "schema_version: 1\n"
        "kind: source\n"
        "name: example\n"
        "release: '1.0'\n"
        "files:\n"
        "  - path: data/file\n"
        "    sha256: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n"
        "    checksum_origin: upstream\n"
        "outputs:\n"
        "  tool_path:\n"
        "    path: data\n"
        "    type: directory\n"
        "  required:\n"
        "    - path: data/file\n"
        "      type: file\n"
        "acquisition:\n"
        "  files:\n"
        "    - path: data/file\n"
        "      urls: [https://example.org/file]\n"
        "      urls: [https://mirror.example.org/file]\n",
        encoding="utf-8",
    )

    with pytest.raises(
        DefinitionLoadError,
        match=r"duplicate-definition\.yaml.*duplicate mapping key",
    ):
        load_definition(path)


@pytest.mark.parametrize(
    ("filename", "contents", "expected_location"),
    [
        ("bad-definition.yaml", "kind: [\n", r"line 2, column"),
        ("bad-definition.json", '{"kind": }', r"line 1, column"),
    ],
)
def test_reports_malformed_definition_with_filename_and_location(
    tmp_path: Path,
    filename: str,
    contents: str,
    expected_location: str,
) -> None:
    path = tmp_path / filename
    path.write_text(contents, encoding="utf-8")

    with pytest.raises(DefinitionLoadError, match=expected_location) as error:
        load_definition(path)

    assert str(path) in str(error.value)


def test_definition_validation_error_includes_filename_and_field_path(
    tmp_path: Path,
) -> None:
    definition = source_definition()
    definition["release"] = ""
    path = tmp_path / "invalid-definition.json"
    path.write_text(json.dumps(definition), encoding="utf-8")

    with pytest.raises(
        DefinitionLoadError,
        match=r"invalid-definition\.json: \$\.release: must be a nonempty string",
    ):
        load_definition(path)
