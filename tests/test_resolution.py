import hashlib
import json
import shutil
import socket
import urllib.request
from pathlib import Path
from typing import cast

import pytest

from dbmgr import Resolver
from dbmgr.identity import artifact_id
from dbmgr.loading import LockfileLoadError
from dbmgr.managed_verification import (
    load_managed_manifest,
    verify_managed_artifact,
)
from dbmgr.publication import publish_stage
from dbmgr.resolution import (
    ResolutionNotFoundError,
    ResolutionValidationError,
    resolution_record,
)
from dbmgr.storage import artifact_directory, create_stage
from dbmgr.verification import VerificationError

SOURCE_BYTES = b"source fixture\n"
LOOKUP_BYTES = b"lookup fixture\n"
DATA_BYTES = b"index fixture\n"


def source_specification() -> dict[str, object]:
    return {
        "schema_version": 1,
        "kind": "source",
        "name": "fixture-source",
        "release": "1",
        "files": [
            {
                "path": "data/source.txt",
                "sha256": hashlib.sha256(SOURCE_BYTES).hexdigest(),
                "checksum_origin": "upstream",
            }
        ],
        "outputs": {
            "tool_path": {"path": "data", "type": "directory"},
            "required": [{"path": "data/source.txt", "type": "file"}],
        },
    }


def index_specification(
    source_id: str,
    *,
    release: str = "1",
    builder_version: str = "1",
    constraints: dict[str, object] | None = None,
) -> dict[str, object]:
    specification: dict[str, object] = {
        "schema_version": 1,
        "kind": "index",
        "name": "fixture-index",
        "release": release,
        "inputs": [{"name": "source", "artifact_id": source_id}],
        "builder": {
            "name": "fixture-builder",
            "version": builder_version,
            "parameters": {"mode": "fixture"},
        },
        "outputs": {
            "tool_path": {"path": "data/index", "type": "prefix"},
            "required": [
                {"path": "data/index.lookup", "type": "file"},
                {"path": "data/index.data", "type": "file"},
            ],
        },
    }
    if constraints is not None:
        specification["constraints"] = constraints
    return specification


def make_lockfile(
    specifications: list[dict[str, object]],
    acceptable: list[str],
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "artifacts": {
            artifact_id(specification): {"specification": specification}
            for specification in specifications
        },
        "requirements": {"fixture": {"acceptable": acceptable}},
    }


def write_lockfile(path: Path, lockfile: dict[str, object]) -> Path:
    path.write_text(json.dumps(lockfile), encoding="utf-8")
    return path


def install_artifact(
    lockfile: dict[str, object],
    selected_id: str,
    root: Path,
) -> Path:
    stage = create_stage(lockfile, selected_id, root.resolve()).path
    artifacts = cast(dict[str, dict[str, object]], lockfile["artifacts"])
    specification = cast(dict[str, object], artifacts[selected_id]["specification"])

    if specification["kind"] == "source":
        output = stage / "data/source.txt"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(SOURCE_BYTES)
    else:
        outputs = cast(dict[str, object], specification["outputs"])
        required = cast(list[dict[str, object]], outputs["required"])
        for declaration in required:
            output = stage.joinpath(*cast(str, declaration["path"]).split("/"))
            output.parent.mkdir(parents=True, exist_ok=True)
            contents = LOOKUP_BYTES if output.name.endswith(".lookup") else DATA_BYTES
            output.write_bytes(contents)
        tool_path = cast(dict[str, object], outputs["tool_path"])
        prefix = stage.joinpath(*cast(str, tool_path["path"]).split("/"))
        prefix.parent.mkdir(parents=True, exist_ok=True)

    return publish_stage(stage).path


def make_symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"symlink creation unavailable: {error}")


def snapshot(root: Path) -> dict[str, bytes | None]:
    entries: dict[str, bytes | None] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        entries[relative] = path.read_bytes() if path.is_file() else None
    return entries


