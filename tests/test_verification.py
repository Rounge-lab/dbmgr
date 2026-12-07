import hashlib
import json
import os
from pathlib import Path
from typing import cast

import pytest

from dbmgr.storage import StorageValidationError, create_stage
from dbmgr.verification import (
    VerificationError,
    inventory_directory,
    load_stage_metadata,
)

SOURCE_BYTES = b"small source fixture\n"


def definition() -> dict[str, object]:
    return {
        "name": "source",
        "version": "1",
        "downloads": [
            {
                "path": "data/source.txt",
                "url": "https://example.org/source.txt",
                "sha256": hashlib.sha256(SOURCE_BYTES).hexdigest(),
            }
        ],
    }


def make_stage(tmp_path: Path) -> Path:
    return create_stage(definition(), tmp_path.resolve() / "root").path


def write_file(stage: Path, relative: str, contents: bytes) -> None:
    path = stage / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(contents)


def rewrite_metadata(
    stage: Path,
    changes: dict[str, object],
    *,
    remove: tuple[str, ...] = (),
) -> None:
    path = stage / "stage.json"
    metadata = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
    metadata.update(changes)
    for field in remove:
        del metadata[field]
    path.write_text(json.dumps(metadata), encoding="utf-8")


def make_symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"symlink creation unavailable: {error}")


def snapshot(stage: Path) -> tuple[list[str], dict[str, bytes]]:
    entries = sorted(path.relative_to(stage).as_posix() for path in stage.rglob("*"))
    contents = {
        path.relative_to(stage).as_posix(): path.read_bytes()
        for path in stage.rglob("*")
        if path.is_file()
    }
    return entries, contents


def test_load_stage_metadata(tmp_path: Path) -> None:
    stage = make_stage(tmp_path)

    metadata = load_stage_metadata(stage)

    assert metadata == {
        "schema_version": 2,
        "declaration": definition(),
        "install_root": str(tmp_path.resolve() / "root"),
    }


@pytest.mark.parametrize("directory", ["inputs", "outputs", "scratch"])
def test_load_stage_metadata_does_not_recreate_missing_directory(
    tmp_path: Path, directory: str
) -> None:
    stage = make_stage(tmp_path)
    missing = stage / directory
    missing.rmdir()

    metadata = load_stage_metadata(stage)

    assert metadata["declaration"] == definition()
    assert not missing.exists()


@pytest.mark.parametrize(
    ("changes", "remove"),
    [
        ({}, ("schema_version",)),
        ({}, ("declaration",)),
        ({}, ("install_root",)),
        ({"unknown": "value"}, ()),
        ({"schema_version": True}, ()),
        ({"schema_version": 1}, ()),
        ({"schema_version": 3}, ()),
        ({"declaration": {}}, ()),
        ({"declaration": {"name": "source", "version": "1", "downloads": []}}, ()),
        ({"install_root": "relative"}, ()),
        ({"install_root": ""}, ()),
        ({"install_root": "/invalid\0root"}, ()),
        ({"artifact_id": "sha256:" + "0" * 64}, ()),
        ({"specification": {}}, ()),
        ({"acquisition": {"files": []}}, ()),
    ],
)
def test_invalid_metadata(
    tmp_path: Path, changes: dict[str, object], remove: tuple[str, ...]
) -> None:
    stage = make_stage(tmp_path)
    rewrite_metadata(stage, changes, remove=remove)

    with pytest.raises(StorageValidationError, match="stage.json"):
        load_stage_metadata(stage)


def test_legacy_stage_reports_unsupported_format(tmp_path: Path) -> None:
    stage = make_stage(tmp_path)
    metadata = {
        "schema_version": 1,
        "artifact_id": "sha256:" + "0" * 64,
        "specification": {},
        "install_root": str(stage.parent.parent),
    }
    (stage / "stage.json").write_text(json.dumps(metadata), encoding="utf-8")

    with pytest.raises(StorageValidationError, match="unsupported stage format 1"):
        load_stage_metadata(stage)


@pytest.mark.parametrize(
    "text",
    [
        '{"schema_version": 2, "schema_version": 2}',
        '{"schema_version":',
    ],
)
def test_invalid_metadata_json(tmp_path: Path, text: str) -> None:
    stage = make_stage(tmp_path)
    (stage / "stage.json").write_text(text, encoding="utf-8")

    with pytest.raises(StorageValidationError, match="stage.json"):
        load_stage_metadata(stage)


