"""Regression tests for shared stage-location validation."""

import hashlib
import json
import os
import shutil
import socket
from collections.abc import Callable
from pathlib import Path
from typing import NoReturn, cast

import pytest

import dbmgr.fetching as fetching
import dbmgr.publication as publication
from dbmgr.identity import artifact_id
from dbmgr.storage import StorageValidationError, create_stage
from dbmgr.verification import load_stage_metadata, verify_stage

SOURCE_BYTES = b"small source fixture\n"

INVALID_CASES = (
    "empty",
    "nul",
    "stage-dot",
    "stage-dot-dot",
    "path-dot-dot",
    "outside-staging",
    "wrong-name",
    "empty-suffix",
    "root-dot",
    "root-dot-dot",
    "stage-symlink",
    "ancestor-symlink",
)


def _make_stage(root: Path) -> Path:
    specification: dict[str, object] = {
        "schema_version": 1,
        "kind": "source",
        "name": "source",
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
    selected_id = artifact_id(specification)
    lockfile: dict[str, object] = {
        "schema_version": 1,
        "artifacts": {selected_id: {"specification": specification}},
        "requirements": {"source": {"acceptable": [selected_id]}},
    }
    stage = create_stage(lockfile, selected_id, root).path
    (stage / "data").mkdir()
    (stage / "data/source.txt").write_bytes(SOURCE_BYTES)
    return stage


def _rewrite_root(stage: Path, root: str) -> None:
    metadata_path = stage / "stage.json"
    metadata = cast(
        dict[str, object], json.loads(metadata_path.read_text(encoding="utf-8"))
    )
    metadata["install_root"] = root
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")


def _symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"symlink creation is unavailable: {error}")


def _snapshot(root: Path) -> dict[str, tuple[str, bytes | str | None]]:
    result: dict[str, tuple[str, bytes | str | None]] = {}

    def visit(directory: Path) -> None:
        for child in directory.iterdir():
            relative = child.relative_to(root).as_posix()
            if child.is_symlink():
                result[relative] = ("symlink", os.readlink(child))
            elif child.is_dir():
                result[relative] = ("directory", None)
                visit(child)
            elif child.is_file():
                result[relative] = ("file", child.read_bytes())
            else:
                result[relative] = ("other", None)

    visit(root)
    return result


def _invalid_argument(
    case: str, root: Path, stage: Path, tmp_path: Path
) -> tuple[str | Path, Path | None]:
    supplied: str | Path = stage
    candidate: Path | None = None

    if case == "empty":
        supplied = ""
    elif case == "nul":
        supplied = f"{stage}\0invalid"
    elif case == "stage-dot":
        supplied = f"{stage.parent}{os.sep}.{os.sep}{stage.name}"
    elif case == "stage-dot-dot":
        supplied = (
            f"{stage.parent}{os.sep}unused{os.sep}..{os.sep}{stage.name}"
        )
    elif case == "path-dot-dot":
        supplied = stage.parent / "unused" / ".." / stage.name
    elif case == "outside-staging":
        candidate = root / stage.name
        shutil.copytree(stage, candidate)
        supplied = candidate
    elif case == "wrong-name":
        candidate = stage.parent / "incorrect-generated-name"
        shutil.copytree(stage, candidate)
        supplied = candidate
    elif case == "empty-suffix":
        metadata = load_stage_metadata(stage)
        recorded_id = cast(str, metadata["artifact_id"])
        prefix = f"sha256-{recorded_id[7:]}-"
        candidate = stage.parent / prefix
        shutil.copytree(stage, candidate)
        supplied = candidate
    elif case == "root-dot":
        _rewrite_root(stage, f"{root}{os.sep}.")
    elif case == "root-dot-dot":
        _rewrite_root(stage, f"{root}{os.sep}unused{os.sep}..")
    elif case == "stage-symlink":
        supplied = stage.parent / "linked-stage"
        _symlink(supplied, stage, directory=True)
    elif case == "ancestor-symlink":
        link = tmp_path / "linked-root"
        _symlink(link, root, directory=True)
        supplied = link / ".staging" / stage.name
    else:
        raise AssertionError(f"unknown case: {case}")

    return supplied, candidate


def _forbidden(*args: object, **kwargs: object) -> NoReturn:
    raise AssertionError("invalid stage reached a forbidden operation")


@pytest.mark.parametrize("case", INVALID_CASES)
@pytest.mark.parametrize(
    "entry_point",
    ("metadata", "verify", "fetch", "publish"),
)
def test_invalid_stage_locations_fail_before_operations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    entry_point: str,
) -> None:
    root = tmp_path.resolve() / "root"
    stage = _make_stage(root)
    supplied, candidate = _invalid_argument(case, root, stage, tmp_path)

    metadata_before = (stage / "stage.json").read_bytes()
    source_before = (stage / "data/source.txt").read_bytes()
    before = _snapshot(root)

    monkeypatch.setattr(fetching, "build_opener", _forbidden)
    monkeypatch.setattr(socket, "create_connection", _forbidden)
    monkeypatch.setattr(publication, "verify_stage", _forbidden)
    monkeypatch.setattr(publication, "_create_directory_path", _forbidden)
    monkeypatch.setattr(publication, "artifact_publication_lock", _forbidden)
    monkeypatch.setattr(publication.os, "rename", _forbidden)

    with pytest.raises(StorageValidationError):
        if entry_point == "metadata":
            load_stage_metadata(supplied)
        elif entry_point == "verify":
            verify_stage(supplied)
        elif entry_point == "fetch":
            fetching.fetch_stage(supplied)
        else:
            publication.publish_stage(supplied)

    assert _snapshot(root) == before
    assert (stage / "stage.json").read_bytes() == metadata_before
    assert (stage / "data/source.txt").read_bytes() == source_before
    for workspace in (stage, candidate):
        if workspace is not None:
            assert not (workspace / "manifest.json").exists()
            assert not (workspace / "receipt.json").exists()


@pytest.mark.parametrize("entry_point", [load_stage_metadata, verify_stage])
@pytest.mark.parametrize("missing", ["stage", "metadata"])
def test_missing_stage_or_metadata_preserves_file_not_found(
    tmp_path: Path,
    entry_point: Callable[[str | Path], object],
    missing: str,
) -> None:
    root = tmp_path.resolve() / "root"
    stage = _make_stage(root)
    supplied = stage
    if missing == "stage":
        supplied = stage.parent / "missing"
    else:
        (stage / "stage.json").unlink()

    before = _snapshot(root)
    with pytest.raises(FileNotFoundError):
        entry_point(supplied)
    assert _snapshot(root) == before


@pytest.mark.parametrize("entry_point", [load_stage_metadata, verify_stage])
def test_metadata_symlink_is_rejected(
    tmp_path: Path,
    entry_point: Callable[[str | Path], object],
) -> None:
    root = tmp_path.resolve() / "root"
    stage = _make_stage(root)
    metadata = stage / "stage.json"
    target = tmp_path / "metadata.json"
    target.write_bytes(metadata.read_bytes())
    metadata.unlink()
    _symlink(metadata, target)

    before = _snapshot(root)
    with pytest.raises(StorageValidationError):
        entry_point(stage)
    assert _snapshot(root) == before