@pytest.fixture
def fixture_artifacts(
    tmp_path: Path,
) -> tuple[dict[str, object], dict[str, object], str, str]:
    source = source_specification()
    source_id = artifact_id(source)
    index = index_specification(source_id)
    return source, index, source_id, artifact_id(index)


def test_source_result_and_record(
    tmp_path: Path,
    fixture_artifacts: tuple[dict[str, object], dict[str, object], str, str],
) -> None:
    source, _, source_id, _ = fixture_artifacts
    lockfile = make_lockfile([source], [source_id])
    lock = write_lockfile(tmp_path / "lock.json", lockfile)
    published = install_artifact(lockfile, source_id, tmp_path / "root")
    manifest = json.loads((published / "manifest.json").read_text(encoding="utf-8"))

    result = Resolver(lock, [tmp_path / "root"]).resolve("fixture")

    assert result.requirement == "fixture"
    assert result.artifact_id == source_id
    assert result.content_digest == manifest["content_digest"]
    assert result.location == published
    assert result.path == published / "data"
    assert result.source_type == "managed"
    assert result.verification_level == "manifest_and_required_paths"
    assert resolution_record(result) == {
        "schema_version": 1,
        "requirement": "fixture",
        "artifact_id": source_id,
        "content_digest": manifest["content_digest"],
        "source_type": "managed",
        "location": str(published),
        "tool_path": str(published / "data"),
        "verification_level": "manifest_and_required_paths",
    }


def test_index_resolves_prefix_without_installed_source(
    tmp_path: Path,
    fixture_artifacts: tuple[dict[str, object], dict[str, object], str, str],
) -> None:
    source, index, source_id, index_id = fixture_artifacts
    lockfile = make_lockfile([source, index], [index_id])
    lock = write_lockfile(tmp_path / "lock.json", lockfile)
    root = tmp_path.resolve() / "root"
    published = install_artifact(lockfile, index_id, root)

    result = Resolver(lock, [root]).resolve("fixture")

    assert result.artifact_id == index_id
    assert result.path == published / "data/index"
    assert not result.path.exists()
    assert not artifact_directory(root, source_id).exists()


def test_candidate_order_precedes_root_order(
    tmp_path: Path,
    fixture_artifacts: tuple[dict[str, object], dict[str, object], str, str],
) -> None:
    source, preferred, source_id, preferred_id = fixture_artifacts
    fallback = index_specification(source_id, release="2")
    fallback_id = artifact_id(fallback)
    lockfile = make_lockfile([source, preferred, fallback], [preferred_id, fallback_id])
    lock = write_lockfile(tmp_path / "lock.json", lockfile)
    first = tmp_path.resolve() / "first"
    second = tmp_path.resolve() / "second"
    install_artifact(lockfile, fallback_id, first)
    preferred_path = install_artifact(lockfile, preferred_id, second)

    result = Resolver(lock, [first, second]).resolve("fixture")

    assert result.artifact_id == preferred_id
    assert result.location == preferred_path


def test_root_order_breaks_ties(
    tmp_path: Path,
    fixture_artifacts: tuple[dict[str, object], dict[str, object], str, str],
) -> None:
    source, index, _, index_id = fixture_artifacts
    lockfile = make_lockfile([source, index], [index_id])
    lock = write_lockfile(tmp_path / "lock.json", lockfile)
    first = tmp_path.resolve() / "first"
    second = tmp_path.resolve() / "second"
    first_path = install_artifact(lockfile, index_id, first)
    install_artifact(lockfile, index_id, second)

    assert Resolver(lock, [first, second]).resolve("fixture").location == first_path


def test_missing_preferred_falls_back(
    tmp_path: Path,
    fixture_artifacts: tuple[dict[str, object], dict[str, object], str, str],
) -> None:
    source, preferred, source_id, preferred_id = fixture_artifacts
    fallback = index_specification(source_id, builder_version="2")
    fallback_id = artifact_id(fallback)
    lockfile = make_lockfile([source, preferred, fallback], [preferred_id, fallback_id])
    lock = write_lockfile(tmp_path / "lock.json", lockfile)
    root = tmp_path.resolve() / "root"
    install_artifact(lockfile, fallback_id, root)

    assert Resolver(lock, [root]).resolve("fixture").artifact_id == fallback_id


