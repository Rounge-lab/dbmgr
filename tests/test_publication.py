import hashlib
import json
import multiprocessing
import os
from pathlib import Path
from typing import Any, cast

import pytest

import dbmgr.publication as publication
from dbmgr.cli import main
from dbmgr.manifest import validate_manifest
from dbmgr.publication import PublicationConflictError, publish_stage
from dbmgr.storage import StorageValidationError, artifact_directory, create_stage
from dbmgr.verification import VerificationError

CONTENTS = b"transformed fixture\n"
NAME = "source"
VERSION = "1"


def declaration() -> dict[str, object]:
    return {
        "name": NAME,
        "version": VERSION,
        "downloads": [
            {
                "path": "input.txt",
                "url": "https://example.org/input.txt",
                "sha256": hashlib.sha256(b"input fixture\n").hexdigest(),
            }
        ],
    }


def make_stage(
    root: Path,
    *,
    definition: dict[str, object] | None = None,
    contents: bytes = CONTENTS,
) -> Path:
    stage = create_stage(
        declaration() if definition is None else definition,
        root,
    ).path
    inputs = stage / "inputs"
    outputs = stage / "outputs"
    scratch = stage / "scratch"
    (inputs / "input.txt").write_bytes(b"input fixture\n")
    (outputs / "data" / "empty").mkdir(parents=True)
    (outputs / "data" / "result.txt").write_bytes(contents)
    (outputs / "data" / "manifest.json").write_bytes(b"nested manifest")
    (outputs / "standalone.txt").write_bytes(b"standalone")
    (outputs / "unselected.txt").write_bytes(b"unselected")
    (scratch / "temporary.txt").write_bytes(b"temporary")
    return stage


def publish_fixture(stage: Path) -> Any:
    return publish_stage(
        stage,
        files=("standalone.txt",),
        directories=("data",),
    )


def _publication_worker(stage: str, start: Any, results: Any) -> None:
    results.put(("ready", stage))
    if not start.wait(10):
        results.put(("error", "timed out waiting for start"))
        return
    try:
        result = publish_stage(
            stage,
            files=("standalone.txt",),
            directories=("data",),
        )
        results.put((result.status, str(result.path)))
    except Exception as error:
        results.put(
            (
                "error",
                type(error).__name__,
                str(error),
                tuple(getattr(error, "__notes__", ())),
            )
        )


def _join_process(process: Any) -> None:
    process.join(timeout=15)
    if process.is_alive():
        process.terminate()
        process.join(timeout=5)


def _run_publishers(stages: list[Path]) -> list[Any]:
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
    return outcomes


def _make_symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"symlink creation unavailable: {error}")


def test_publish_selected_outputs(tmp_path: Path) -> None:
    root = tmp_path / "root"
    stage = make_stage(root)

    result = publish_fixture(stage)

    assert result.status == "published"
    assert result.path == artifact_directory(root, NAME, VERSION)
    assert result.path.is_absolute()
    assert not stage.exists()
    assert (result.path / "data" / "result.txt").read_bytes() == CONTENTS
    assert (result.path / "data" / "manifest.json").read_bytes() == b"nested manifest"
    assert (result.path / "data" / "empty").is_dir()
    assert (result.path / "standalone.txt").read_bytes() == b"standalone"
    assert not (result.path / "unselected.txt").exists()
    assert not (result.path / "inputs").exists()
    assert not (result.path / "outputs").exists()
    assert not (result.path / "scratch").exists()
    assert not (result.path / "stage.json").exists()
    assert not (result.path / "receipt.json").exists()

    manifest = json.loads((result.path / "manifest.json").read_text(encoding="utf-8"))
    validate_manifest(manifest)
    assert manifest["schema_version"] == 2
    assert manifest["declaration"] == declaration()
    assert manifest["outputs"] == [
        {"path": "data", "type": "directory"},
        {"path": "standalone.txt", "type": "file"},
    ]
    assert manifest["directories"] == ["data", "data/empty"]
    assert manifest["inventory"] == [
        {
            "path": "data/manifest.json",
            "size": len(b"nested manifest"),
            "sha256": hashlib.sha256(b"nested manifest").hexdigest(),
        },
        {
            "path": "data/result.txt",
            "size": len(CONTENTS),
            "sha256": hashlib.sha256(CONTENTS).hexdigest(),
        },
        {
            "path": "standalone.txt",
            "size": len(b"standalone"),
            "sha256": hashlib.sha256(b"standalone").hexdigest(),
        },
    ]


