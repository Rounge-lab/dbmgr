import hashlib
import json
from pathlib import Path
from typing import NoReturn

import pytest

import dbmgr.cli as cli
import dbmgr.fetching as fetching
from dbmgr.cli import main
from dbmgr.fetching import FetchError, FetchResult
from dbmgr.publication import publish_stage
from dbmgr.storage import create_stage
from dbmgr.verification import VerificationError


def declaration() -> dict[str, object]:
    return {
        "name": "source",
        "version": "1",
        "downloads": [
            {
                "path": "data/source.txt",
                "url": "https://example.org/source",
                "sha256": hashlib.sha256(b"source fixture\n").hexdigest(),
            }
        ],
    }


@pytest.fixture
def definition_file(tmp_path: Path) -> Path:
    path = tmp_path / "definition.json"
    path.write_text(json.dumps(declaration()), encoding="utf-8")
    return path


def _forbid_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("network acquisition is forbidden")

    monkeypatch.setattr(fetching, "build_opener", forbidden)


@pytest.mark.parametrize("as_json", [False, True])
def test_fetch_staged_output_and_forwarding(
    tmp_path: Path,
    definition_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    as_json: bool,
) -> None:
    root = tmp_path / "root"
    stage = create_stage(declaration(), root).path
    calls: list[tuple[object, str | Path]] = []
    _forbid_network(monkeypatch)

    def fake_fetch(definition: object, root: str | Path) -> FetchResult:
        calls.append((definition, root))
        return FetchResult(
            name="source",
            version="1",
            status="staged",
            stage=stage,
            location=None,
        )

    monkeypatch.setattr(cli, "fetch", fake_fetch)
    arguments = [
        "fetch",
        "--definition",
        str(definition_file),
        "--root",
        str(root),
    ]
    if as_json:
        arguments.append("--json")

    assert main(arguments) == 0
    captured = capsys.readouterr()
    assert calls == [(declaration(), str(root))]
    assert captured.err == ""

    if as_json:
        expected = {
            "schema_version": 1,
            "status": "staged",
            "name": "source",
            "version": "1",
            "stage": str(stage),
            "location": None,
        }
        assert json.loads(captured.out) == expected
        assert captured.out == (
            json.dumps(expected, sort_keys=True, separators=(",", ":")) + "\n"
        )
    else:
        assert captured.out == f"{stage}\n"


@pytest.mark.parametrize("as_json", [False, True])
def test_fetch_reuses_verified_installation(
    tmp_path: Path,
    definition_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    as_json: bool,
) -> None:
    root = tmp_path / "root"
    stage = create_stage(declaration(), root).path
    (stage / "outputs" / "database").mkdir()
    (stage / "outputs" / "database" / "data").write_bytes(b"published data")
    installed = publish_stage(stage, directories=["database"]).path
    before = {
        path.relative_to(installed).as_posix(): path.read_bytes()
        for path in installed.rglob("*")
        if path.is_file()
    }
    _forbid_network(monkeypatch)

    arguments = [
        "fetch",
        "--definition",
        str(definition_file),
        "--root",
        str(root),
    ]
    if as_json:
        arguments.append("--json")

    assert main(arguments) == 0
    captured = capsys.readouterr()

    if as_json:
        assert json.loads(captured.out) == {
            "schema_version": 1,
            "status": "already_exists",
            "name": "source",
            "version": "1",
            "stage": None,
            "location": str(installed),
        }
        assert captured.err == ""
    else:
        assert captured.out == ""
        assert captured.err == "already exists\n"

    assert {
        path.relative_to(installed).as_posix(): path.read_bytes()
        for path in installed.rglob("*")
        if path.is_file()
    } == before
    assert list((root / ".staging").iterdir()) == []


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("missing-definition", 6),
        ("invalid-definition", 2),
        ("external-definition", 2),
    ],
)
def test_definition_failures_do_not_acquire(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
    expected: int,
) -> None:
    definition = tmp_path / "definition.json"
    root = tmp_path / "root"

    if failure == "invalid-definition":
        definition.write_text("{}", encoding="utf-8")
    elif failure == "external-definition":
        definition.write_text(
            json.dumps(
                {
                    "name": "source",
                    "version": "1",
                    "acquisition": {"schema_version": 1, "mode": "external"},
                }
            ),
            encoding="utf-8",
        )

    _forbid_network(monkeypatch)

    assert (
        main(
            [
                "fetch",
                "--definition",
                str(definition),
                "--root",
                str(root),
            ]
        )
        == expected
    )

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err
    if failure == "external-definition":
        assert "use dbmgr prepare" in captured.err
    assert not root.exists()


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (FetchError("simulated transfer failure"), 6),
        (OSError("simulated filesystem failure"), 6),
        (FileNotFoundError("simulated acquisition disappearance"), 6),
        (VerificationError("simulated checksum mismatch"), 4),
    ],
)
def test_fetch_exception_mapping(
    tmp_path: Path,
    definition_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
    expected: int,
) -> None:
    def fail(*args: object, **kwargs: object) -> NoReturn:
        raise error

    monkeypatch.setattr(cli, "fetch", fail)

    assert (
        main(
            [
                "fetch",
                "--definition",
                str(definition_file),
                "--root",
                str(tmp_path / "root"),
            ]
        )
        == expected
    )

    captured = capsys.readouterr()
    assert captured.out == ""
    assert str(error) in captured.err