def test_same_name_unacceptable_id_is_not_selected(
    tmp_path: Path,
    fixture_artifacts: tuple[dict[str, object], dict[str, object], str, str],
) -> None:
    source, index, source_id, index_id = fixture_artifacts
    other = index_specification(source_id, release="2")
    other_id = artifact_id(other)
    lockfile = make_lockfile([source, index, other], [index_id])
    lock = write_lockfile(tmp_path / "lock.json", lockfile)
    root = tmp_path.resolve() / "root"
    install_artifact(lockfile, other_id, root)

    with pytest.raises(ResolutionNotFoundError):
        Resolver(lock, [root]).resolve("fixture")


def test_aggregate_rejection_order(
    tmp_path: Path,
    fixture_artifacts: tuple[dict[str, object], dict[str, object], str, str],
) -> None:
    source, index, source_id, index_id = fixture_artifacts
    second_index = index_specification(source_id, release="2")
    second_id = artifact_id(second_index)
    lockfile = make_lockfile([source, index, second_index], [index_id, second_id])
    lock = write_lockfile(tmp_path / "lock.json", lockfile)
    roots = [tmp_path.resolve() / "first", tmp_path.resolve() / "second"]

    with pytest.raises(ResolutionNotFoundError) as caught:
        Resolver(lock, roots).resolve("fixture")

    error = caught.value
    assert error.requirement == "fixture"
    assert len(error.rejections) == 4
    expected = [
        (candidate, artifact_directory(root, candidate))
        for candidate in (index_id, second_id)
        for root in roots
    ]
    assert [(item.artifact_id, item.location) for item in error.rejections] == expected
    for rejection in error.rejections:
        assert rejection.reason
        assert rejection.artifact_id in str(error)
        assert str(rejection.location) in str(error)


@pytest.mark.parametrize(
    "damage",
    [
        "missing-directory",
        "missing-manifest",
        "malformed-manifest",
        "duplicate-keys",
        "missing-file",
        "wrong-type",
        "symlink-manifest",
        "symlink-output",
        "symlink-ancestor",
    ],
)
def test_invalid_candidates_are_rejected(
    tmp_path: Path,
    fixture_artifacts: tuple[dict[str, object], dict[str, object], str, str],
    damage: str,
) -> None:
    source, index, _, index_id = fixture_artifacts
    lockfile = make_lockfile([source, index], [index_id])
    lock = write_lockfile(tmp_path / "lock.json", lockfile)
    root = tmp_path.resolve() / "root"
    published = install_artifact(lockfile, index_id, root)
    manifest = published / "manifest.json"
    output = published / "data/index.lookup"

    if damage == "missing-directory":
        shutil.rmtree(published)
    elif damage == "missing-manifest":
        manifest.unlink()
    elif damage == "malformed-manifest":
        manifest.write_text("{", encoding="utf-8")
    elif damage == "duplicate-keys":
        manifest.write_text('{"schema_version":1,"schema_version":1}', encoding="utf-8")
    elif damage == "missing-file":
        output.unlink()
    elif damage == "wrong-type":
        output.unlink()
        output.mkdir()
    elif damage == "symlink-manifest":
        target = tmp_path / "manifest-copy.json"
        shutil.copyfile(manifest, target)
        manifest.unlink()
        make_symlink(manifest, target)
    elif damage == "symlink-output":
        target = tmp_path / "output-copy"
        shutil.copyfile(output, target)
        output.unlink()
        make_symlink(output, target)
    else:
        ancestor = root / "artifacts"
        target = tmp_path / "moved-artifacts"
        ancestor.rename(target)
        make_symlink(ancestor, target, directory=True)

    with pytest.raises(ResolutionNotFoundError) as caught:
        Resolver(lock, [root]).resolve("fixture")

    assert len(caught.value.rejections) == 1
    assert caught.value.rejections[0].reason


