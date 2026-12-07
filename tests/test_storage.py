import json
import os
from copy import deepcopy
from pathlib import Path
from typing import cast

import pytest

from dbmgr.identity import artifact_id
from dbmgr.lockfile import LockfileValidationError
from dbmgr.storage import StorageValidationError, artifact_directory, create_stage


@pytest.fixture
def source_lockfile() -> dict[str, object]:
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
    return {
        "schema_version": 1,
        "artifacts": {
            source_id: {
                "specification": specification,
                "acquisition": {
                    "files": [
                        {
                            "path": "data/sequences.fasta.gz",
                            "urls": ["https://example.org/sequences.fasta.gz"],
                        }
                    ]
                },
            }
        },
        "requirements": {"source": {"acceptable": [source_id]}},
    }


def _source_id(lockfile: dict[str, object]) -> str:
    artifacts = cast(dict[str, object], lockfile["artifacts"])
    return next(iter(artifacts))


def _entry(lockfile: dict[str, object]) -> dict[str, object]:
    artifacts = cast(dict[str, object], lockfile["artifacts"])
    return cast(dict[str, object], artifacts[_source_id(lockfile)])


def test_artifact_directory_layout_without_filesystem_creation(tmp_path: Path) -> None:
    root = tmp_path / "not-created"
    digest = "ab" + "c" * 62

    assert artifact_directory(root, f"sha256:{digest}") == (
        root / "artifacts" / "sha256" / "ab" / digest
    )
    assert not root.exists()


@pytest.mark.parametrize(
    "invalid_id",
    [
        "sha256:" + "A" * 64,
        "sha256:" + "a" * 63,
        "sha256:" + "a" * 65,
        "sha256:" + "a" * 64 + "\n",
        "sha256:../../" + "a" * 64,
        "../sha256:" + "a" * 64,
        "sha256:" + "g" * 64,
    ],
)
def test_rejects_malformed_ids_before_filesystem_access(
    tmp_path: Path,
    source_lockfile: dict[str, object],
    invalid_id: str,
) -> None:
    root = tmp_path / "not-created"

    with pytest.raises(StorageValidationError):
        artifact_directory(root, invalid_id)
    with pytest.raises(StorageValidationError):
        create_stage(source_lockfile, invalid_id, root)

    assert not root.exists()


def test_stages_are_unique_absolute_and_preserve_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_lockfile: dict[str, object],
) -> None:
    monkeypatch.chdir(tmp_path)
    original = deepcopy(source_lockfile)
    source_id = _source_id(source_lockfile)

    first = create_stage(source_lockfile, source_id, "relative-root")
    second = create_stage(source_lockfile, source_id, "relative-root")
    root = tmp_path / "relative-root"

    assert first.artifact_id == source_id
    assert first.path.is_absolute()
    assert second.path.is_absolute()
    assert first.path != second.path
    assert first.path.parent == root / ".staging"
    assert second.path.parent == root / ".staging"
    assert first.path.name.startswith(f"sha256-{source_id[7:]}-")

    metadata_path = first.path / "stage.json"
    text = metadata_path.read_text(encoding="utf-8")
    metadata = json.loads(text)
    entry = _entry(source_lockfile)
    assert metadata == {
        "schema_version": 1,
        "artifact_id": source_id,
        "specification": entry["specification"],
        "install_root": str(root),
        "acquisition": entry["acquisition"],
    }
    assert (
        text
        == json.dumps(metadata, sort_keys=True, ensure_ascii=False, allow_nan=False)
        + "\n"
    )
    assert source_lockfile == original
    assert list(first.path.iterdir()) == [metadata_path]


def test_acquisition_is_omitted_when_absent(
    tmp_path: Path,
    source_lockfile: dict[str, object],
) -> None:
    del _entry(source_lockfile)["acquisition"]
    original = deepcopy(source_lockfile)
    result = create_stage(
        source_lockfile, _source_id(source_lockfile), tmp_path / "root"
    )

    metadata = json.loads((result.path / "stage.json").read_text(encoding="utf-8"))
    assert metadata == {
        "schema_version": 1,
        "artifact_id": result.artifact_id,
        "specification": _entry(source_lockfile)["specification"],
        "install_root": str(tmp_path / "root"),
    }
    assert source_lockfile == original


def test_invalid_lockfile_fails_before_creating_root(tmp_path: Path) -> None:
    root = tmp_path / "not-created"

    with pytest.raises(LockfileValidationError):
        create_stage({"schema_version": 2}, "sha256:" + "a" * 64, root)

    assert not root.exists()


def test_absent_artifact_fails_before_creating_root(
    tmp_path: Path,
    source_lockfile: dict[str, object],
) -> None:
    root = tmp_path / "not-created"
    missing_id = "sha256:" + "0" * 64
    assert missing_id != _source_id(source_lockfile)

    with pytest.raises(StorageValidationError, match="missing from the lockfile"):
        create_stage(source_lockfile, missing_id, root)

    assert not root.exists()


