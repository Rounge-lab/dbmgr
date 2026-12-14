import hashlib
import os
import socket
from pathlib import Path
from typing import NoReturn

import pytest

import dbmgr.assembly as assembly
from dbmgr.assembly import _copy_regular_file, assemble_selected_outputs
from dbmgr.outputs import OutputSelector
from dbmgr.storage import StorageValidationError
from dbmgr.verification import FileInventoryEntry, VerificationError


def _write(root: Path, relative: str, contents: bytes) -> None:
    path = root.joinpath(*relative.split("/"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(contents)


def _snapshot(root: Path) -> tuple[dict[str, bytes], set[str]]:
    files: dict[str, bytes] = {}
    directories: set[str] = set()
    for path in root.rglob("*"):
        relative = path.relative_to(root).as_posix()
        if path.is_dir():
            directories.add(relative)
        elif path.is_file():
            files[relative] = path.read_bytes()
    return files, directories


def _symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"symlink creation unavailable: {error}")


def _fifo(path: Path) -> None:
    mkfifo = getattr(os, "mkfifo", None)
    if mkfifo is None:
        pytest.skip("FIFO creation unavailable")
    try:
        mkfifo(path)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"FIFO creation unavailable: {error}")


@pytest.fixture
def roots(tmp_path: Path) -> tuple[Path, Path]:
    outputs = tmp_path / "outputs"
    workspace = tmp_path / "workspace"
    outputs.mkdir()
    workspace.mkdir()
    return outputs, workspace