def test_manifest_for_different_artifact_is_rejected(
    tmp_path: Path,
    fixture_artifacts: tuple[dict[str, object], dict[str, object], str, str],
) -> None:
    source, index, source_id, index_id = fixture_artifacts
    other = index_specification(source_id, release="2")
    other_id = artifact_id(other)
    lockfile = make_lockfile([source, index, other], [index_id])
    lock = write_lockfile(tmp_path / "lock.json", lockfile)
    root = tmp_path.resolve() / "root"
    requested = install_artifact(lockfile, index_id, root)
    different = install_artifact(lockfile, other_id, root)
    shutil.copyfile(different / "manifest.json", requested / "manifest.json")

    with pytest.raises(ResolutionNotFoundError) as caught:
        Resolver(lock, [root]).resolve("fixture")

    assert "artifact ID" in caught.value.rejections[0].reason


def test_missing_prefix_parent_is_rejected(tmp_path: Path) -> None:
    source = source_specification()
    index = index_specification(artifact_id(source))
    outputs = cast(dict[str, object], index["outputs"])
    outputs["required"] = [{"path": "elsewhere/index.lookup", "type": "file"}]
    index_id = artifact_id(index)
    lockfile = make_lockfile([source, index], [index_id])
    lock = write_lockfile(tmp_path / "lock.json", lockfile)
    root = tmp_path.resolve() / "root"
    published = install_artifact(lockfile, index_id, root)
    (published / "data").rmdir()

    with pytest.raises(ResolutionNotFoundError) as caught:
        Resolver(lock, [root]).resolve("fixture")

    assert "data/index" in caught.value.rejections[0].reason


