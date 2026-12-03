import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from dbmgr import __version__
from dbmgr.identity import artifact_id
from dbmgr.manifest import validate_manifest
from dbmgr.publication import PublicationConflictError, publish_stage
from dbmgr.storage import StorageValidationError, artifact_directory, create_stage
from dbmgr.verification import VerificationError

CONTENTS = b"source fixture\n"


@pytest.fixture
def source_lockfile() -> dict[str, object]:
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
    return {
        "schema_version": 1,
        "artifacts": {selected_id: {"specification": specification}},
        "requirements": {"source": {"acceptable": [selected_id]}},
    }


def make_stage(root: Path, lockfile: dict[str, object]) -> Path:
    artifacts = lockfile["artifacts"]
    assert isinstance(artifacts, dict)
    selected_id = next(iter(artifacts))
    stage = create_stage(lockfile, selected_id, root).path
    (stage / "data").mkdir()
    (stage / "data/source.txt").write_bytes(CONTENTS)
    return stage


def test_publish_source(tmp_path: Path, source_lockfile: dict[str, object]) -> None:
    root = tmp_path.resolve() / "root"
    stage = make_stage(root, source_lockfile)
    (stage / "data/manifest.json").write_bytes(b"nested")
    original_metadata = (stage / "stage.json").read_bytes()

    result = publish_stage(stage)

    assert result.status == "published"
    assert result.path == artifact_directory(root, result.artifact_id)
    assert not stage.exists()
    assert (result.path / "data/source.txt").read_bytes() == CONTENTS
    assert (result.path / "stage.json").read_bytes() == original_metadata
    manifest = json.loads((result.path / "manifest.json").read_text(encoding="utf-8"))
    validate_manifest(manifest)
    assert manifest["content_digest"] == result.content_digest
    assert [entry["path"] for entry in manifest["inventory"]] == [
        "data/manifest.json",
        "data/source.txt",
    ]
    receipt = json.loads((result.path / "receipt.json").read_text(encoding="utf-8"))
    assert set(receipt) == {
        "schema_version",
        "operation",
        "timestamp",
        "package_version",
        "verification",
    }
    assert receipt["schema_version"] == 1
    assert receipt["operation"] == "published"
    assert receipt["package_version"] == __version__
    assert datetime.fromisoformat(receipt["timestamp"]).utcoffset() == timedelta(0)
    assert receipt["verification"] == {
        "level": "full",
        "content_digest": result.content_digest,
    }


def test_identical_stage_is_retained(
    tmp_path: Path, source_lockfile: dict[str, object]
) -> None:
    root = tmp_path.resolve() / "root"
    first = make_stage(root, source_lockfile)
    second = make_stage(root, source_lockfile)
    before = {path.relative_to(second): path.read_bytes() for path in second.rglob("*") if path.is_file()}

    published = publish_stage(first)
    repeated = publish_stage(second)

    assert repeated.status == "already_published"
    assert repeated.path == published.path
    assert repeated.content_digest == published.content_digest
    assert {
        path.relative_to(second): path.read_bytes()
        for path in second.rglob("*")
        if path.is_file()
    } == before


def test_extra_file_conflicts(
    tmp_path: Path, source_lockfile: dict[str, object]
) -> None:
    root = tmp_path.resolve() / "root"
    first = make_stage(root, source_lockfile)
    second = make_stage(root, source_lockfile)
    result = publish_stage(first)
    (second / "data/extra").write_bytes(b"extra")

    with pytest.raises(PublicationConflictError, match="retained stage"):
        publish_stage(second)

    assert second.is_dir()
    assert (result.path / "data/source.txt").read_bytes() == CONTENTS
    assert not (result.path / "data/extra").exists()


@pytest.mark.parametrize("failure", ["missing", "checksum"])
def test_invalid_outputs_are_not_published(
    tmp_path: Path, source_lockfile: dict[str, object], failure: str
) -> None:
    stage = make_stage(tmp_path.resolve() / "root", source_lockfile)
    output = stage / "data/source.txt"
    if failure == "missing":
        output.unlink()
    else:
        output.write_bytes(b"incorrect")

    with pytest.raises(VerificationError):
        publish_stage(stage)

    assert stage.is_dir()
    assert not (stage / "manifest.json").exists()


def test_rename_failure_rolls_back_metadata(
    tmp_path: Path,
    source_lockfile: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stage = make_stage(tmp_path.resolve() / "root", source_lockfile)

    def fail_rename(*args: object, **kwargs: object) -> None:
        raise OSError("simulated rename failure")

    with monkeypatch.context() as patch:
        patch.setattr("dbmgr.publication.os.rename", fail_rename)
        with pytest.raises(OSError, match="simulated rename failure"):
            publish_stage(stage)

    assert (stage / "data/source.txt").read_bytes() == CONTENTS
    assert (stage / "stage.json").is_file()
    assert not (stage / "manifest.json").exists()
    assert not (stage / "receipt.json").exists()
    assert publish_stage(stage).status == "published"


def test_explicit_traversal_rejected(
    tmp_path: Path, source_lockfile: dict[str, object]
) -> None:
    stage = make_stage(tmp_path.resolve() / "root", source_lockfile)
    argument = str(stage.parent / "unused") + "/../" + stage.name

    with pytest.raises(StorageValidationError, match="traversal"):
        publish_stage(argument)


def test_publication_is_offline(
    tmp_path: Path,
    source_lockfile: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stage = make_stage(tmp_path.resolve() / "root", source_lockfile)

    def fail_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("publication must not access the network")

    monkeypatch.setattr("socket.create_connection", fail_network)
    monkeypatch.setattr("urllib.request.urlopen", fail_network)
    assert publish_stage(stage).status == "published"
