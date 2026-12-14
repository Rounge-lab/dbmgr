import json
import os
from copy import deepcopy
from pathlib import Path

import pytest

import dbmgr.storage as storage
from dbmgr.definition import DefinitionValidationError
from dbmgr.storage import StorageValidationError, artifact_directory, create_stage


@pytest.fixture
def definition() -> dict[str, object]:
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


def test_artifact_directory_layout_without_filesystem_creation(tmp_path: Path) -> None:
    root = tmp_path / "not-created"

    assert artifact_directory(root, "example-source", "1.8.0") == (
        root / "example-source" / "1.8.0"
    )
    assert not root.exists()


@pytest.mark.parametrize(
    "invalid",
    ["", ".", "..", "../escape", "a/b", "a\\b", "a b", "-leading", "a\0b"],
)
@pytest.mark.parametrize("field", ["name", "version"])
def test_rejects_invalid_name_or_version_before_filesystem_access(
    tmp_path: Path,
    definition: dict[str, object],
    invalid: str,
    field: str,
) -> None:
    root = tmp_path / "not-created"
    definition[field] = invalid

    with pytest.raises(StorageValidationError):
        artifact_directory(root, definition["name"], definition["version"])
    with pytest.raises(DefinitionValidationError):
        create_stage(definition, root)

    assert not root.exists()


def test_stages_are_unique_absolute_and_preserve_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    definition: dict[str, object],
) -> None:
    monkeypatch.chdir(tmp_path)
    original = deepcopy(definition)

    first = create_stage(definition, "relative-root")
    second = create_stage(definition, "relative-root")
    root = tmp_path / "relative-root"

    assert first.path.is_absolute()
    assert second.path.is_absolute()
    assert first.path != second.path
    assert first.path.parent == root / ".staging"
    assert second.path.parent == root / ".staging"
    prefix = "stage-example-source-1.8.0-"
    assert first.path.name.startswith(prefix)
    assert len(first.path.name) > len(prefix)

    metadata_path = first.path / "stage.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    assert metadata == {
        "schema_version": 2,
        "declaration": original,
        "install_root": str(root),
    }
    assert {path.name for path in first.path.iterdir()} == {
        "stage.json",
        "inputs",
        "outputs",
        "scratch",
    }
    for name in ("inputs", "outputs", "scratch"):
        assert (first.path / name).is_dir()
        assert list((first.path / name).iterdir()) == []
    assert definition == original

    definition["name"] = "changed"
    assert (
        json.loads(metadata_path.read_text(encoding="utf-8"))["declaration"] == original
    )


def test_invalid_definition_fails_before_creating_root(tmp_path: Path) -> None:
    root = tmp_path / "not-created"

    with pytest.raises(DefinitionValidationError):
        create_stage({"name": "example"}, root)

    assert not root.exists()


def test_existing_artifact_is_not_modified(
    tmp_path: Path,
    definition: dict[str, object],
) -> None:
    root = tmp_path / "root"
    final = artifact_directory(root, "example-source", "1.8.0")
    final.mkdir(parents=True)
    existing = final / "existing.txt"
    existing.write_text("published contents", encoding="utf-8")

    result = create_stage(definition, root)

    assert result.path.is_dir()
    assert existing.read_text(encoding="utf-8") == "published contents"
    assert list(final.iterdir()) == [existing]


def test_filesystem_error_propagates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    definition: dict[str, object],
) -> None:
    def fail_mkdtemp(*args: object, **kwargs: object) -> str:
        raise OSError("simulated filesystem failure")

    monkeypatch.setattr("dbmgr.storage.tempfile.mkdtemp", fail_mkdtemp)

    with pytest.raises(OSError, match="simulated filesystem failure"):
        create_stage(definition, tmp_path / "root")


