import hashlib
import importlib
import json
import socket
from pathlib import Path
from typing import NoReturn, cast

import pytest

import dbmgr.fetching as fetching
from dbmgr.cli import main
from dbmgr.fetching import FetchError
from dbmgr.publication import publish_stage
from dbmgr.storage import StorageValidationError

# Reuse the loopback server and stage helpers from the acquisition tests.
_fetch_tests = importlib.import_module("test_fetching")
http_server = _fetch_tests.http_server


def _forbid_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("network access or opener construction is forbidden")

    monkeypatch.setattr(fetching, "build_opener", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


@pytest.fixture
def source_stage(tmp_path: Path) -> tuple[Path, str]:
    stage = cast(
        Path,
        _fetch_tests._create_source_stage(
            tmp_path.resolve() / "root", {"data/source.txt": b"source fixture\n"}
        ),
    )
    (stage / "data").mkdir()
    (stage / "data/source.txt").write_bytes(b"source fixture\n")
    metadata = json.loads((stage / "stage.json").read_text(encoding="utf-8"))
    return stage, cast(str, metadata["artifact_id"])


def _assert_stage_metadata_unchanged(stage: Path, original: bytes) -> None:
    assert (stage / "stage.json").read_bytes() == original
    assert not (stage / "manifest.json").exists()
    assert not (stage / "receipt.json").exists()


def _expected_record(
    stage: Path, source_id: str, contents: bytes, status: str
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "artifact_id": source_id,
        "path": str(stage),
        "files": [
            {
                "path": "data/source.txt",
                "size": len(contents),
                "sha256": hashlib.sha256(contents).hexdigest(),
                "status": status,
            }
        ],
    }


def test_fetch_default_output(
    source_stage: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stage, _ = source_stage
    metadata = (stage / "stage.json").read_bytes()
    _forbid_network(monkeypatch)

    assert main(["fetch", "--stage", str(stage)]) == 0

    captured = capsys.readouterr()
    assert captured.out == f"{stage}\n"
    assert captured.err == ""
    _assert_stage_metadata_unchanged(stage, metadata)


@pytest.mark.parametrize("offline", [False, True])
def test_fetch_json_output(
    source_stage: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    offline: bool,
) -> None:
    stage, source_id = source_stage
    metadata = (stage / "stage.json").read_bytes()
    _forbid_network(monkeypatch)
    arguments = ["fetch", "--stage", str(stage), "--json"]
    if offline:
        arguments.append("--offline")

    assert main(arguments) == 0

    captured = capsys.readouterr()
    expected = _expected_record(stage, source_id, b"source fixture\n", "existing")
    assert json.loads(captured.out) == expected
    assert (
        captured.out
        == json.dumps(expected, sort_keys=True, separators=(",", ":")) + "\n"
    )
    assert captured.err == ""
    _assert_stage_metadata_unchanged(stage, metadata)


def test_fetch_offline_missing(
    source_stage: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stage, _ = source_stage
    source = stage / "data/source.txt"
    source.unlink()
    _forbid_network(monkeypatch)

    assert main(["fetch", "--stage", str(stage), "--offline"]) == 3

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "data/source.txt" in captured.err
    assert "offline" in captured.err
    assert not source.exists()


def test_fetch_existing_mismatch(
    source_stage: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stage, _ = source_stage
    source = stage / "data/source.txt"
    source.write_bytes(b"wrong")
    _forbid_network(monkeypatch)

    assert main(["fetch", "--stage", str(stage)]) == 4

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "checksum mismatch" in captured.err
    assert source.read_bytes() == b"wrong"


def test_fetch_missing_acquisition(
    source_stage: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stage, _ = source_stage
    (stage / "data/source.txt").unlink()
    _forbid_network(monkeypatch)

    assert main(["fetch", "--stage", str(stage)]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "acquisition" in captured.err


def test_fetch_malformed_metadata(
    source_stage: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stage, _ = source_stage
    (stage / "stage.json").write_text("{", encoding="utf-8")
    _forbid_network(monkeypatch)

    assert main(["fetch", "--stage", str(stage)]) == 2
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("missing", ["stage", "metadata"])
def test_fetch_missing_stage_or_metadata(
    source_stage: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    missing: str,
) -> None:
    stage, _ = source_stage
    if missing == "stage":
        stage = stage.parent / "missing"
    else:
        (stage / "stage.json").unlink()
    _forbid_network(monkeypatch)

    assert main(["fetch", "--stage", str(stage)]) == 3
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err


@pytest.mark.parametrize(
    "error",
    [
        FetchError("simulated transfer failure"),
        OSError("simulated filesystem failure"),
    ],
)
def test_fetch_io_exception_mapping(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: OSError,
) -> None:
    def fail(*args: object, **kwargs: object) -> NoReturn:
        raise error

    monkeypatch.setattr("dbmgr.cli.fetch_stage", fail)

    assert main(["fetch", "--stage", "stage", "--offline"]) == 6
    captured = capsys.readouterr()
    assert captured.out == ""
    assert str(error) in captured.err


@pytest.mark.parametrize("offline", [False, True])
def test_fetch_option_forwarding(
    source_stage: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    offline: bool,
) -> None:
    stage, _ = source_stage
    metadata = (stage / "stage.json").read_bytes()
    calls: list[tuple[str | Path, bool]] = []
    _forbid_network(monkeypatch)

    def wrapper(path: str | Path, *, offline: bool = False) -> fetching.FetchResult:
        calls.append((path, offline))
        return fetching.fetch_stage(path, offline=offline)

    monkeypatch.setattr("dbmgr.cli.fetch_stage", wrapper)
    arguments = ["fetch", "--stage", str(stage)]
    if offline:
        arguments.append("--offline")

    assert main(arguments) == 0
    assert calls == [(str(stage), offline)]
    captured = capsys.readouterr()
    assert captured.out == f"{stage}\n"
    assert captured.err == ""
    _assert_stage_metadata_unchanged(stage, metadata)


def test_fetch_requires_stage(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as error:
        main(["fetch"])

    captured = capsys.readouterr()
    assert error.value.code == 2
    assert captured.out == ""
    assert "required" in captured.err
    assert "--stage" in captured.err


def test_fetch_help(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as error:
        main(["fetch", "--help"])

    captured = capsys.readouterr()
    assert error.value.code == 0
    assert "--stage" in captured.out
    assert "--offline" in captured.out
    assert "--json" in captured.out
    assert captured.err == ""


@pytest.mark.parametrize("as_json", [False, True])
def test_fetch_cli_download(
    tmp_path: Path,
    http_server: object,
    capsys: pytest.CaptureFixture[str],
    as_json: bool,
) -> None:
    server = _fetch_tests.cast(_fetch_tests.ServerState, http_server)
    contents = b"downloaded source"
    server.responses["/source"] = _fetch_tests.Response(body=contents)
    stage = cast(
        Path,
        _fetch_tests._create_source_stage(
            tmp_path.resolve() / "root",
            {"data/source.txt": contents},
            {"data/source.txt": [server.url("/source")]},
        ),
    )
    metadata = (stage / "stage.json").read_bytes()
    source_id = cast(str, json.loads(metadata)["artifact_id"])
    arguments = ["fetch", "--stage", str(stage)]
    if as_json:
        arguments.append("--json")

    assert main(arguments) == 0

    captured = capsys.readouterr()
    assert captured.err == ""
    assert server.requests == ["/source"]
    assert (stage / "data/source.txt").read_bytes() == contents
    if as_json:
        expected = _expected_record(stage, source_id, contents, "downloaded")
        assert json.loads(captured.out) == expected
        assert (
            captured.out
            == json.dumps(expected, sort_keys=True, separators=(",", ":")) + "\n"
        )
    else:
        assert captured.out == f"{stage}\n"
    _assert_stage_metadata_unchanged(stage, metadata)
    assert list(stage.rglob(".dbmgr-fetch-*")) == []


@pytest.mark.parametrize(
    ("checksum_mismatch", "exit_code"),
    [(False, 6), (True, 4)],
)
def test_fetch_cli_exhausted_mirrors(
    tmp_path: Path,
    http_server: object,
    capsys: pytest.CaptureFixture[str],
    checksum_mismatch: bool,
    exit_code: int,
) -> None:
    server = _fetch_tests.cast(_fetch_tests.ServerState, http_server)
    paths = ["/first?token=SECRET", "/second?token=SECRET"]
    for path in paths:
        server.responses[path] = _fetch_tests.Response(
            status=200 if checksum_mismatch else 503,
            body=b"SECRET",
            reason="SECRET",
        )
    urls = [server.url(path) for path in paths]
    stage = cast(
        Path,
        _fetch_tests._create_source_stage(
            tmp_path.resolve() / "root",
            {"data/source.txt": b"expected"},
            {"data/source.txt": urls},
        ),
    )

    assert main(["fetch", "--stage", str(stage)]) == exit_code

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "SECRET" not in captured.err
    assert all(url not in captured.err for url in urls)
    assert "mirror 1" in captured.err
    assert "mirror 2" in captured.err
    assert server.requests == paths
    assert not (stage / "data/source.txt").exists()
    assert list(stage.rglob(".dbmgr-fetch-*")) == []


def test_fetch_cli_offline_with_urls(
    tmp_path: Path,
    http_server: object,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    server = _fetch_tests.cast(_fetch_tests.ServerState, http_server)
    stage = cast(
        Path,
        _fetch_tests._create_source_stage(
            tmp_path.resolve() / "root",
            {"data/source.txt": b"expected"},
            {"data/source.txt": [server.url("/source")]},
        ),
    )
    _forbid_network(monkeypatch)

    assert main(["fetch", "--stage", str(stage), "--offline"]) == 3

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "offline" in captured.err
    assert server.requests == []
    assert not (stage / "data").exists()


def test_fetch_rejects_published_artifact_without_changes(
    source_stage: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stage, _ = source_stage
    published = publish_stage(stage).path
    before = _fetch_tests._snapshot(published)
    _forbid_network(monkeypatch)

    with pytest.raises(StorageValidationError):
        fetching.fetch_stage(published)

    assert _fetch_tests._snapshot(published) == before