@pytest.mark.parametrize("field", ["name", "version"])
def test_declaration_must_match_generated_stage_name(
    tmp_path: Path, field: str
) -> None:
    stage = make_stage(tmp_path)
    changed = definition()
    changed[field] = "different"
    rewrite_metadata(stage, {"declaration": changed})

    with pytest.raises(StorageValidationError, match="stage.json"):
        load_stage_metadata(stage)


def test_missing_stage_preserves_file_not_found(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_stage_metadata(tmp_path.resolve() / "missing")


def test_missing_metadata_preserves_file_not_found(tmp_path: Path) -> None:
    stage = make_stage(tmp_path)
    (stage / "stage.json").unlink()

    with pytest.raises(FileNotFoundError):
        load_stage_metadata(stage)


def test_symlink_stage_is_rejected(tmp_path: Path) -> None:
    stage = make_stage(tmp_path)
    link = tmp_path.resolve() / "stage-link"
    make_symlink(link, stage, directory=True)

    with pytest.raises(StorageValidationError):
        load_stage_metadata(link)


def test_symlink_stage_ancestor_is_rejected(tmp_path: Path) -> None:
    stage = make_stage(tmp_path)
    link = tmp_path.resolve() / "staging-link"
    make_symlink(link, stage.parent, directory=True)

    with pytest.raises(StorageValidationError):
        load_stage_metadata(link / stage.name)


def test_symlink_metadata_is_rejected(tmp_path: Path) -> None:
    stage = make_stage(tmp_path)
    metadata = stage / "stage.json"
    target = tmp_path.resolve() / "metadata.json"
    target.write_bytes(metadata.read_bytes())
    metadata.unlink()
    make_symlink(metadata, target)

    with pytest.raises(StorageValidationError):
        load_stage_metadata(stage)


def test_stage_metadata_loading_is_offline_and_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = make_stage(tmp_path)
    write_file(stage, "outputs/extra.txt", b"extra")
    before = snapshot(stage)

    def fail_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("metadata loading must not access the network")

    monkeypatch.setattr("socket.create_connection", fail_network)
    monkeypatch.setattr("urllib.request.urlopen", fail_network)

    load_stage_metadata(stage)

    assert snapshot(stage) == before


def test_directory_inventory_exact_contents_and_order(tmp_path: Path) -> None:
    root = tmp_path / "inventory"
    root.mkdir()
    files = {
        "z.txt": b"last",
        "data/b.txt": b"second",
        "data/a.txt": b"first",
        "data/empty.txt": b"",
        "dátá/file.txt": b"unicode",
    }
    for path, contents in files.items():
        write_file(root, path, contents)
    (root / "empty").mkdir()
    (root / "data/nested/empty").mkdir(parents=True)

    result = inventory_directory(root)

    assert result.directories == (
        "data",
        "data/nested",
        "data/nested/empty",
        "dátá",
        "empty",
    )
    assert [(entry.path, entry.size, entry.sha256) for entry in result.inventory] == [
        (path, len(contents), hashlib.sha256(contents).hexdigest())
        for path, contents in sorted(files.items())
    ]
    assert "." not in result.directories


def test_directory_inventory_empty_root(tmp_path: Path) -> None:
    result = inventory_directory(tmp_path)

    assert result.directories == ()
    assert result.inventory == ()


def test_directory_inventory_metadata_policy(tmp_path: Path) -> None:
    for name in ("stage.json", "manifest.json", "receipt.json"):
        write_file(tmp_path, name, name.encode("utf-8"))
    write_file(tmp_path, "data/manifest.json", b"nested")

    result = inventory_directory(tmp_path)
    assert [entry.path for entry in result.inventory] == [
        "data/manifest.json",
        "manifest.json",
        "receipt.json",
        "stage.json",
    ]

    result = inventory_directory(
        tmp_path,
        excluded_root_names=frozenset({"manifest.json"}),
    )
    assert [entry.path for entry in result.inventory] == [
        "data/manifest.json",
        "receipt.json",
        "stage.json",
    ]

    with pytest.raises(VerificationError, match="receipt.json: reserved"):
        inventory_directory(
            tmp_path,
            reserved_root_names=frozenset({"receipt.json"}),
        )

    result = inventory_directory(
        tmp_path,
        excluded_root_names=frozenset({"receipt.json"}),
        reserved_root_names=frozenset({"receipt.json"}),
    )
    assert "receipt.json" not in [entry.path for entry in result.inventory]


@pytest.mark.parametrize(
    "kind", ["directory", "file-link", "directory-link", "dangling"]
)
def test_directory_inventory_excluded_metadata_must_be_regular(
    tmp_path: Path, kind: str
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    metadata = root / "manifest.json"
    target = tmp_path / "target"
    if kind == "directory":
        metadata.mkdir()
    else:
        if kind == "file-link":
            target.write_bytes(b"target")
        elif kind == "directory-link":
            target.mkdir()
        make_symlink(metadata, target, directory=kind == "directory-link")

    with pytest.raises(VerificationError, match="excluded metadata must be a regular"):
        inventory_directory(
            root,
            excluded_root_names=frozenset({"manifest.json"}),
        )


@pytest.mark.parametrize("name", ["", "../manifest.json", "data/manifest.json"])
@pytest.mark.parametrize("policy", ["excluded", "reserved"])
def test_directory_inventory_rejects_invalid_metadata_names(
    tmp_path: Path, name: str, policy: str
) -> None:
    kwargs = (
        {"excluded_root_names": frozenset({name})}
        if policy == "excluded"
        else {"reserved_root_names": frozenset({name})}
    )

    with pytest.raises(VerificationError, match="metadata name"):
        inventory_directory(tmp_path, **kwargs)


@pytest.mark.parametrize("kind", ["file", "directory", "dangling"])
def test_directory_inventory_rejects_tree_symlinks(tmp_path: Path, kind: str) -> None:
    root = tmp_path / "root"
    root.mkdir()
    target = tmp_path / "target"
    if kind == "file":
        target.write_bytes(b"target")
    elif kind == "directory":
        target.mkdir()
    make_symlink(root / "link", target, directory=kind == "directory")

    with pytest.raises(VerificationError, match="unsafe output entry"):
        inventory_directory(root)


def test_directory_inventory_rejects_symlink_root(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    link = tmp_path / "link"
    make_symlink(link, root, directory=True)

    with pytest.raises(VerificationError, match="nonsymlink directory"):
        inventory_directory(link)


def test_directory_inventory_rejects_symlink_ancestor(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "child").mkdir()
    link = tmp_path / "link"
    make_symlink(link, root, directory=True)

    with pytest.raises(VerificationError, match="nonsymlink directory"):
        inventory_directory(link / "child")


def test_directory_inventory_rejects_fifo(tmp_path: Path) -> None:
    mkfifo = getattr(os, "mkfifo", None)
    if mkfifo is None:
        pytest.skip("FIFO creation is unavailable")
    mkfifo(tmp_path / "fifo")

    with pytest.raises(VerificationError, match="unsafe output entry"):
        inventory_directory(tmp_path)


def test_directory_inventory_missing_root_propagates(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        inventory_directory(tmp_path / "missing")


def test_directory_inventory_rejects_file_root(tmp_path: Path) -> None:
    root = tmp_path / "file"
    root.write_bytes(b"file")

    with pytest.raises(VerificationError, match="nonsymlink directory"):
        inventory_directory(root)


@pytest.mark.parametrize("root", ["", "invalid\0root", "missing/../root"])
def test_directory_inventory_rejects_invalid_roots_without_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root: str
) -> None:
    monkeypatch.chdir(tmp_path)

    with pytest.raises(VerificationError):
        inventory_directory(root)

    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="backslashes are separators on Windows")
def test_directory_inventory_rejects_literal_backslash(tmp_path: Path) -> None:
    (tmp_path / "invalid\\name").write_bytes(b"file")

    with pytest.raises(VerificationError):
        inventory_directory(tmp_path)


@pytest.mark.skipif(os.name == "nt", reason="bytes paths are unavailable on Windows")
def test_directory_inventory_rejects_undecodable_filename(tmp_path: Path) -> None:
    filename = os.fsencode(tmp_path) + b"/invalid-\xff"
    with open(filename, "wb") as stream:
        stream.write(b"file")

    with pytest.raises(VerificationError, match="cannot be represented as UTF-8"):
        inventory_directory(tmp_path)


def test_directory_inventory_is_offline_and_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_file(tmp_path, "data/file.txt", b"data")
    (tmp_path / "data/empty").mkdir()
    before = snapshot(tmp_path)

    def fail_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("inventory must not access the network")

    monkeypatch.setattr("socket.create_connection", fail_network)
    monkeypatch.setattr("urllib.request.urlopen", fail_network)

    inventory_directory(tmp_path)

    assert snapshot(tmp_path) == before


def test_directory_inventory_permission_error_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_file(tmp_path, "file.txt", b"data")

    def fail_open(*args: object, **kwargs: object) -> int:
        raise PermissionError("simulated permission failure")

    monkeypatch.setattr("dbmgr.verification.os.open", fail_open)
    with pytest.raises(PermissionError, match="simulated permission failure"):
        inventory_directory(tmp_path)