def test_metadata_write_failure_retains_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    definition: dict[str, object],
) -> None:
    def fail_dump(*args: object, **kwargs: object) -> None:
        raise OSError("simulated metadata failure")

    monkeypatch.setattr("dbmgr.storage.json.dump", fail_dump)
    root = tmp_path / "root"

    with pytest.raises(OSError, match="simulated metadata failure") as error:
        create_stage(definition, root)

    stages = list((root / ".staging").iterdir())
    assert len(stages) == 1
    assert stages[0].is_dir()
    assert stages[0].is_absolute()
    assert any(str(stages[0]) in note for note in error.value.__notes__)


def test_subdirectory_creation_failure_retains_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    definition: dict[str, object],
) -> None:
    original = storage._create_directory_path
    failure = PermissionError("simulated outputs creation failure")

    def fail_outputs(path: Path, *, error_type: type[ValueError]) -> None:
        if path.name == "outputs":
            raise failure
        original(path, error_type=error_type)

    monkeypatch.setattr(storage, "_create_directory_path", fail_outputs)
    root = tmp_path / "root"

    with pytest.raises(PermissionError) as error:
        create_stage(definition, root)

    assert error.value is failure
    stages = list((root / ".staging").iterdir())
    assert len(stages) == 1
    stage = stages[0]
    assert stage.is_absolute()
    assert stage.is_dir()
    assert stage.name.startswith("stage-example-source-1.8.0-")
    assert (stage / "stage.json").is_file()
    assert (stage / "inputs").is_dir()
    assert any(str(stage) in note for note in error.value.__notes__)


def test_staging_does_not_access_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    definition: dict[str, object],
) -> None:
    def fail_if_network_is_used(*args: object, **kwargs: object) -> None:
        raise AssertionError("staging must not access the network")

    monkeypatch.setattr("socket.create_connection", fail_if_network_is_used)
    monkeypatch.setattr("urllib.request.urlopen", fail_if_network_is_used)

    result = create_stage(definition, tmp_path / "root")

    assert result.path.is_dir()


@pytest.mark.parametrize("root", ["", "invalid\0root", ".", "./destination"])
def test_invalid_root_is_rejected_before_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    definition: dict[str, object],
    root: str,
) -> None:
    monkeypatch.chdir(tmp_path)

    with pytest.raises(StorageValidationError, match="root"):
        create_stage(definition, root)

    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("case", ["absolute-dot", "absolute-parent", "relative-parent"])
def test_raw_root_traversal_is_rejected_before_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    definition: dict[str, object],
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
        create_stage(definition, root)

    assert list(tmp_path.iterdir()) == []


def test_root_traversal_is_rejected_before_writes(
    tmp_path: Path,
    definition: dict[str, object],
) -> None:
    root = tmp_path / "not-created" / ".." / "destination"

    with pytest.raises(StorageValidationError, match="traversal"):
        create_stage(definition, root)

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
    definition: dict[str, object],
    dangling: bool,
) -> None:
    target = tmp_path / "target"
    if not dangling:
        target.mkdir()
    link = tmp_path / "link"
    _make_symlink(link, target)

    with pytest.raises(StorageValidationError, match="nonsymlink directory"):
        create_stage(definition, link / "root")

    assert not (target / "root").exists()


@pytest.mark.parametrize("dangling", [False, True])
def test_symlink_staging_directory_is_rejected(
    tmp_path: Path,
    definition: dict[str, object],
    dangling: bool,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    target = tmp_path / "target"
    if not dangling:
        target.mkdir()
    _make_symlink(root / ".staging", target)

    with pytest.raises(StorageValidationError, match="nonsymlink directory"):
        create_stage(definition, root)

    if not dangling:
        assert list(target.iterdir()) == []
    else:
        assert not target.exists()


@pytest.mark.parametrize("component", ["root", "staging"])
def test_nondirectory_managed_component_is_rejected(
    tmp_path: Path,
    definition: dict[str, object],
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
        create_stage(definition, root)

    assert obstruction.read_text(encoding="utf-8") == "preserved"
