import json
from pathlib import Path
from typing import Any

import pytest

from dbmgr.cli import main
from dbmgr.fetching import FetchResult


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


@pytest.fixture
def fetch_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[object, str | Path]]:
    calls: list[tuple[object, str | Path]] = []

    def fake_fetch(definition: object, root: str | Path) -> FetchResult:
        calls.append((definition, root))
        return FetchResult(
            name="example-source",
            version="1.8.0",
            status="staged",
            stage=tmp_path / "generated-stage",
            location=None,
        )

    monkeypatch.setattr("dbmgr.cli.fetch", fake_fetch)
    return calls


def test_valid_declaration_text(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fetch_calls: list[tuple[object, str | Path]],
) -> None:
    path = write_definition(tmp_path, declaration())

    assert (
        main(["fetch", "--definition", str(path), "--root", str(tmp_path / "root")])
        == 0
    )
    assert fetch_calls == [(declaration(), str(tmp_path / "root"))]
    captured = capsys.readouterr()
    assert captured.out == f"{tmp_path / 'generated-stage'}\n"
    assert captured.err == ""


def test_valid_declaration_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fetch_calls: list[tuple[object, str | Path]],
) -> None:
    path = write_definition(tmp_path, declaration())

    assert (
        main(
            [
                "fetch",
                "--definition",
                str(path),
                "--root",
                str(tmp_path / "root"),
                "--json",
            ]
        )
        == 0
    )
    assert fetch_calls == [(declaration(), str(tmp_path / "root"))]
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "schema_version": 1,
        "status": "staged",
        "name": "example-source",
        "version": "1.8.0",
        "stage": str(tmp_path / "generated-stage"),
        "location": None,
    }
    assert captured.err == ""


def test_invalid_declaration(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fetch_calls: list[tuple[object, str | Path]],
) -> None:
    definition = declaration()
    definition["version"] = ""
    path = write_definition(tmp_path, definition)

    assert (
        main(["fetch", "--definition", str(path), "--root", str(tmp_path / "root")])
        == 2
    )
    assert fetch_calls == []
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "$.version:" in captured.err


def test_credential_url_is_redacted(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fetch_calls: list[tuple[object, str | Path]],
) -> None:
    definition = declaration()
    url = "https://user:password@example.org/file"
    definition["downloads"][0]["url"] = url
    path = write_definition(tmp_path, definition)

    assert (
        main(["fetch", "--definition", str(path), "--root", str(tmp_path / "root")])
        == 2
    )
    assert fetch_calls == []
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "$.downloads[0].url:" in captured.err
    assert url not in captured.err
    assert "user" not in captured.err
    assert "password" not in captured.err


def test_legacy_definition_is_rejected(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fetch_calls: list[tuple[object, str | Path]],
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

    assert (
        main(["fetch", "--definition", str(path), "--root", str(tmp_path / "root")])
        == 2
    )
    assert fetch_calls == []
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "$." in captured.err


def test_validate_definition_command_is_removed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as error:
        main(["validate-definition", "definition.json"])

    assert error.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "invalid choice" in captured.err