def test_existing_artifact_is_not_modified(
    tmp_path: Path,
    source_lockfile: dict[str, object],
) -> None:
    root = tmp_path / "root"
    source_id = _source_id(source_lockfile)
    final = artifact_directory(root, source_id)
    final.mkdir(parents=True)
    existing = final / "existing.txt"
    existing.write_text("published contents", encoding="utf-8")

    result = create_stage(source_lockfile, source_id, root)

    assert result.path.is_dir()
    assert existing.read_text(encoding="utf-8") == "published contents"
    assert list(final.iterdir()) == [existing]


def test_filesystem_error_propagates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_lockfile: dict[str, object],
) -> None:
    def fail_mkdtemp(*args: object, **kwargs: object) -> str:
        raise OSError("simulated filesystem failure")

    monkeypatch.setattr("dbmgr.storage.tempfile.mkdtemp", fail_mkdtemp)

    with pytest.raises(OSError, match="simulated filesystem failure"):
        create_stage(source_lockfile, _source_id(source_lockfile), tmp_path / "root")


def test_metadata_write_failure_retains_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_lockfile: dict[str, object],
) -> None:
    def fail_dump(*args: object, **kwargs: object) -> None:
        raise OSError("simulated metadata failure")

    monkeypatch.setattr("dbmgr.storage.json.dump", fail_dump)
    root = tmp_path / "root"

    with pytest.raises(OSError, match="simulated metadata failure"):
        create_stage(source_lockfile, _source_id(source_lockfile), root)

    stages = list((root / ".staging").iterdir())
    assert len(stages) == 1
    assert stages[0].is_dir()
    assert (stages[0] / "stage.json").exists()


def test_staging_does_not_access_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_lockfile: dict[str, object],
) -> None:
    def fail_if_network_is_used(*args: object, **kwargs: object) -> None:
        raise AssertionError("staging must not access the network")

    monkeypatch.setattr("socket.create_connection", fail_if_network_is_used)
    monkeypatch.setattr("urllib.request.urlopen", fail_if_network_is_used)

    result = create_stage(
        source_lockfile, _source_id(source_lockfile), tmp_path / "root"
    )

    assert result.path.is_dir()


@pytest.mark.parametrize("root", ["", "invalid\0root", ".", "./destination"])
def test_invalid_root_is_rejected_before_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_lockfile: dict[str, object],
    root: str,
) -> None:
    monkeypatch.chdir(tmp_path)

    with pytest.raises(StorageValidationError, match="root"):
        create_stage(source_lockfile, _source_id(source_lockfile), root)

    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("case", ["absolute-dot", "absolute-parent", "relative-parent"])
def test_raw_root_traversal_is_rejected_before_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_lockfile: dict[str, object],
    case: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    if case == "absolute-dot":
        root = f"{tmp_path}{os.sep}."
    elif case == "absolute-parent":
        root = f"{tmp_path}{os.sep}unused{os.sep}..{os.sep}destination"
    else:
        root = f"unused{os.sep}..{os.sep}destination"

    with pytest.raises(StorageValidationError, match="traversal"):
        create_stage(source_lockfile, _source_id(source_lockfile), root)

    assert list(tmp_path.iterdir()) == []


def test_root_traversal_is_rejected_before_writes(
    tmp_path: Path,
    source_lockfile: dict[str, object],
) -> None:
    root = tmp_path / "not-created" / ".." / "destination"

    with pytest.raises(StorageValidationError, match="traversal"):
        create_stage(source_lockfile, _source_id(source_lockfile), root)

    assert not (tmp_path / "not-created").exists()
    assert not (tmp_path / "destination").exists()


def _make_symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"symlink creation unavailable: {error}")


@pytest.mark.parametrize("dangling", [False, True])
def test_symlink_root_component_is_rejected(
    tmp_path: Path,
    source_lockfile: dict[str, object],
    dangling: bool,
) -> None:
    target = tmp_path / "target"
    if not dangling:
        target.mkdir()
    link = tmp_path / "link"
    _make_symlink(link, target)

    with pytest.raises(StorageValidationError, match="nonsymlink directory"):
        create_stage(source_lockfile, _source_id(source_lockfile), link / "root")

    assert not (target / "root").exists()


@pytest.mark.parametrize("dangling", [False, True])
def test_symlink_staging_directory_is_rejected(
    tmp_path: Path,
    source_lockfile: dict[str, object],
    dangling: bool,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    target = tmp_path / "target"
    if not dangling:
        target.mkdir()
    _make_symlink(root / ".staging", target)

    with pytest.raises(StorageValidationError, match="nonsymlink directory"):
        create_stage(source_lockfile, _source_id(source_lockfile), root)

    if not dangling:
        assert list(target.iterdir()) == []
    else:
        assert not target.exists()


@pytest.mark.parametrize("component", ["root", "staging"])
def test_nondirectory_managed_component_is_rejected(
    tmp_path: Path,
    source_lockfile: dict[str, object],
    component: str,
) -> None:
    root = tmp_path / "root"
    if component == "root":
        obstruction = root
    else:
        root.mkdir()
        obstruction = root / ".staging"
    obstruction.write_text("preserved", encoding="utf-8")

    with pytest.raises(StorageValidationError, match="nonsymlink directory"):
        create_stage(source_lockfile, _source_id(source_lockfile), root)

    assert obstruction.read_text(encoding="utf-8") == "preserved"