def test_file_selector_preserves_ancestor_directories(tmp_path: Path) -> None:
    root = tmp_path / "root"
    stage = make_stage(root)

    result = publish_stage(stage, files=("data/result.txt",))

    assert (result.path / "data" / "result.txt").read_bytes() == CONTENTS
    assert not (result.path / "data" / "empty").exists()
    assert not (result.path / "data" / "manifest.json").exists()
    manifest = json.loads((result.path / "manifest.json").read_text(encoding="utf-8"))
    validate_manifest(manifest)
    assert manifest["outputs"] == [{"path": "data/result.txt", "type": "file"}]
    assert manifest["directories"] == ["data"]
    assert [entry["path"] for entry in manifest["inventory"]] == ["data/result.txt"]


def test_empty_directory_can_be_published(tmp_path: Path) -> None:
    root = tmp_path / "root"
    stage = make_stage(root)

    result = publish_stage(stage, directories=("data/empty",))

    assert (result.path / "data" / "empty").is_dir()
    manifest = json.loads((result.path / "manifest.json").read_text(encoding="utf-8"))
    validate_manifest(manifest)
    assert manifest["directories"] == ["data", "data/empty"]
    assert manifest["inventory"] == []


def test_identical_publication_reuses_installation_and_cleans_stage(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    first = make_stage(root)
    second = make_stage(root)

    published = publish_fixture(first)
    repeated = publish_fixture(second)

    assert published.status == "published"
    assert repeated.status == "already_exists"
    assert repeated.path == published.path
    assert not first.exists()
    assert not second.exists()
    assert (published.path / "data" / "result.txt").read_bytes() == CONTENTS


def test_unselected_changes_do_not_prevent_reuse(tmp_path: Path) -> None:
    root = tmp_path / "root"
    first = make_stage(root)
    second = make_stage(root)
    (second / "outputs" / "unselected.txt").write_bytes(b"different")
    (second / "scratch" / "temporary.txt").write_bytes(b"different scratch")

    published = publish_fixture(first)
    repeated = publish_fixture(second)

    assert repeated.status == "already_exists"
    assert repeated.path == published.path
    assert not second.exists()
    assert not (published.path / "unselected.txt").exists()


def test_concurrent_identical_publishers(tmp_path: Path) -> None:
    root = tmp_path / "root"
    stages = [make_stage(root) for _ in range(2)]

    outcomes = _run_publishers(stages)

    assert sorted(item[0] for item in outcomes) == [
        "already_exists",
        "published",
    ], repr(outcomes)
    assert outcomes[0][1] == outcomes[1][1]
    destination = Path(outcomes[0][1])
    assert destination == artifact_directory(root, NAME, VERSION)
    assert (destination / "data" / "result.txt").read_bytes() == CONTENTS
    assert all(not stage.exists() for stage in stages)


def test_concurrent_different_publishers_conflict(tmp_path: Path) -> None:
    root = tmp_path / "root"
    stages = [
        make_stage(root, contents=b"first output"),
        make_stage(root, contents=b"second output"),
    ]

    outcomes = _run_publishers(stages)

    assert sorted(item[0] for item in outcomes) == ["error", "published"]
    failure = next(item for item in outcomes if item[0] == "error")
    assert failure[1] == "PublicationConflictError"
    destination = artifact_directory(root, NAME, VERSION)
    assert (destination / "data" / "result.txt").read_bytes() in {
        b"first output",
        b"second output",
    }
    assert sum(stage.exists() for stage in stages) == 1

    assert sorted(item[0] for item in outcomes) == [
        "error",
        "published",
    ], repr(outcomes)
    failure = next(item for item in outcomes if item[0] == "error")
    assert failure[1] == "PublicationConflictError", repr(outcomes)


@pytest.mark.parametrize("difference", ["contents", "selectors", "declaration"])
def test_different_publication_conflicts(tmp_path: Path, difference: str) -> None:
    root = tmp_path / "root"
    first = make_stage(root)
    changed_definition = declaration()
    downloads = cast(list[dict[str, object]], changed_definition["downloads"])
    downloads[0]["url"] = "https://example.org/different.txt"
    second = make_stage(
        root,
        definition=changed_definition if difference == "declaration" else None,
        contents=b"different" if difference == "contents" else CONTENTS,
    )
    published = publish_fixture(first)

    with pytest.raises(PublicationConflictError):
        if difference == "selectors":
            publish_stage(second, directories=("data",))
        else:
            publish_fixture(second)

    assert second.is_dir()
    assert (published.path / "data" / "result.txt").read_bytes() == CONTENTS
    assert (published.path / "standalone.txt").read_bytes() == b"standalone"


@pytest.mark.parametrize(
    "damage",
    [
        "missing-manifest",
        "invalid-json",
        "old-schema",
        "missing-file",
        "changed-file",
        "extra-file",
        "missing-directory",
        "extra-directory",
    ],
)
def test_corrupt_existing_installation_is_verification_failure(
    tmp_path: Path, damage: str
) -> None:
    root = tmp_path / "root"
    first = make_stage(root)
    second = make_stage(root)
    published = publish_fixture(first)
    manifest = published.path / "manifest.json"
    output = published.path / "data" / "result.txt"

    if damage == "missing-manifest":
        manifest.unlink()
    elif damage == "invalid-json":
        manifest.write_text("{", encoding="utf-8")
    elif damage == "old-schema":
        manifest.write_text('{"schema_version":1}', encoding="utf-8")
    elif damage == "missing-file":
        output.unlink()
    elif damage == "changed-file":
        output.write_bytes(b"x" * len(CONTENTS))
    elif damage == "extra-file":
        (published.path / "data" / "extra").write_bytes(b"extra")
    elif damage == "missing-directory":
        (published.path / "data" / "empty").rmdir()
    else:
        (published.path / "data" / "extra").mkdir()

    with pytest.raises(VerificationError):
        publish_fixture(second)

    assert second.is_dir()
    assert (second / "outputs" / "data" / "result.txt").read_bytes() == CONTENTS


def test_existing_corruption_precedes_publication_conflict(tmp_path: Path) -> None:
    root = tmp_path / "root"
    first = make_stage(root)
    second = make_stage(root, contents=b"different output")
    published = publish_fixture(first)
    (published.path / "data" / "result.txt").unlink()

    with pytest.raises(VerificationError):
        publish_fixture(second)

    assert second.is_dir()


@pytest.mark.parametrize(
    ("arguments", "expected_status"),
    [
        ([], 2),
        (["--file", "missing.txt"], 3),
        (["--directory", "missing"], 3),
        (["--file", "../escape"], 2),
        (["--file", "manifest.json"], 2),
        (["--file", "standalone.txt", "--file", "standalone.txt"], 2),
        (["--directory", "data", "--file", "data/result.txt"], 2),
    ],
)
def test_invalid_selectors_are_not_published(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
    expected_status: int,
) -> None:
    root = tmp_path / "root"
    stage = make_stage(root)

    status = main(["publish", "--stage", str(stage), *arguments])

    captured = capsys.readouterr()
    assert status == expected_status
    assert captured.out == ""
    assert captured.err
    assert stage.is_dir()
    assert not artifact_directory(root, NAME, VERSION).exists()


@pytest.mark.parametrize(
    "arguments",
    [
        ["--directory", "standalone.txt"],
        ["--file", "data"],
    ],
)
def test_selector_type_mismatch_is_rejected(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
) -> None:
    root = tmp_path / "root"
    stage = make_stage(root)

    status = main(["publish", "--stage", str(stage), *arguments])

    captured = capsys.readouterr()
    assert status != 0
    assert captured.out == ""
    assert captured.err
    assert stage.is_dir()
    assert not artifact_directory(root, NAME, VERSION).exists()


@pytest.mark.parametrize("kind", ["file", "directory"])
def test_selected_symlink_is_rejected(tmp_path: Path, kind: str) -> None:
    root = tmp_path / "root"
    stage = make_stage(root)
    target = tmp_path / "target"
    link = stage / "outputs" / "link"
    if kind == "directory":
        target.mkdir()
    else:
        target.write_bytes(b"outside")
    _make_symlink(link, target, directory=kind == "directory")

    with pytest.raises(VerificationError):
        if kind == "directory":
            publish_stage(stage, directories=("link",))
        else:
            publish_stage(stage, files=("link",))

    assert stage.is_dir()
    assert not artifact_directory(root, NAME, VERSION).exists()


def test_symlink_inside_selected_directory_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    stage = make_stage(root)
    target = tmp_path / "target"
    target.write_bytes(b"outside")
    _make_symlink(stage / "outputs" / "data" / "link", target)

    with pytest.raises(VerificationError):
        publish_fixture(stage)

    assert stage.is_dir()
    assert target.read_bytes() == b"outside"
    assert not artifact_directory(root, NAME, VERSION).exists()


def test_special_file_inside_selected_directory_is_rejected(tmp_path: Path) -> None:
    mkfifo = getattr(os, "mkfifo", None)
    if mkfifo is None:
        pytest.skip("FIFO creation is unavailable")
    root = tmp_path / "root"
    stage = make_stage(root)
    try:
        mkfifo(stage / "outputs" / "data" / "fifo")
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"FIFO creation unavailable: {error}")

    with pytest.raises(VerificationError):
        publish_fixture(stage)

    assert stage.is_dir()
    assert not artifact_directory(root, NAME, VERSION).exists()


