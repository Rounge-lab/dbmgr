import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from dbmgr.identity import canonical_specification_bytes
from dbmgr.loading import DefinitionLoadError, load_definition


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


@pytest.mark.parametrize(
    "filename",
    ["declaration.yaml", "declaration.yml", "declaration.YAML", "declaration.YML"],
)
def test_loads_valid_yaml_declaration(tmp_path: Path, filename: str) -> None:
    path = tmp_path / filename
    definition = declaration()
    path.write_text(yaml.safe_dump(definition), encoding="utf-8")

    assert load_definition(path) == definition


@pytest.mark.parametrize("filename", ["declaration.json", "declaration.JSON"])
def test_loads_valid_json_declaration(tmp_path: Path, filename: str) -> None:
    path = tmp_path / filename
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
    ) as error:
        load_definition(path)

    assert "line 6, column" in str(error.value)


def test_rejects_nested_duplicate_definition_json_keys(tmp_path: Path) -> None:
    path = tmp_path / "duplicate-definition.json"
    path.write_text(
        '{"name":"example","version":"1.0","downloads":['
        '{"path":"data/file","url":"https://example.org/file",'
        '"url":"https://mirror.example.org/file","sha256":"' + "a" * 64 + '"}]}',
        encoding="utf-8",
    )

    with pytest.raises(DefinitionLoadError, match="duplicate mapping key") as error:
        load_definition(path)

    assert str(path) in str(error.value)


@pytest.mark.parametrize(
    ("filename", "contents", "expected_location"),
    [
        ("bad-definition.yaml", "downloads: [\n", r"line 2, column"),
        ("bad-definition.json", '{"downloads": }', r"line 1, column"),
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


def test_malformed_yaml_diagnostic_redacts_url(tmp_path: Path) -> None:
    path = tmp_path / "malformed-secret.yaml"
    secret_url = "https://example.org/input?token=SECRET"
    path.write_text(
        f"downloads: [{secret_url}\n",
        encoding="utf-8",
    )

    with pytest.raises(DefinitionLoadError) as error:
        load_definition(path)

    message = str(error.value)
    assert str(path) in message
    assert "line" in message
    assert "column" in message
    assert secret_url not in message
    assert "SECRET" not in message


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


def test_rejects_legacy_definition_format(tmp_path: Path) -> None:
    path = tmp_path / "legacy.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "kind": "source",
                "name": "example-source",
                "release": "1.8.0",
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(DefinitionLoadError):
        load_definition(path)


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
