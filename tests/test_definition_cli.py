import json
from pathlib import Path
from typing import Any

import pytest

from dbmgr.cli import main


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


def write_definition(tmp_path: Path, definition: object) -> Path:
    path = tmp_path / "definition.json"
    path.write_text(json.dumps(definition), encoding="utf-8")
    return path


def test_valid_declaration_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_definition(tmp_path, declaration())

    assert main(["validate-definition", str(path)]) == 0
    captured = capsys.readouterr()
    assert captured.out == f"Valid definition: {path}\n"
    assert captured.err == ""


def test_valid_declaration_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_definition(tmp_path, declaration())

    assert main(["validate-definition", str(path), "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "valid": True,
        "path": str(path),
        "type": "definition",
    }
    assert captured.err == ""


def test_invalid_declaration(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    definition = declaration()
    definition["version"] = ""
    path = write_definition(tmp_path, definition)

    assert main(["validate-definition", str(path)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "$.version:" in captured.err


def test_credential_url_is_redacted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    definition = declaration()
    url = "https://user:password@example.org/file"
    definition["downloads"][0]["url"] = url
    path = write_definition(tmp_path, definition)

    assert main(["validate-definition", str(path)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "$.downloads[0].url:" in captured.err
    assert url not in captured.err
    assert "user" not in captured.err
    assert "password" not in captured.err


def test_legacy_definition_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_definition(
        tmp_path,
        {
            "schema_version": 1,
            "kind": "source",
            "name": "example",
            "release": "1",
            "files": [],
            "outputs": {},
        },
    )

    assert main(["validate-definition", str(path)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "$." in captured.err
