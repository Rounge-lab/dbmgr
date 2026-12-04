import hashlib
import json
import multiprocessing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

import dbmgr.publication as publication
from dbmgr import __version__
from dbmgr.cli import main
from dbmgr.identity import artifact_id
from dbmgr.manifest import validate_manifest
from dbmgr.publication import PublicationConflictError, publish_stage
from dbmgr.storage import StorageValidationError, artifact_directory, create_stage
from dbmgr.verification import FileInventoryEntry, VerificationError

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


def make_index_stage(root: Path, source_lockfile: dict[str, object]) -> Path:
    artifacts = cast(dict[str, object], source_lockfile["artifacts"])
    source_id = next(iter(artifacts))
    specification: dict[str, object] = {
        "schema_version": 1,
        "kind": "index",
        "name": "index",
        "release": "1",
        "inputs": [{"name": "source", "artifact_id": source_id}],
        "builder": {"name": "builder", "version": "1", "parameters": {}},
        "outputs": {
            "tool_path": {"path": "data/index", "type": "prefix"},
            "required": [
                {"path": "data/index.lookup", "type": "file"},
                {"path": "data/index.data", "type": "file"},
            ],
        },
    }
    selected_id = artifact_id(specification)
    lockfile: dict[str, object] = {
        "schema_version": 1,
        "artifacts": {
            source_id: artifacts[source_id],
            selected_id: {"specification": specification},
        },
        "requirements": {"index": {"acceptable": [selected_id]}},
    }
    stage = create_stage(lockfile, selected_id, root).path
    (stage / "data").mkdir()
    (stage / "data/index.lookup").write_bytes(b"lookup")
    (stage / "data/index.data").write_bytes(b"index data")
    return stage


def _publication_worker(stage: str, start: Any, results: Any) -> None:
    results.put(("ready", stage))
    if not start.wait(10):
        results.put(("error", "timed out waiting for start"))
        return
    try:
        result = publish_stage(stage)
        results.put((result.status, str(result.path), result.content_digest))
    except Exception as error:
        results.put(("error", repr(error)))


def _join_process(process: Any) -> None:
    process.join(timeout=15)
    if process.is_alive():
        process.terminate()
        process.join(timeout=5)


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


def test_publish_index_with_absent_prefix(
    tmp_path: Path, source_lockfile: dict[str, object]
) -> None:
    root = tmp_path.resolve() / "root"
    stage = make_index_stage(root, source_lockfile)

    result = publish_stage(stage)

    assert result.status == "published"
    assert not stage.exists()
    assert not (result.path / "data/index").exists()
    assert (result.path / "data/index.lookup").read_bytes() == b"lookup"
    assert (result.path / "data/index.data").read_bytes() == b"index data"
    manifest = json.loads((result.path / "manifest.json").read_text(encoding="utf-8"))
    validate_manifest(manifest)
    assert manifest["artifact_id"] == result.artifact_id
    assert manifest["content_digest"] == result.content_digest
    assert manifest["tool_path"] == {"path": "data/index", "type": "prefix"}
    assert [entry["path"] for entry in manifest["inventory"]] == [
        "data/index.data",
        "data/index.lookup",
    ]


def test_concurrent_identical_publishers(
    tmp_path: Path, source_lockfile: dict[str, object]
) -> None:
    root = tmp_path.resolve() / "root"
    stages = [make_stage(root, source_lockfile) for _ in range(2)]
    context = multiprocessing.get_context("spawn")
    start = context.Event()
    results = context.Queue()
    processes = [
        context.Process(target=_publication_worker, args=(str(stage), start, results))
        for stage in stages
    ]

    try:
        for process in processes:
            process.start()
        ready = [results.get(timeout=10) for _ in processes]
        assert all(item[0] == "ready" for item in ready)
        start.set()
        outcomes = [results.get(timeout=15) for _ in processes]
    finally:
        start.set()
        for process in processes:
            if process.pid is not None:
                _join_process(process)
        results.close()
        results.join_thread()

    assert all(process.exitcode == 0 for process in processes)
    assert sorted(item[0] for item in outcomes) == ["already_published", "published"]
    assert outcomes[0][1:] == outcomes[1][1:]
    destination = Path(outcomes[0][1])
    assert (destination / "data/source.txt").read_bytes() == CONTENTS
    assert sum(stage.exists() for stage in stages) == 1


def test_identical_stage_is_retained(
    tmp_path: Path, source_lockfile: dict[str, object]
) -> None:
    root = tmp_path.resolve() / "root"
    first = make_stage(root, source_lockfile)
    second = make_stage(root, source_lockfile)
    before = {
        path.relative_to(second): path.read_bytes()
        for path in second.rglob("*")
        if path.is_file()
    }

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