def test_fetch_record_matches_json(
    tmp_path: Path,
    definition_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "root"
    stage = create_stage(declaration(), root).path
    record = tmp_path / "record.json"

    def fake_fetch(definition: object, root: str | Path) -> FetchResult:
        return FetchResult("source", "1", "staged", stage, None)

    monkeypatch.setattr(cli, "fetch", fake_fetch)

    assert (
        main(
            [
                "fetch",
                "--definition",
                str(definition_file),
                "--root",
                str(root),
                "--record",
                str(record),
                "--json",
            ]
        )
        == 0
    )

    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(record.read_text(encoding="utf-8")) == json.loads(captured.out)


def test_fetch_record_failure_retains_stage(
    tmp_path: Path,
    definition_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "root"
    stage = create_stage(declaration(), root).path
    record = tmp_path / "record.json"
    record.write_bytes(b"existing record")

    def fake_fetch(definition: object, root: str | Path) -> FetchResult:
        return FetchResult("source", "1", "staged", stage, None)

    monkeypatch.setattr(cli, "fetch", fake_fetch)

    assert (
        main(
            [
                "fetch",
                "--definition",
                str(definition_file),
                "--root",
                str(root),
                "--record",
                str(record),
            ]
        )
        == 6
    )

    captured = capsys.readouterr()
    assert captured.out == ""
    assert f"retained stage: {stage}" in captured.err
    assert stage.is_dir()
    assert record.read_bytes() == b"existing record"


def test_fetch_requires_definition_and_root(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as error:
        main(["fetch"])

    captured = capsys.readouterr()
    assert error.value.code == 2
    assert captured.out == ""
    assert "--definition" in captured.err
    assert "--root" in captured.err


@pytest.mark.parametrize("legacy_option", ["--stage", "--offline"])
def test_fetch_rejects_legacy_options(
    capsys: pytest.CaptureFixture[str],
    legacy_option: str,
) -> None:
    arguments = [
        "fetch",
        "--definition",
        "definition.json",
        "--root",
        "root",
        legacy_option,
    ]
    if legacy_option == "--stage":
        arguments.append("stage")

    with pytest.raises(SystemExit) as error:
        main(arguments)

    captured = capsys.readouterr()
    assert error.value.code == 2
    assert captured.out == ""
    assert "unrecognized arguments" in captured.err
    assert legacy_option in captured.err


def test_fetch_help(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as error:
        main(["fetch", "--help"])

    captured = capsys.readouterr()
    assert error.value.code == 0
    assert "--definition" in captured.out
    assert "--root" in captured.out
    assert "--record" in captured.out
    assert "--json" in captured.out
    assert "--stage" not in captured.out
    assert "--offline" not in captured.out
    assert captured.err == ""
