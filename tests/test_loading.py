import json
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from dbmgr.identity import artifact_id, canonical_specification_bytes
from dbmgr.loading import (
    CatalogLoadError,
    DefinitionLoadError,
    LockfileLoadError,
    load_catalog,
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


def declaration() -> dict[str, Any]:
    return {
        "name": "example-source",
        "version": "1.8.0",
        "downloads": [
            {
                "path": "data/sequences.fasta.gz",
                "url": "https://example.org/sequences.fasta.gz",
                "sha256": "a" * 64,
            }
        ],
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


def test_loads_valid_yaml_declaration(tmp_path: Path) -> None:
    path = tmp_path / "declaration.yaml"
    definition = declaration()
    path.write_text(yaml.safe_dump(definition), encoding="utf-8")

    assert load_definition(path) == definition


def test_loads_valid_json_declaration(tmp_path: Path) -> None:
    path = tmp_path / "declaration.json"
    definition = declaration()
    path.write_text(json.dumps(definition), encoding="utf-8")

    assert load_definition(path) == definition


def test_rejects_nested_duplicate_definition_yaml_keys(tmp_path: Path) -> None:
    path = tmp_path / "duplicate-definition.yaml"
    path.write_text(
        "name: example\n"
        'version: "1.0"\n'
        "downloads:\n"
        "  - path: data/file\n"
        "    url: https://example.org/file\n"
        "    url: https://mirror.example.org/file\n"
        f"    sha256: {'a' * 64}\n",
        encoding="utf-8",
    )

    with pytest.raises(
        DefinitionLoadError,
        match=r"duplicate-definition\.yaml.*duplicate mapping key",
    ):
        load_definition(path)


def test_rejects_nested_duplicate_definition_json_keys(tmp_path: Path) -> None:
    path = tmp_path / "duplicate-definition.json"
    path.write_text(
        '{"name":"example","version":"1.0","downloads":['
        '{"path":"data/file","url":"https://example.org/file",'
        '"url":"https://mirror.example.org/file","sha256":"' + "a" * 64 + '"}]}',
        encoding="utf-8",
    )

    with pytest.raises(DefinitionLoadError, match="duplicate mapping key"):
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
    definition = declaration()
    definition["version"] = ""
    path = tmp_path / "invalid-definition.json"
    path.write_text(json.dumps(definition), encoding="utf-8")

    with pytest.raises(DefinitionLoadError) as error:
        load_definition(path)

    assert f"{path}: $.version: must match [A-Za-z0-9][A-Za-z0-9._-]*" in str(
        error.value
    )


@pytest.mark.parametrize("quoted", [True, False])
def test_yaml_version_must_be_quoted(tmp_path: Path, quoted: bool) -> None:
    path = tmp_path / "version.yaml"
    version = '"1.1"' if quoted else "1.1"
    path.write_text(
        "name: example\n"
        f"version: {version}\n"
        "downloads:\n"
        "  - path: file\n"
        "    url: https://example.org/file\n"
        f"    sha256: {'a' * 64}\n",
        encoding="utf-8",
    )

    if quoted:
        loaded = load_definition(path)
        assert loaded["version"] == "1.1"
        assert isinstance(loaded["version"], str)
    else:
        with pytest.raises(DefinitionLoadError):
            load_definition(path)


def test_mapping_order_does_not_change_canonical_declaration(tmp_path: Path) -> None:
    definition = declaration()
    yaml_path = tmp_path / "declaration.yaml"
    json_path = tmp_path / "declaration.json"
    yaml_path.write_text(yaml.safe_dump(definition, sort_keys=True), encoding="utf-8")
    json_path.write_text(json.dumps(definition), encoding="utf-8")

    yaml_definition = load_definition(yaml_path)
    json_definition = load_definition(json_path)

    assert yaml_definition == json_definition
    assert canonical_specification_bytes(yaml_definition) == (
        canonical_specification_bytes(json_definition)
    )


def test_download_order_is_preserved_and_significant(tmp_path: Path) -> None:
    definition = declaration()
    definition["downloads"].append(
        {
            "path": "other/file",
            "url": "https://example.org/other",
            "sha256": "b" * 64,
        }
    )
    original_path = tmp_path / "original.json"
    reversed_path = tmp_path / "reversed.json"
    original_path.write_text(json.dumps(definition), encoding="utf-8")
    definition["downloads"].reverse()
    reversed_path.write_text(json.dumps(definition), encoding="utf-8")

    original = load_definition(original_path)
    reversed_definition = load_definition(reversed_path)

    assert reversed_definition["downloads"] == definition["downloads"]
    assert canonical_specification_bytes(original) != canonical_specification_bytes(
        reversed_definition
    )


def test_url_is_part_of_loaded_declaration(tmp_path: Path) -> None:
    definition = declaration()
    first_path = tmp_path / "first.json"
    second_path = tmp_path / "second.json"
    first_path.write_text(json.dumps(definition), encoding="utf-8")
    definition["downloads"][0]["url"] = "https://mirror.example.org/file"
    second_path.write_text(json.dumps(definition), encoding="utf-8")

    assert load_definition(first_path) != load_definition(second_path)


@pytest.mark.parametrize(
    ("contents", "message"),
    [
        (
            "defaults: &defaults {}\n<<: *defaults\n",
            "YAML merge keys are not supported",
        ),
        ("name: example\n7: value\n", "mapping keys must be strings"),
    ],
)
def test_declaration_rejects_unsafe_yaml_keys(
    tmp_path: Path, contents: str, message: str
) -> None:
    path = tmp_path / "keys.yaml"
    path.write_text(contents, encoding="utf-8")

    with pytest.raises(DefinitionLoadError, match=message):
        load_definition(path)


def test_declaration_invalid_utf8(tmp_path: Path) -> None:
    path = tmp_path / "invalid-definition.yaml"
    path.write_bytes(b"name: \xff")

    with pytest.raises(DefinitionLoadError, match=r"invalid-definition\.yaml.*UTF-8"):
        load_definition(path)


def test_declaration_unsupported_extension(tmp_path: Path) -> None:
    path = tmp_path / "definition.toml"
    path.write_text("", encoding="utf-8")

    with pytest.raises(DefinitionLoadError, match=r"definition\.toml.*unsupported"):
        load_definition(path)


def test_declaration_missing_file_propagates(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_definition(tmp_path / "missing.yaml")


def test_declaration_permission_error_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "definition.yaml"
    path.write_text(yaml.safe_dump(declaration()), encoding="utf-8")

    def deny_read(*args: object, **kwargs: object) -> bytes:
        raise PermissionError("simulated denial")

    monkeypatch.setattr(Path, "read_bytes", deny_read)

    with pytest.raises(PermissionError, match="simulated denial"):
        load_definition(path)


def test_declaration_loading_does_not_access_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition = declaration()
    path = tmp_path / "offline-definition.yaml"
    path.write_text(yaml.safe_dump(definition), encoding="utf-8")

    def fail_if_network_is_used(*args: object, **kwargs: object) -> None:
        raise AssertionError("declaration loading must not access the network")

    monkeypatch.setattr("socket.create_connection", fail_if_network_is_used)
    monkeypatch.setattr("urllib.request.urlopen", fail_if_network_is_used)

    assert load_definition(path) == definition


def catalog_fixture(tmp_path: Path) -> dict[str, object]:
    artifact_id_value = "sha256:" + "a" * 64
    return {
        "schema_version": 1,
        "artifacts": [
            {
                "id": artifact_id_value,
                "root": str(tmp_path / "first"),
                "manifest": str(tmp_path / "first-manifest.json"),
            },
            {
                "id": artifact_id_value,
                "root": str(tmp_path / "second"),
                "manifest": str(tmp_path / "second-manifest.json"),
            },
        ],
    }


@pytest.mark.parametrize("filename", ["catalog.yaml", "catalog.YML", "catalog.JSON"])
def test_loads_catalog_and_preserves_entry_order(tmp_path: Path, filename: str) -> None:
    catalog = catalog_fixture(tmp_path)
    path = tmp_path / filename
    if path.suffix.lower() == ".json":
        contents = json.dumps(catalog)
    else:
        contents = yaml.safe_dump(catalog)
    path.write_text(contents, encoding="utf-8")

    loaded = load_catalog(path)

    assert loaded == catalog
    entries = cast(list[dict[str, object]], loaded["artifacts"])
    assert entries[0]["root"] == str(tmp_path / "first")
    assert entries[1]["root"] == str(tmp_path / "second")
    assert entries[0]["id"] == entries[1]["id"]


@pytest.mark.parametrize("filename", ["empty.yaml", "empty.json"])
def test_loads_empty_catalog(tmp_path: Path, filename: str) -> None:
    path = tmp_path / filename
    catalog: dict[str, object] = {"schema_version": 1, "artifacts": []}
    contents = (
        json.dumps(catalog) if path.suffix == ".json" else yaml.safe_dump(catalog)
    )
    path.write_text(contents, encoding="utf-8")

    assert load_catalog(path) == catalog


@pytest.mark.parametrize(
    ("filename", "contents"),
    [
        (
            "duplicate-catalog.yaml",
            "schema_version: 1\nartifacts:\n  - id: first\n    id: second\n",
        ),
        (
            "duplicate-catalog.json",
            '{"schema_version":1,"artifacts":[{"id":"first","id":"second"}]}',
        ),
    ],
)
def test_rejects_duplicate_catalog_entry_keys(
    tmp_path: Path,
    filename: str,
    contents: str,
) -> None:
    path = tmp_path / filename
    path.write_text(contents, encoding="utf-8")

    with pytest.raises(CatalogLoadError, match="duplicate mapping key") as error:
        load_catalog(path)

    assert str(path) in str(error.value)


def test_rejects_catalog_yaml_merge_keys(tmp_path: Path) -> None:
    path = tmp_path / "merge-catalog.yaml"
    path.write_text(
        "schema_version: 1\nartifacts:\n  - &entry\n    id: first\n  - <<: *entry\n",
        encoding="utf-8",
    )

    with pytest.raises(CatalogLoadError, match="YAML merge keys are not supported"):
        load_catalog(path)


def test_rejects_catalog_nonstring_yaml_keys(tmp_path: Path) -> None:
    path = tmp_path / "nonstring-catalog.yaml"
    path.write_text("schema_version: 1\nartifacts:\n  - 7: value\n", encoding="utf-8")

    with pytest.raises(CatalogLoadError, match="mapping keys must be strings"):
        load_catalog(path)


@pytest.mark.parametrize(
    ("filename", "contents", "expected_location"),
    [
        ("bad-catalog.yaml", "artifacts: [\n", r"line 2, column"),
        ("bad-catalog.json", '{"artifacts": }', r"line 1, column"),
    ],
)
def test_reports_malformed_catalog_with_filename_and_location(
    tmp_path: Path,
    filename: str,
    contents: str,
    expected_location: str,
) -> None:
    path = tmp_path / filename
    path.write_text(contents, encoding="utf-8")

    with pytest.raises(CatalogLoadError, match=expected_location) as error:
        load_catalog(path)

    assert str(path) in str(error.value)


def test_catalog_invalid_utf8_includes_filename(tmp_path: Path) -> None:
    path = tmp_path / "invalid-catalog.yaml"
    path.write_bytes(b"schema_version: \xff")

    with pytest.raises(CatalogLoadError, match=r"invalid-catalog\.yaml.*UTF-8"):
        load_catalog(path)


def test_catalog_rejects_unsupported_extension(tmp_path: Path) -> None:
    path = tmp_path / "catalog.toml"
    path.write_text("", encoding="utf-8")

    with pytest.raises(CatalogLoadError, match=r"catalog\.toml.*unsupported"):
        load_catalog(path)


def test_catalog_schema_error_includes_filename_and_field_path(tmp_path: Path) -> None:
    catalog = catalog_fixture(tmp_path)
    entries = cast(list[dict[str, object]], catalog["artifacts"])
    entries[0]["root"] = "relative"
    path = tmp_path / "invalid-catalog.json"
    path.write_text(json.dumps(catalog), encoding="utf-8")

    with pytest.raises(
        CatalogLoadError,
        match=r"invalid-catalog\.json: \$\.artifacts\[0\]\.root:",
    ):
        load_catalog(path)


def test_catalog_missing_file_propagates_file_not_found(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_catalog(tmp_path / "missing.yaml")


def test_catalog_read_permission_error_propagates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "catalog.yaml"
    path.write_text(yaml.safe_dump(catalog_fixture(tmp_path)), encoding="utf-8")

    def deny_read(*args: object, **kwargs: object) -> bytes:
        raise PermissionError("simulated denial")

    monkeypatch.setattr(Path, "read_bytes", deny_read)

    with pytest.raises(PermissionError, match="simulated denial"):
        load_catalog(path)


def test_catalog_loading_does_not_access_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = catalog_fixture(tmp_path)
    path = tmp_path / "offline-catalog.yaml"
    path.write_text(yaml.safe_dump(catalog), encoding="utf-8")

    def fail_if_network_is_used(*args: object, **kwargs: object) -> None:
        raise AssertionError("catalog loading must not access the network")

    monkeypatch.setattr("socket.create_connection", fail_if_network_is_used)
    monkeypatch.setattr("urllib.request.urlopen", fail_if_network_is_used)

    assert load_catalog(path) == catalog
