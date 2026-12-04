import hashlib
import json
import os
from pathlib import Path
from typing import cast

import pytest

from dbmgr.identity import artifact_id
from dbmgr.storage import StorageValidationError, create_stage
from dbmgr.verification import VerificationError, inventory_directory, verify_stage

SOURCE_BYTES = b"small source fixture\n"


def source_specification(origin: str = "upstream") -> dict[str, object]:
    return {
        "schema_version": 1,
        "kind": "source",
        "name": "source",
        "release": "1",
        "files": [
            {
                "path": "data/source.txt",
                "sha256": hashlib.sha256(SOURCE_BYTES).hexdigest(),
                "checksum_origin": origin,
            }
        ],
        "outputs": {
            "tool_path": {"path": "data", "type": "directory"},
            "required": [{"path": "data/source.txt", "type": "file"}],
        },
    }


def index_specification(source_id: str) -> dict[str, object]:
    return {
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


def make_stage(
    tmp_path: Path,
    specification: dict[str, object],
    source: dict[str, object] | None = None,
) -> Path:
    selected_id = artifact_id(specification)
    artifacts: dict[str, object] = {
        selected_id: {"specification": specification},
    }
    if source is not None:
        artifacts[artifact_id(source)] = {"specification": source}
    lockfile: dict[str, object] = {
        "schema_version": 1,
        "artifacts": artifacts,
        "requirements": {"selected": {"acceptable": [selected_id]}},
    }
    return create_stage(lockfile, selected_id, tmp_path.resolve() / "root").path


def write_file(stage: Path, relative: str, contents: bytes) -> None:
    path = stage / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(contents)


def rewrite_metadata(
    stage: Path,
    changes: dict[str, object],
    *,
    remove: tuple[str, ...] = (),
    recalculate_id: bool = False,
) -> None:
    path = stage / "stage.json"
    metadata = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
    metadata.update(changes)
    for field in remove:
        del metadata[field]
    if recalculate_id:
        metadata["artifact_id"] = artifact_id(metadata["specification"])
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


@pytest.mark.parametrize("origin", ["upstream", "local"])
def test_verify_source(tmp_path: Path, origin: str) -> None:
    specification = source_specification(origin)
    stage = make_stage(tmp_path, specification)
    write_file(stage, "data/source.txt", SOURCE_BYTES)

    result = verify_stage(stage)

    assert result.artifact_id == artifact_id(specification)
    assert result.path == stage
    assert result.path.is_absolute()
    assert [entry.path for entry in result.inventory] == ["data/source.txt"]


@pytest.mark.parametrize("prefix_type", ["absent", "file", "directory"])
def test_verify_index_prefix(tmp_path: Path, prefix_type: str) -> None:
    source = source_specification()
    specification = index_specification(artifact_id(source))
    stage = make_stage(tmp_path, specification, source)
    write_file(stage, "data/index.lookup", b"lookup")
    write_file(stage, "data/index.data", b"data")
    if prefix_type == "file":
        write_file(stage, "data/index", b"prefix")
    elif prefix_type == "directory":
        (stage / "data/index").mkdir()

    result = verify_stage(stage)

    assert result.artifact_id == artifact_id(specification)
    paths = [entry.path for entry in result.inventory]
    assert "data/index.lookup" in paths
    assert "data/index.data" in paths
    assert ("data/index" in paths) == (prefix_type == "file")


def test_required_empty_directory(tmp_path: Path) -> None:
    source = source_specification()
    specification = index_specification(artifact_id(source))
    outputs = cast(dict[str, object], specification["outputs"])
    required = cast(list[dict[str, object]], outputs["required"])
    required.append({"path": "data/empty", "type": "directory"})
    stage = make_stage(tmp_path, specification, source)
    write_file(stage, "data/index.lookup", b"lookup")
    write_file(stage, "data/index.data", b"data")
    (stage / "data/empty").mkdir()

    result = verify_stage(stage)

    assert [entry.path for entry in result.inventory] == [
        "data/index.data",
        "data/index.lookup",
    ]


def test_inventory_and_digest_are_canonical(tmp_path: Path) -> None:
    specification = source_specification()
    stage = make_stage(tmp_path, specification)
    files = {
        "data/source.txt": SOURCE_BYTES,
        "data/empty.txt": b"",
        "data/stage.json": b"nested stage",
        "data/manifest.json": b"nested manifest",
        "data/receipt.json": b"nested receipt",
        "data/\u00e9.txt": b"unicode",
    }
    for path, contents in files.items():
        write_file(stage, path, contents)

    result = verify_stage(stage)

    expected = [
        {
            "path": path,
            "size": len(contents),
            "sha256": hashlib.sha256(contents).hexdigest(),
        }
        for path, contents in sorted(files.items())
    ]
    actual = [
        {"path": entry.path, "size": entry.size, "sha256": entry.sha256}
        for entry in result.inventory
    ]
    assert actual == expected
    assert [entry.path for entry in result.inventory] == sorted(files)
    assert "stage.json" not in [entry.path for entry in result.inventory]
    serialized = json.dumps(
        expected,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    assert result.content_digest == f"sha256:{hashlib.sha256(serialized).hexdigest()}"


def test_missing_required_file(tmp_path: Path) -> None:
    stage = make_stage(tmp_path, source_specification())
    (stage / "data").mkdir()

    with pytest.raises(VerificationError, match="data/source.txt"):
        verify_stage(stage)


def test_missing_required_directory(tmp_path: Path) -> None:
    source = source_specification()
    specification = index_specification(artifact_id(source))
    outputs = cast(dict[str, object], specification["outputs"])
    required = cast(list[dict[str, object]], outputs["required"])
    required.append({"path": "data/missing", "type": "directory"})
    stage = make_stage(tmp_path, specification, source)
    write_file(stage, "data/index.lookup", b"lookup")
    write_file(stage, "data/index.data", b"data")

    with pytest.raises(VerificationError, match="data/missing"):
        verify_stage(stage)


def test_missing_tool_path(tmp_path: Path) -> None:
    specification = source_specification()
    outputs = cast(dict[str, object], specification["outputs"])
    outputs["tool_path"] = {"path": "data/missing", "type": "file"}
    stage = make_stage(tmp_path, specification)
    write_file(stage, "data/source.txt", SOURCE_BYTES)

    with pytest.raises(VerificationError, match="data/missing"):
        verify_stage(stage)


@pytest.mark.parametrize("declared_type", ["file", "directory"])
def test_wrong_required_path_type(tmp_path: Path, declared_type: str) -> None:
    source = source_specification()
    specification = index_specification(artifact_id(source))
    outputs = cast(dict[str, object], specification["outputs"])
    required = cast(list[dict[str, object]], outputs["required"])
    required.append({"path": "data/wrong", "type": declared_type})
    stage = make_stage(tmp_path, specification, source)
    write_file(stage, "data/index.lookup", b"lookup")
    write_file(stage, "data/index.data", b"data")
    if declared_type == "file":
        (stage / "data/wrong").mkdir()
    else:
        write_file(stage, "data/wrong", b"file")

    with pytest.raises(VerificationError, match=f"expected {declared_type}"):
        verify_stage(stage)


def test_missing_prefix_parent(tmp_path: Path) -> None:
    source = source_specification()
    specification = index_specification(artifact_id(source))
    outputs = cast(dict[str, object], specification["outputs"])
    outputs["tool_path"] = {"path": "missing/index", "type": "prefix"}
    stage = make_stage(tmp_path, specification, source)
    write_file(stage, "data/index.lookup", b"lookup")
    write_file(stage, "data/index.data", b"data")

    with pytest.raises(VerificationError, match="missing/index"):
        verify_stage(stage)


def test_source_missing_from_inventory(tmp_path: Path) -> None:
    specification = source_specification()
    outputs = cast(dict[str, object], specification["outputs"])
    outputs["required"] = [{"path": "data", "type": "directory"}]
    stage = make_stage(tmp_path, specification)
    (stage / "data").mkdir()

    with pytest.raises(
        VerificationError, match="source file is missing from inventory"
    ):
        verify_stage(stage)


def test_source_checksum_mismatch(tmp_path: Path) -> None:
    stage = make_stage(tmp_path, source_specification())
    actual_bytes = b"wrong"
    write_file(stage, "data/source.txt", actual_bytes)

    with pytest.raises(VerificationError) as error:
        verify_stage(stage)

    message = str(error.value)
    assert "data/source.txt" in message
    assert hashlib.sha256(SOURCE_BYTES).hexdigest() in message
    assert hashlib.sha256(actual_bytes).hexdigest() in message


@pytest.mark.parametrize("name", ["manifest.json", "receipt.json"])
def test_existing_root_metadata_is_rejected(tmp_path: Path, name: str) -> None:
    stage = make_stage(tmp_path, source_specification())
    write_file(stage, "data/source.txt", SOURCE_BYTES)
    write_file(stage, name, b"metadata")

    with pytest.raises(VerificationError, match=name):
        verify_stage(stage)


@pytest.mark.parametrize(
    ("changes", "remove"),
    [
        ({}, ("schema_version",)),
        ({}, ("artifact_id",)),
        ({}, ("specification",)),
        ({}, ("install_root",)),
        ({"unknown": "value"}, ()),
        ({"schema_version": True}, ()),
        ({"schema_version": 2}, ()),
        ({"artifact_id": "invalid"}, ()),
        ({"artifact_id": "sha256:" + "0" * 64}, ()),
        ({"specification": {}}, ()),
        ({"specification": {"kind": "unsupported"}}, ()),
        ({"install_root": "relative"}, ()),
        ({"install_root": ""}, ()),
        ({"install_root": "/invalid\0root"}, ()),
        ({"acquisition": {"files": []}}, ()),
    ],
)
def test_invalid_metadata(
    tmp_path: Path, changes: dict[str, object], remove: tuple[str, ...]
) -> None:
    stage = make_stage(tmp_path, source_specification())
    rewrite_metadata(stage, changes, remove=remove)

    with pytest.raises(StorageValidationError, match="stage.json"):
        verify_stage(stage)


def test_acquisition_on_index_is_rejected(tmp_path: Path) -> None:
    source = source_specification()
    stage = make_stage(tmp_path, index_specification(artifact_id(source)), source)
    rewrite_metadata(
        stage,
        {
            "acquisition": {
                "files": [
                    {"path": "data/source.txt", "urls": ["https://example.org/file"]}
                ]
            }
        },
    )

    with pytest.raises(StorageValidationError, match="stage.json"):
        verify_stage(stage)


@pytest.mark.parametrize(
    "text",
    [
        '{"schema_version": 1, "schema_version": 1}',
        '{"schema_version":',
    ],
)
def test_invalid_metadata_json(tmp_path: Path, text: str) -> None:
    stage = make_stage(tmp_path, source_specification())
    (stage / "stage.json").write_text(text, encoding="utf-8")

    with pytest.raises(StorageValidationError, match="stage.json"):
        verify_stage(stage)


@pytest.mark.parametrize("reserved", ["stage.json", "manifest.json", "receipt.json"])
@pytest.mark.parametrize("field", ["source", "required", "tool"])
def test_reserved_specification_paths(
    tmp_path: Path, reserved: str, field: str
) -> None:
    specification = source_specification()
    stage = make_stage(tmp_path, specification)
    outputs = cast(dict[str, object], specification["outputs"])
    if field == "source":
        files = cast(list[dict[str, object]], specification["files"])
        files[0]["path"] = f"{reserved}/source"
    elif field == "required":
        required = cast(list[dict[str, object]], outputs["required"])
        required[0]["path"] = f"{reserved}/output"
    else:
        tool_path = cast(dict[str, object], outputs["tool_path"])
        tool_path["path"] = f"{reserved}/tool"
    rewrite_metadata(stage, {"specification": specification}, recalculate_id=True)

    with pytest.raises(StorageValidationError, match="stage.json"):
        verify_stage(stage)


def test_missing_stage_preserves_file_not_found(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        verify_stage(tmp_path.resolve() / "missing")


def test_missing_metadata_preserves_file_not_found(tmp_path: Path) -> None:
    stage = make_stage(tmp_path, source_specification())
    (stage / "stage.json").unlink()

    with pytest.raises(FileNotFoundError):
        verify_stage(stage)


@pytest.mark.parametrize("kind", ["file", "directory", "dangling"])
def test_output_symlink_is_rejected(tmp_path: Path, kind: str) -> None:
    stage = make_stage(tmp_path, source_specification())
    write_file(stage, "data/source.txt", SOURCE_BYTES)
    target = tmp_path.resolve() / "target"
    if kind == "file":
        target.write_bytes(b"target")
    elif kind == "directory":
        target.mkdir()
    make_symlink(stage / "data/link", target, directory=kind == "directory")

    with pytest.raises(VerificationError):
        verify_stage(stage)


def test_symlink_stage_is_rejected(tmp_path: Path) -> None:
    stage = make_stage(tmp_path, source_specification())
    link = tmp_path.resolve() / "stage-link"
    make_symlink(link, stage, directory=True)

    with pytest.raises(StorageValidationError):
        verify_stage(link)


def test_symlink_stage_ancestor_is_rejected(tmp_path: Path) -> None:
    stage = make_stage(tmp_path, source_specification())
    link = tmp_path.resolve() / "staging-link"
    make_symlink(link, stage.parent, directory=True)

    with pytest.raises(StorageValidationError):
        verify_stage(link / stage.name)


def test_symlink_metadata_is_rejected(tmp_path: Path) -> None:
    stage = make_stage(tmp_path, source_specification())
    metadata = stage / "stage.json"
    target = tmp_path.resolve() / "metadata.json"
    target.write_bytes(metadata.read_bytes())
    metadata.unlink()
    make_symlink(metadata, target)

    with pytest.raises(StorageValidationError):
        verify_stage(stage)


def test_fifo_is_rejected(tmp_path: Path) -> None:
    mkfifo = getattr(os, "mkfifo", None)
    if mkfifo is None:
        pytest.skip("FIFO creation is unavailable")
    stage = make_stage(tmp_path, source_specification())
    write_file(stage, "data/source.txt", SOURCE_BYTES)
    mkfifo(stage / "data/fifo")

    with pytest.raises(VerificationError, match="unsafe output entry"):
        verify_stage(stage)


def test_permission_error_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = make_stage(tmp_path, source_specification())
    write_file(stage, "data/source.txt", SOURCE_BYTES)

    def fail_open(*args: object, **kwargs: object) -> int:
        raise PermissionError("simulated permission failure")

    monkeypatch.setattr("dbmgr.verification.os.open", fail_open)
    with pytest.raises(PermissionError, match="simulated permission failure"):
        verify_stage(stage)


def test_verification_is_offline_and_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = make_stage(tmp_path, source_specification())
    write_file(stage, "data/source.txt", SOURCE_BYTES)
    write_file(stage, "data/extra.txt", b"extra")
    (stage / "data/empty-directory").mkdir()
    before = snapshot(stage)

    def fail_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("verification must not access the network")

    monkeypatch.setattr("socket.create_connection", fail_network)
    monkeypatch.setattr("urllib.request.urlopen", fail_network)

    verify_stage(stage)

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
    assert [
        (entry.path, entry.size, entry.sha256) for entry in result.inventory
    ] == [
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


@pytest.mark.parametrize("kind", ["directory", "file-link", "directory-link", "dangling"])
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
def test_directory_inventory_rejects_tree_symlinks(
    tmp_path: Path, kind: str
) -> None:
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
