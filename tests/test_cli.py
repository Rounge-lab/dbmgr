import hashlib
import json
from pathlib import Path

import pytest

from dbmgr.cli import main
from dbmgr.identity import artifact_id
from dbmgr.storage import create_stage


@pytest.fixture
def locked_source(tmp_path: Path) -> tuple[Path, str]:
    specification: dict[str, object] = {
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
            "required": [{"path": "data/sequences.fasta.gz", "type": "file"}],
        },
    }
    source_id = artifact_id(specification)
    lockfile = {
        "schema_version": 1,
        "artifacts": {source_id: {"specification": specification}},
        "requirements": {"source": {"acceptable": [source_id]}},
    }
    path = tmp_path / "lock.json"
    path.write_text(json.dumps(lockfile), encoding="utf-8")
    return path, source_id


def test_stage_prints_only_path(
    tmp_path: Path,
    locked_source: tuple[Path, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    lock, source_id = locked_source
    root = tmp_path / "root"

    status = main(
        ["stage", "--lock", str(lock), "--artifact", source_id, "--root", str(root)]
    )

    captured = capsys.readouterr()
    assert status == 0
    path = Path(captured.out.removesuffix("\n"))
    assert captured.out == f"{path}\n"
    assert path.is_dir()
    assert path.parent == root / ".staging"
    assert captured.err == ""


def test_stage_json(
    tmp_path: Path,
    locked_source: tuple[Path, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    lock, source_id = locked_source
    root = tmp_path / "root"

    status = main(
        [
            "stage",
            "--lock",
            str(lock),
            "--artifact",
            source_id,
            "--root",
            str(root),
            "--json",
        ]
    )

    captured = capsys.readouterr()
    assert status == 0
    payload = json.loads(captured.out)
    assert set(payload) == {"artifact_id", "path"}
    assert payload["artifact_id"] == source_id
    assert Path(payload["path"]).is_dir()
    assert Path(payload["path"]).parent == root / ".staging"
    assert (
        captured.out
        == json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
    )
    assert captured.err == ""


def test_stage_absent_artifact_is_invalid_input(
    tmp_path: Path,
    locked_source: tuple[Path, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    lock, source_id = locked_source
    missing_id = "sha256:" + "0" * 64
    assert missing_id != source_id

    status = main(
        [
            "stage",
            "--lock",
            str(lock),
            "--artifact",
            missing_id,
            "--root",
            str(tmp_path / "root"),
        ]
    )

    captured = capsys.readouterr()
    assert status == 2
    assert captured.out == ""
    assert "missing from the lockfile" in captured.err


def test_stage_missing_lockfile(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    status = main(
        [
            "stage",
            "--lock",
            str(tmp_path / "missing.json"),
            "--artifact",
            "sha256:" + "a" * 64,
            "--root",
            str(tmp_path / "root"),
        ]
    )

    captured = capsys.readouterr()
    assert status == 3
    assert captured.out == ""
    assert captured.err


def test_stage_filesystem_error(
    tmp_path: Path,
    locked_source: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    lock, source_id = locked_source

    def fail_mkdtemp(*args: object, **kwargs: object) -> str:
        raise OSError("simulated filesystem failure")

    monkeypatch.setattr("dbmgr.storage.tempfile.mkdtemp", fail_mkdtemp)
    status = main(
        [
            "stage",
            "--lock",
            str(lock),
            "--artifact",
            source_id,
            "--root",
            str(tmp_path / "root"),
        ]
    )

    captured = capsys.readouterr()
    assert status == 6
    assert captured.out == ""
    assert "simulated filesystem failure" in captured.err


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["--artifact", "sha256:" + "a" * 64, "--root", "root"],
        ["--lock", "lock.json", "--root", "root"],
        ["--lock", "lock.json", "--artifact", "sha256:" + "a" * 64],
    ],
)
def test_stage_requires_options(
    arguments: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as error:
        main(["stage", *arguments])

    captured = capsys.readouterr()
    assert error.value.code == 2
    assert captured.out == ""
    assert "required" in captured.err


@pytest.fixture
def source_stage(tmp_path: Path) -> tuple[Path, str]:
    contents = b"source fixture\n"
    specification: dict[str, object] = {
        "schema_version": 1,
        "kind": "source",
        "name": "source",
        "release": "1",
        "files": [
            {
                "path": "data/source.txt",
                "sha256": hashlib.sha256(contents).hexdigest(),
                "checksum_origin": "upstream",
            }
        ],
        "outputs": {
            "tool_path": {"path": "data", "type": "directory"},
            "required": [{"path": "data/source.txt", "type": "file"}],
        },
    }
    source_id = artifact_id(specification)
    lockfile: dict[str, object] = {
        "schema_version": 1,
        "artifacts": {source_id: {"specification": specification}},
        "requirements": {"source": {"acceptable": [source_id]}},
    }
    stage = create_stage(lockfile, source_id, tmp_path.resolve() / "root").path
    (stage / "data").mkdir()
    (stage / "data/source.txt").write_bytes(contents)
    return stage, source_id


def test_verify_stage_output(
    source_stage: tuple[Path, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    stage, _ = source_stage

    status = main(["verify-stage", "--stage", str(stage)])

    captured = capsys.readouterr()
    assert status == 0
    assert stage.is_absolute()
    assert captured.out == f"Verified stage: {stage}\n"
    assert captured.err == ""


def test_verify_stage_json(
    source_stage: tuple[Path, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    stage, source_id = source_stage

    status = main(["verify-stage", "--stage", str(stage), "--json"])

    captured = capsys.readouterr()
    assert status == 0
    payload = json.loads(captured.out)
    assert set(payload) == {
        "artifact_id",
        "path",
        "content_digest",
        "inventory",
        "verification_level",
    }
    assert payload["artifact_id"] == source_id
    assert payload["path"] == str(stage)
    assert payload["verification_level"] == "full"
    assert len(payload["inventory"]) == 1
    for entry in payload["inventory"]:
        assert set(entry) == {"path", "size", "sha256"}
    assert (
        captured.out
        == json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
    )
    assert captured.err == ""


@pytest.mark.parametrize("failure", ["missing", "checksum"])
def test_verify_stage_output_failure(
    source_stage: tuple[Path, str],
    failure: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stage, _ = source_stage
    output = stage / "data/source.txt"
    if failure == "missing":
        output.unlink()
    else:
        output.write_bytes(b"incorrect")

    status = main(["verify-stage", "--stage", str(stage)])

    captured = capsys.readouterr()
    assert status == 4
    assert captured.out == ""
    assert captured.err


def test_verify_stage_malformed_metadata(
    source_stage: tuple[Path, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    stage, _ = source_stage
    (stage / "stage.json").write_text("{", encoding="utf-8")

    status = main(["verify-stage", "--stage", str(stage)])

    captured = capsys.readouterr()
    assert status == 2
    assert captured.out == ""
    assert captured.err


@pytest.mark.parametrize("missing", ["stage", "metadata"])
def test_verify_stage_not_found(
    source_stage: tuple[Path, str],
    missing: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stage, _ = source_stage
    if missing == "stage":
        stage = stage.parent / "missing"
    else:
        (stage / "stage.json").unlink()

    status = main(["verify-stage", "--stage", str(stage)])

    captured = capsys.readouterr()
    assert status == 3
    assert captured.out == ""
    assert captured.err


def test_verify_stage_filesystem_error(
    source_stage: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stage, _ = source_stage

    def fail_verification(*args: object, **kwargs: object) -> None:
        raise OSError("simulated filesystem failure")

    monkeypatch.setattr("dbmgr.cli.verify_stage", fail_verification)

    status = main(["verify-stage", "--stage", str(stage)])

    captured = capsys.readouterr()
    assert status == 6
    assert captured.out == ""
    assert "simulated filesystem failure" in captured.err


def test_verify_stage_requires_stage(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as error:
        main(["verify-stage"])

    captured = capsys.readouterr()
    assert error.value.code == 2
    assert captured.out == ""
    assert "required" in captured.err