def test_existing_manifest_is_fully_verified(
    tmp_path: Path,
    source_lockfile: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path.resolve() / "root"
    first = make_stage(root, source_lockfile)
    published = publish_stage(first)
    second = make_stage(root, source_lockfile)
    manifest = json.loads(
        (published.path / "manifest.json").read_text(encoding="utf-8")
    )
    calls: list[tuple[Path, dict[str, object]]] = []
    original = publication.verify_manifest_outputs

    def record_verification(
        path: Path, existing: dict[str, object]
    ) -> tuple[tuple[FileInventoryEntry, ...], str]:
        calls.append((path, existing))
        return original(path, existing)

    monkeypatch.setattr(publication, "verify_manifest_outputs", record_verification)

    result = publish_stage(second)

    assert calls == [(published.path, manifest)]
    assert result.status == "already_published"
    assert second.is_dir()


def test_existing_verification_precedes_manifest_comparison(
    tmp_path: Path,
    source_lockfile: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path.resolve() / "root"
    first = make_stage(root, source_lockfile)
    published = publish_stage(first)
    second = make_stage(root, source_lockfile)
    (second / "data/extra").write_bytes(b"extra")
    manifest = json.loads(
        (published.path / "manifest.json").read_text(encoding="utf-8")
    )
    calls: list[tuple[Path, dict[str, object]]] = []

    def fail_verification(path: Path, existing: dict[str, object]) -> None:
        calls.append((path, existing))
        raise VerificationError("existing verification reached")

    monkeypatch.setattr(publication, "verify_manifest_outputs", fail_verification)

    with pytest.raises(PublicationConflictError, match="existing verification reached"):
        publish_stage(second)

    assert calls == [(published.path, manifest)]
    assert second.is_dir()
    assert not (published.path / "data/extra").exists()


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


def test_different_index_bytes_conflict(
    tmp_path: Path, source_lockfile: dict[str, object]
) -> None:
    root = tmp_path.resolve() / "root"
    first = make_index_stage(root, source_lockfile)
    second = make_index_stage(root, source_lockfile)
    published = publish_stage(first)
    (second / "data/index.data").write_bytes(b"different build")

    with pytest.raises(PublicationConflictError, match="retained stage"):
        publish_stage(second)

    assert (second / "data/index.data").read_bytes() == b"different build"
    assert (published.path / "data/index.data").read_bytes() == b"index data"


@pytest.mark.parametrize("failure", ["changed", "missing", "extra"])
def test_corrupt_existing_artifact_conflicts(
    tmp_path: Path, source_lockfile: dict[str, object], failure: str
) -> None:
    root = tmp_path.resolve() / "root"
    first = make_stage(root, source_lockfile)
    second = make_stage(root, source_lockfile)
    published = publish_stage(first)
    output = published.path / "data/source.txt"
    if failure == "changed":
        output.write_bytes(b"corrupt")
    elif failure == "missing":
        output.unlink()
    else:
        (published.path / "data/extra").write_bytes(b"extra")

    with pytest.raises(PublicationConflictError, match="retained stage"):
        publish_stage(second)

    assert (second / "data/source.txt").read_bytes() == CONTENTS
    assert not (second / "manifest.json").exists()


@pytest.mark.parametrize("failure", ["missing", "invalid_json", "invalid_schema"])
def test_invalid_existing_manifest_conflicts(
    tmp_path: Path, source_lockfile: dict[str, object], failure: str
) -> None:
    root = tmp_path.resolve() / "root"
    first = make_stage(root, source_lockfile)
    second = make_stage(root, source_lockfile)
    published = publish_stage(first)
    manifest = published.path / "manifest.json"
    if failure == "missing":
        manifest.unlink()
    elif failure == "invalid_json":
        manifest.write_text("{", encoding="utf-8")
    else:
        manifest.write_text('{"schema_version": 1}', encoding="utf-8")

    with pytest.raises(PublicationConflictError, match="retained stage"):
        publish_stage(second)

    assert (second / "data/source.txt").read_bytes() == CONTENTS
    assert (published.path / "data/source.txt").read_bytes() == CONTENTS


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


@pytest.mark.parametrize("failed_name", ["manifest.json", "receipt.json"])
def test_metadata_write_failure_rolls_back(
    tmp_path: Path,
    source_lockfile: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
    failed_name: str,
) -> None:
    from dbmgr.publication import _write_metadata

    stage = make_stage(tmp_path.resolve() / "root", source_lockfile)

    def fail_after_write(
        path: Path, payload: dict[str, object], created: list[Path]
    ) -> None:
        _write_metadata(path, payload, created)
        if path.name == failed_name:
            raise OSError("simulated metadata failure")

    with monkeypatch.context() as patch:
        patch.setattr("dbmgr.publication._write_metadata", fail_after_write)
        with pytest.raises(OSError, match="simulated metadata failure"):
            publish_stage(stage)

    assert (stage / "data/source.txt").read_bytes() == CONTENTS
    assert (stage / "stage.json").is_file()
    assert not (stage / "manifest.json").exists()
    assert not (stage / "receipt.json").exists()
    assert publish_stage(stage).status == "published"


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


def test_rollback_failure_is_reported_and_stage_retained(
    tmp_path: Path,
    source_lockfile: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stage = make_stage(tmp_path.resolve() / "root", source_lockfile)
    original_unlink = Path.unlink

    def fail_rename(*args: object, **kwargs: object) -> None:
        raise OSError("simulated rename failure")

    def fail_receipt_unlink(path: Path, *args: Any, **kwargs: Any) -> None:
        if path == stage / "receipt.json":
            raise OSError("simulated rollback failure")
        original_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr("dbmgr.publication.os.rename", fail_rename)
        patch.setattr(Path, "unlink", fail_receipt_unlink)
        with pytest.raises(OSError, match="simulated rollback failure") as error:
            publish_stage(stage)

    assert isinstance(error.value.__cause__, OSError)
    assert "simulated rename failure" in str(error.value.__cause__)
    assert (stage / "data/source.txt").read_bytes() == CONTENTS
    assert (stage / "stage.json").is_file()
    assert not (stage / "manifest.json").exists()
    assert (stage / "receipt.json").is_file()
    (stage / "receipt.json").unlink()
    assert publish_stage(stage).status == "published"


def test_cross_filesystem_publication_is_rejected(
    tmp_path: Path,
    source_lockfile: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path.resolve() / "root"
    stage = make_stage(root, source_lockfile)
    artifacts = cast(dict[str, object], source_lockfile["artifacts"])
    destination = artifact_directory(root, next(iter(artifacts)))
    original_lstat = Path.lstat

    def simulated_lstat(path: Path, *args: Any, **kwargs: Any) -> Any:
        result = original_lstat(path, *args, **kwargs)
        if path == destination.parent:
            values = list(result)
            values[2] = result.st_dev + 1
            return type(result)(values)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(Path, "lstat", simulated_lstat)
        with pytest.raises(OSError, match="must share a filesystem"):
            publish_stage(stage)

    assert stage.is_dir()
    assert not destination.exists()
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


def test_publish_cli_prints_only_path(
    tmp_path: Path,
    source_lockfile: dict[str, object],
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path.resolve() / "root"
    stage = make_stage(root, source_lockfile)
    artifacts = cast(dict[str, object], source_lockfile["artifacts"])
    destination = artifact_directory(root, next(iter(artifacts)))

    status = main(["publish", "--stage", str(stage)])

    captured = capsys.readouterr()
    assert status == 0
    assert captured.out == f"{destination}\n"
    assert captured.err == ""
    assert destination.is_dir()


def test_publish_cli_json_and_already_published(
    tmp_path: Path,
    source_lockfile: dict[str, object],
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path.resolve() / "root"
    first = make_stage(root, source_lockfile)
    second = make_stage(root, source_lockfile)

    assert main(["publish", "--stage", str(first), "--json"]) == 0
    first_output = capsys.readouterr()
    first_payload = json.loads(first_output.out)
    assert set(first_payload) == {"artifact_id", "path", "content_digest", "status"}
    assert first_payload["status"] == "published"
    assert first_output.out == (
        json.dumps(first_payload, sort_keys=True, separators=(",", ":")) + "\n"
    )
    assert first_output.err == ""

    assert main(["publish", "--stage", str(second), "--json"]) == 0
    second_output = capsys.readouterr()
    second_payload = json.loads(second_output.out)
    assert second_payload == {**first_payload, "status": "already_published"}
    assert second_output.out == (
        json.dumps(second_payload, sort_keys=True, separators=(",", ":")) + "\n"
    )
    assert second_output.err == ""
    assert second.is_dir()


@pytest.mark.parametrize(
    ("failure", "expected_status"),
    [
        ("metadata", 2),
        ("missing", 3),
        ("verification", 4),
        ("conflict", 5),
        ("io", 6),
    ],
)
def test_publish_cli_failures(
    tmp_path: Path,
    source_lockfile: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
    expected_status: int,
) -> None:
    root = tmp_path.resolve() / "root"
    stage = make_stage(root, source_lockfile)
    if failure == "metadata":
        (stage / "stage.json").write_text("{", encoding="utf-8")
    elif failure == "missing":
        stage = stage.parent / "missing"
    elif failure == "verification":
        (stage / "data/source.txt").write_bytes(b"incorrect")
    elif failure == "conflict":
        publish_stage(make_stage(root, source_lockfile))
        (stage / "data/extra").write_bytes(b"extra")
    else:

        def fail_publish(*args: object, **kwargs: object) -> None:
            raise OSError("simulated filesystem failure")

        monkeypatch.setattr("dbmgr.cli.publish_stage", fail_publish)

    status = main(["publish", "--stage", str(stage)])

    captured = capsys.readouterr()
    assert status == expected_status
    assert captured.out == ""
    assert captured.err.startswith("dbmgr: ")
    if failure != "missing":
        assert stage.is_dir()


def test_publish_cli_requires_stage(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as error:
        main(["publish"])

    captured = capsys.readouterr()
    assert error.value.code == 2
    assert captured.out == ""
    assert "required" in captured.err