def test_assemble_selected_outputs(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    outputs, workspace = roots
    selected = {
        "data/result.txt": b"result",
        "index/manifest.json": b"ordinary nested data",
        "index/nested/part.bin": b"index bytes",
    }
    for path, contents in selected.items():
        _write(outputs, path, contents)
    (outputs / "index/empty").mkdir()
    _write(outputs, "data/unselected.txt", b"unselected")
    _write(outputs, "other/file.txt", b"other")
    before = _snapshot(outputs)
    selectors = (
        OutputSelector("index", "directory"),
        OutputSelector("data/result.txt", "file"),
    )
    original_selectors = selectors

    def forbid_network(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("assembly must not access the network")

    monkeypatch.setattr(socket, "create_connection", forbid_network)
    result = assemble_selected_outputs(outputs, workspace, selectors)

    assert result.directories == ("data", "index", "index/empty", "index/nested")
    assert result.inventory == tuple(
        FileInventoryEntry(path, len(contents), hashlib.sha256(contents).hexdigest())
        for path, contents in sorted(selected.items())
    )
    assert _snapshot(workspace) == (
        selected,
        {"data", "index", "index/empty", "index/nested"},
    )
    assert _snapshot(outputs) == before
    assert selectors == original_selectors
    assert not (workspace / "stage.json").exists()
    assert not (workspace / "receipt.json").exists()
    assert not (workspace / "manifest.json").exists()

    (outputs / "data/result.txt").write_bytes(b"changed")
    assert (workspace / "data/result.txt").read_bytes() == b"result"


@pytest.mark.parametrize(
    "selectors",
    [
        (),
        (OutputSelector("a", "file"), OutputSelector("a", "file")),
        (OutputSelector("a", "directory"), OutputSelector("a/b", "file")),
        (OutputSelector("a/b", "file"), OutputSelector("a", "directory")),
        (OutputSelector("../escape", "file"),),
        (OutputSelector("/absolute", "file"),),
        (OutputSelector("a//b", "file"),),
        (OutputSelector("manifest.json", "file"),),
        (OutputSelector("stage.json/child", "file"),),
        (OutputSelector("receipt.json", "directory"),),
    ],
    ids=[
        "empty",
        "duplicate",
        "ancestor-first",
        "ancestor-last",
        "traversal",
        "absolute",
        "empty-component",
        "manifest",
        "stage",
        "receipt",
    ],
)
def test_invalid_selectors(
    roots: tuple[Path, Path], selectors: tuple[OutputSelector, ...]
) -> None:
    outputs, workspace = roots
    with pytest.raises(StorageValidationError):
        assemble_selected_outputs(outputs, workspace, selectors)
    assert list(workspace.iterdir()) == []


@pytest.mark.parametrize("selector_type", ["file", "directory"])
def test_missing_selected_path(roots: tuple[Path, Path], selector_type: str) -> None:
    outputs, workspace = roots
    with pytest.raises(FileNotFoundError):
        assemble_selected_outputs(
            outputs, workspace, (OutputSelector("missing", selector_type),)
        )


@pytest.mark.parametrize("selector_type", ["file", "directory"])
def test_selected_type_mismatch(roots: tuple[Path, Path], selector_type: str) -> None:
    outputs, workspace = roots
    if selector_type == "file":
        (outputs / "selected").mkdir()
    else:
        (outputs / "selected").write_bytes(b"file")

    with pytest.raises(VerificationError):
        assemble_selected_outputs(
            outputs, workspace, (OutputSelector("selected", selector_type),)
        )


@pytest.mark.parametrize("kind", ["file", "directory", "ancestor", "dangling"])
def test_selected_symlinks_are_rejected(
    roots: tuple[Path, Path], tmp_path: Path, kind: str
) -> None:
    outputs, workspace = roots
    target = tmp_path / "target"
    if kind in ("directory", "ancestor"):
        target.mkdir()
        (target / "file").write_bytes(b"data")
    elif kind == "file":
        target.write_bytes(b"data")

    if kind == "ancestor":
        _symlink(outputs / "link", target, directory=True)
        selector = OutputSelector("link/file", "file")
    else:
        _symlink(outputs / "link", target, directory=kind == "directory")
        selector = OutputSelector(
            "link", "directory" if kind == "directory" else "file"
        )

    with pytest.raises(VerificationError):
        assemble_selected_outputs(outputs, workspace, (selector,))


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_unsafe_entry_inside_selected_directory(
    roots: tuple[Path, Path], tmp_path: Path, kind: str
) -> None:
    outputs, workspace = roots
    selected = outputs / "selected"
    selected.mkdir()
    if kind == "symlink":
        _symlink(selected / "unsafe", tmp_path / "missing")
    else:
        _fifo(selected / "unsafe")

    with pytest.raises(VerificationError):
        assemble_selected_outputs(
            outputs, workspace, (OutputSelector("selected", "directory"),)
        )


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_unselected_unsafe_branch_is_not_inspected(
    roots: tuple[Path, Path], tmp_path: Path, kind: str
) -> None:
    outputs, workspace = roots
    _write(outputs, "chosen", b"safe")
    unselected = outputs / "unselected"
    unselected.mkdir()
    if kind == "symlink":
        _symlink(unselected / "unsafe", tmp_path / "missing")
    else:
        _fifo(unselected / "unsafe")

    result = assemble_selected_outputs(
        outputs, workspace, (OutputSelector("chosen", "file"),)
    )

    assert result.directories == ()
    assert [entry.path for entry in result.inventory] == ["chosen"]
    assert (workspace / "chosen").read_bytes() == b"safe"
    assert not (workspace / "unselected").exists()


@pytest.mark.parametrize("which", ["outputs", "workspace"])
@pytest.mark.parametrize("position", ["root", "ancestor"])
def test_symlink_directory_paths_are_rejected(
    roots: tuple[Path, Path], tmp_path: Path, which: str, position: str
) -> None:
    outputs, workspace = roots
    _write(outputs, "file", b"data")
    actual = outputs if which == "outputs" else workspace
    if position == "root":
        link = tmp_path / "link"
        _symlink(link, actual, directory=True)
        supplied = link
    else:
        link = tmp_path / "linked-parent"
        _symlink(link, tmp_path, directory=True)
        supplied = link / actual.name

    if which == "outputs":
        outputs = supplied
    else:
        workspace = supplied
    with pytest.raises(VerificationError):
        assemble_selected_outputs(outputs, workspace, (OutputSelector("file", "file"),))


@pytest.mark.parametrize("which", ["outputs", "workspace"])
@pytest.mark.parametrize("invalid", ["", "bad\x00path", "missing/../path"])
def test_invalid_root_arguments(
    roots: tuple[Path, Path], which: str, invalid: str
) -> None:
    outputs, workspace = roots
    _write(outputs, "file", b"data")

    source: str | Path = invalid if which == "outputs" else outputs
    destination: str | Path = invalid if which == "workspace" else workspace

    with pytest.raises(StorageValidationError):
        assemble_selected_outputs(
            source, destination, (OutputSelector("file", "file"),)
        )


@pytest.mark.parametrize("relationship", ["same", "workspace-child", "outputs-child"])
def test_overlapping_roots_are_rejected(
    roots: tuple[Path, Path], relationship: str
) -> None:
    outputs, workspace = roots
    if relationship == "same":
        workspace = outputs
    elif relationship == "workspace-child":
        workspace = outputs / "child"
        workspace.mkdir()
    else:
        outputs = workspace / "child"
        outputs.mkdir()

    _write(outputs, "file", b"data")

    with pytest.raises(StorageValidationError, match="overlap"):
        assemble_selected_outputs(outputs, workspace, (OutputSelector("file", "file"),))


@pytest.mark.parametrize("kind", ["file", "dangling"])
def test_nonempty_workspace_is_rejected(
    roots: tuple[Path, Path], tmp_path: Path, kind: str
) -> None:
    outputs, workspace = roots
    _write(outputs, "file", b"data")
    if kind == "file":
        (workspace / "existing").write_bytes(b"existing")
    else:
        _symlink(workspace / "existing", tmp_path / "missing")

    with pytest.raises(StorageValidationError, match="empty"):
        assemble_selected_outputs(outputs, workspace, (OutputSelector("file", "file"),))


def test_copy_failure_retains_workspace_and_source(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    outputs, workspace = roots
    _write(outputs, "first", b"first")
    _write(outputs, "second", b"second")
    before = _snapshot(outputs)
    original = assembly._copy_regular_file
    failure = PermissionError("simulated copy failure")
    calls: list[str] = []

    def fail_second(source: Path, destination: Path, relative: str) -> None:
        calls.append(relative)
        if len(calls) == 2:
            raise failure
        original(source, destination, relative)

    monkeypatch.setattr(assembly, "_copy_regular_file", fail_second)
    with pytest.raises(PermissionError) as error:
        assemble_selected_outputs(
            outputs,
            workspace,
            (OutputSelector("second", "file"), OutputSelector("first", "file")),
        )

    assert error.value is failure
    assert calls == ["first", "second"]
    assert workspace.is_dir()
    assert (workspace / "first").read_bytes() == b"first"
    assert not (workspace / "second").exists()
    assert _snapshot(outputs) == before


def test_copy_regular_file_does_not_overwrite(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.write_bytes(b"source")
    destination.write_bytes(b"existing")

    with pytest.raises(FileExistsError):
        _copy_regular_file(source, destination, "source")

    assert source.read_bytes() == b"source"
    assert destination.read_bytes() == b"existing"