def test_rename_failure_retains_workspaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    stage = make_stage(root)
    staging = root / ".staging"
    before = set(staging.iterdir())

    def fail_rename(*args: object, **kwargs: object) -> None:
        raise OSError("simulated rename failure")

    with monkeypatch.context() as patch:
        patch.setattr(publication.os, "rename", fail_rename)
        with pytest.raises(OSError, match="simulated rename failure") as error:
            publish_fixture(stage)

    retained = set(staging.iterdir()) - before
    assert stage.is_dir()
    assert len(retained) == 1
    workspace = retained.pop()
    assert workspace.is_dir()
    diagnostics = "\n".join([str(error.value), *getattr(error.value, "__notes__", [])])
    assert str(stage) in diagnostics
    assert str(workspace) in diagnostics
    assert not artifact_directory(root, NAME, VERSION).exists()


def test_explicit_stage_traversal_is_rejected(tmp_path: Path) -> None:
    stage = make_stage(tmp_path / "root")
    argument = str(stage.parent / "unused") + "/../" + stage.name

    with pytest.raises(StorageValidationError, match="traversal"):
        publish_fixture(Path(argument))

    assert stage.is_dir()


def test_publication_is_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = make_stage(tmp_path / "root")

    def fail_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("publication must not access the network")

    monkeypatch.setattr("socket.create_connection", fail_network)
    monkeypatch.setattr("urllib.request.urlopen", fail_network)

    assert publish_fixture(stage).status == "published"