def test_permission_error_falls_back_to_second_root(
    tmp_path: Path,
    fixture_artifacts: tuple[dict[str, object], dict[str, object], str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, index, _, index_id = fixture_artifacts
    lockfile = make_lockfile([source, index], [index_id])
    lock = write_lockfile(tmp_path / "lock.json", lockfile)
    first = tmp_path.resolve() / "first"
    second = tmp_path.resolve() / "second"
    published = install_artifact(lockfile, index_id, second)
    real_load = load_managed_manifest

    def load(root: str | Path, candidate: str) -> tuple[Path, dict[str, object]]:
        if Path(root) == first:
            raise PermissionError("simulated denial")
        return real_load(root, candidate)

    monkeypatch.setattr("dbmgr.resolution.load_managed_manifest", load)
    assert Resolver(lock, [first, second]).resolve("fixture").location == published


def test_constraints_fail_closed_and_allow_fallback(tmp_path: Path) -> None:
    source = source_specification()
    source_id = artifact_id(source)
    constrained = index_specification(
        source_id, constraints={"index_format": "fixture-v1"}
    )
    fallback = index_specification(source_id, release="2")
    constrained_id = artifact_id(constrained)
    fallback_id = artifact_id(fallback)
    root = tmp_path.resolve() / "root"
    locked = make_lockfile([source, constrained, fallback], [constrained_id])
    install_artifact(locked, constrained_id, root)
    lock = write_lockfile(tmp_path / "lock.json", locked)

    with pytest.raises(ResolutionNotFoundError) as caught:
        Resolver(lock, [root]).resolve("fixture")

    assert (
        "unsupported constraint keys: index_format" in caught.value.rejections[0].reason
    )

    locked = make_lockfile(
        [source, constrained, fallback], [constrained_id, fallback_id]
    )
    install_artifact(locked, fallback_id, root)
    write_lockfile(lock, locked)
    assert Resolver(lock, [root]).resolve("fixture").artifact_id == fallback_id


def test_empty_constraints_are_accepted(tmp_path: Path) -> None:
    source = source_specification()
    index = index_specification(artifact_id(source), constraints={})
    index_id = artifact_id(index)
    lockfile = make_lockfile([source, index], [index_id])
    lock = write_lockfile(tmp_path / "lock.json", lockfile)
    root = tmp_path.resolve() / "root"
    install_artifact(lockfile, index_id, root)

    assert Resolver(lock, [root]).resolve("fixture").artifact_id == index_id


@pytest.mark.parametrize("requirement", ["", "unknown"])
def test_invalid_requirement(
    tmp_path: Path,
    fixture_artifacts: tuple[dict[str, object], dict[str, object], str, str],
    requirement: str,
) -> None:
    source, _, source_id, _ = fixture_artifacts
    lock = write_lockfile(tmp_path / "lock.json", make_lockfile([source], [source_id]))
    with pytest.raises(ResolutionValidationError):
        Resolver(lock, [tmp_path / "root"]).resolve(requirement)


def test_invalid_lockfile(tmp_path: Path) -> None:
    lock = tmp_path / "lock.json"
    lock.write_text("{}", encoding="utf-8")
    with pytest.raises(LockfileLoadError):
        Resolver(lock, [tmp_path / "root"])


@pytest.mark.parametrize(
    "roots",
    [
        "root",
        Path("root"),
        [],
        [123],
        [""],
        ["root\x00bad"],
        ["root/../other"],
    ],
)
def test_invalid_roots(
    tmp_path: Path,
    fixture_artifacts: tuple[dict[str, object], dict[str, object], str, str],
    roots: object,
) -> None:
    source, _, source_id, _ = fixture_artifacts
    lock = write_lockfile(tmp_path / "lock.json", make_lockfile([source], [source_id]))
    with pytest.raises(ResolutionValidationError):
        Resolver(lock, cast(list[str | Path], roots))


def test_resolution_is_shallow_offline_and_read_only(
    tmp_path: Path,
    fixture_artifacts: tuple[dict[str, object], dict[str, object], str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, index, _, index_id = fixture_artifacts
    lockfile = make_lockfile([source, index], [index_id])
    lock = write_lockfile(tmp_path / "lock.json", lockfile)
    root = tmp_path.resolve() / "root"
    published = install_artifact(lockfile, index_id, root)
    before = snapshot(root)

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("unexpected hashing or network access")

    monkeypatch.setattr("dbmgr.verification._hash_file", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)

    assert Resolver(lock, [root]).resolve("fixture").location == published
    assert snapshot(root) == before


def test_shallow_resolution_does_not_detect_changed_bytes(
    tmp_path: Path,
    fixture_artifacts: tuple[dict[str, object], dict[str, object], str, str],
) -> None:
    source, index, _, index_id = fixture_artifacts
    lockfile = make_lockfile([source, index], [index_id])
    lock = write_lockfile(tmp_path / "lock.json", lockfile)
    root = tmp_path.resolve() / "root"
    published = install_artifact(lockfile, index_id, root)
    output = published / "data/index.data"
    output.write_bytes(b"x" * len(DATA_BYTES))

    assert Resolver(lock, [root]).resolve("fixture").artifact_id == index_id
    with pytest.raises(VerificationError):
        verify_managed_artifact(root, index_id)


def test_resolution_does_not_create_management_directories(
    tmp_path: Path,
    fixture_artifacts: tuple[dict[str, object], dict[str, object], str, str],
) -> None:
    source, index, _, index_id = fixture_artifacts
    lockfile = make_lockfile([source, index], [index_id])
    lock = write_lockfile(tmp_path / "lock.json", lockfile)
    original_root = tmp_path.resolve() / "original"
    published = install_artifact(lockfile, index_id, original_root)
    fresh_root = tmp_path.resolve() / "fresh"
    destination = artifact_directory(fresh_root, index_id)
    destination.parent.mkdir(parents=True)
    shutil.copytree(published, destination)

    assert Resolver(lock, [fresh_root]).resolve("fixture").location == destination
    assert not (fresh_root / ".locks").exists()
    assert not (fresh_root / ".staging").exists()
