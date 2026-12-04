import hashlib
import json
import shutil
from pathlib import Path

import pytest

from dbmgr.cli import main
from dbmgr.identity import artifact_id
from dbmgr.managed_verification import verify_managed_artifact
from dbmgr.publication import publish_stage
from dbmgr.storage import StorageValidationError, artifact_directory, create_stage
from dbmgr.verification import VerificationError

CONTENTS = b"source fixture\n"


@pytest.fixture
def published_source(tmp_path: Path) -> tuple[Path, str, Path]:
    root = tmp_path.resolve() / "root"
    specification: dict[str, object] = {
        "schema_version": 1,
        "kind": "source",
        "name": "source",
        "release": "1",
        "files": [
            {
                "path": "data/source.txt",
                "sha256": hashlib.sha256(CONTENTS).hexdigest(),
                "checksum_origin": "upstream",
            }
        ],
        "outputs": {
            "tool_path": {"path": "data", "type": "directory"},
            "required": [{"path": "data/source.txt", "type": "file"}],
        },
    }
    selected_id = artifact_id(specification)
    lockfile: dict[str, object] = {
        "schema_version": 1,
        "artifacts": {selected_id: {"specification": specification}},
        "requirements": {"source": {"acceptable": [selected_id]}},
    }
    stage = create_stage(lockfile, selected_id, root).path
    (stage / "data").mkdir()
    (stage / "data/source.txt").write_bytes(CONTENTS)
    (stage / "data/manifest.json").write_bytes(b"nested metadata name")
    result = publish_stage(stage)
    return root, selected_id, result.path


def test_verify_published_source(published_source: tuple[Path, str, Path]) -> None:
    root, selected_id, path = published_source

    result = verify_managed_artifact(root, selected_id)

    assert result.artifact_id == selected_id
    assert result.path == path
    assert result.path.is_absolute()
    assert result.verification_level == "full"
    assert [entry.path for entry in result.inventory] == [
        "data/manifest.json",
        "data/source.txt",
    ]
    manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
    assert result.content_digest == manifest["content_digest"]


def test_optional_metadata_is_not_authoritative(
    published_source: tuple[Path, str, Path],
) -> None:
    root, selected_id, path = published_source
    (path / "stage.json").write_text("{", encoding="utf-8")
    (path / "receipt.json").unlink()
    assert verify_managed_artifact(root, selected_id).path == path


def test_relocated_artifact_is_read_only_and_offline(
    tmp_path: Path,
    published_source: tuple[Path, str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, selected_id, original = published_source
    root = tmp_path.resolve() / "relocated"
    destination = artifact_directory(root, selected_id)
    destination.parent.mkdir(parents=True)
    shutil.copytree(original, destination)

    def fail_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("verification must not use the network")

    monkeypatch.setattr("socket.create_connection", fail_network)
    monkeypatch.setattr("urllib.request.urlopen", fail_network)
    before = {
        path.relative_to(root): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }

    result = verify_managed_artifact(root, selected_id)

    after = {
        path.relative_to(root): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }
    assert result.path == destination
    assert before == after
    assert not (root / ".locks").exists()
    assert not (root / ".staging").exists()


def test_invalid_location(
    tmp_path: Path, published_source: tuple[Path, str, Path]
) -> None:
    root, selected_id, _ = published_source
    with pytest.raises(StorageValidationError):
        verify_managed_artifact(root, "invalid")
    with pytest.raises(StorageValidationError):
        verify_managed_artifact(root / ".." / "root", selected_id)
    with pytest.raises(FileNotFoundError):
        verify_managed_artifact(tmp_path / "missing", selected_id)


@pytest.mark.parametrize("failure", ["missing", "malformed", "digest"])
def test_invalid_manifest(
    published_source: tuple[Path, str, Path], failure: str
) -> None:
    root, selected_id, path = published_source
    manifest_path = path / "manifest.json"
    if failure == "missing":
        manifest_path.unlink()
    elif failure == "malformed":
        manifest_path.write_text("{", encoding="utf-8")
    else:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["content_digest"] = "sha256:" + "0" * 64
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(VerificationError):
        verify_managed_artifact(root, selected_id)


@pytest.mark.parametrize("failure", ["changed", "missing", "extra"])
def test_invalid_output(published_source: tuple[Path, str, Path], failure: str) -> None:
    root, selected_id, path = published_source
    output = path / "data/source.txt"
    if failure == "changed":
        output.write_bytes(b"incorrect")
    elif failure == "missing":
        output.unlink()
    else:
        (path / "data/extra").write_bytes(b"extra")

    with pytest.raises(VerificationError):
        verify_managed_artifact(root, selected_id)


def test_same_size_corruption_is_detected(
    published_source: tuple[Path, str, Path],
) -> None:
    root, selected_id, path = published_source
    output = path / "data/source.txt"
    output.write_bytes(b"x" * len(CONTENTS))

    assert output.stat().st_size == len(CONTENTS)
    with pytest.raises(VerificationError):
        verify_managed_artifact(root, selected_id)


def test_verify_cli(
    published_source: tuple[Path, str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, selected_id, path = published_source
    assert (
        main(["verify", "--root", str(root), "--artifact", selected_id, "--full"]) == 0
    )
    captured = capsys.readouterr()
    assert captured.out == f"Verified artifact: {path}\n"
    assert captured.err == ""

    assert (
        main(
            [
                "verify",
                "--root",
                str(root),
                "--artifact",
                selected_id,
                "--full",
                "--json",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert set(payload) == {
        "artifact_id",
        "path",
        "content_digest",
        "inventory",
        "verification_level",
    }
    assert payload["artifact_id"] == selected_id
    assert payload["path"] == str(path)
    assert payload["verification_level"] == "full"
    assert all(
        set(entry) == {"path", "size", "sha256"} for entry in payload["inventory"]
    )
    assert (
        captured.out
        == json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
    )
    assert captured.err == ""