def test_publish_cli_prints_only_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "root"
    stage = make_stage(root)
    destination = artifact_directory(root, NAME, VERSION)

    status = main(
        [
            "publish",
            "--stage",
            str(stage),
            "--file",
            "standalone.txt",
            "--directory",
            "data",
        ]
    )

    captured = capsys.readouterr()
    assert status == 0
    assert captured.out == f"{destination}\n"
    assert captured.err == ""
    assert destination.is_dir()
    assert not stage.exists()


def test_publish_cli_json_and_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "root"
    first = make_stage(root)
    second = make_stage(root)
    record = tmp_path / "publish.json"
    destination = artifact_directory(root, NAME, VERSION)

    assert (
        main(
            [
                "publish",
                "--stage",
                str(first),
                "--file",
                "standalone.txt",
                "--directory",
                "data",
                "--record",
                str(record),
                "--json",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    expected = {
        "schema_version": 1,
        "status": "published",
        "name": NAME,
        "version": VERSION,
        "location": str(destination),
    }
    assert json.loads(captured.out) == expected
    assert json.loads(record.read_text(encoding="utf-8")) == expected
    assert captured.err == ""

    assert (
        main(
            [
                "publish",
                "--stage",
                str(second),
                "--directory",
                "data",
                "--file",
                "standalone.txt",
                "--json",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {**expected, "status": "already_exists"}
    assert captured.err == ""
    assert not second.exists()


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
def test_publish_cli_failure_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
    expected_status: int,
) -> None:
    root = tmp_path / "root"
    stage = make_stage(root)
    if failure == "metadata":
        (stage / "stage.json").write_text("{", encoding="utf-8")
    elif failure == "missing":
        (stage / "outputs" / "standalone.txt").unlink()
    elif failure == "verification":
        published = publish_fixture(make_stage(root))
        (published.path / "data" / "result.txt").write_bytes(b"x" * len(CONTENTS))
    elif failure == "conflict":
        publish_fixture(make_stage(root))
        (stage / "outputs" / "data" / "result.txt").write_bytes(b"different")
    else:

        def fail_publish(*args: object, **kwargs: object) -> None:
            raise OSError("simulated filesystem failure")

        monkeypatch.setattr("dbmgr.cli.publish_stage", fail_publish)

    status = main(
        [
            "publish",
            "--stage",
            str(stage),
            "--file",
            "standalone.txt",
            "--directory",
            "data",
        ]
    )

    captured = capsys.readouterr()
    assert status == expected_status
    assert captured.out == ""
    assert captured.err
    assert stage.is_dir()


def test_publish_cli_requires_stage(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as error:
        main(["publish", "--file", "result.txt"])

    captured = capsys.readouterr()
    assert error.value.code == 2
    assert captured.out == ""
    assert "required" in captured.err
    assert "--stage" in captured.err
