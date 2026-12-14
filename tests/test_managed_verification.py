import errno
import hashlib
import json
import shutil
from pathlib import Path
from typing import Any, cast

import pytest

import dbmgr.managed_verification as managed_verification
from dbmgr.cli import main
from dbmgr.managed_verification import (
    inspect_managed_location,
    verify_managed_artifact,
)
from dbmgr.publication import publish_stage
from dbmgr.storage import StorageValidationError, artifact_directory, create_stage
from dbmgr.verification import VerificationError

CONTENTS = b"source fixture\n"


@pytest.fixture
def published_source(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "root"
    declaration: dict[str, object] = {
        "name": "source",
        "version": "1",
        "downloads": [
            {
                "path": "input.txt",
                "url": "https://example.org/input.txt",
                "sha256": hashlib.sha256(CONTENTS).hexdigest(),
            }
        ],
    }
    stage = create_stage(declaration, root).path
    (stage / "outputs/data/empty").mkdir(parents=True, exist_ok=True)
    (stage / "outputs/data/result.txt").write_bytes(CONTENTS)
    (stage / "outputs/data/manifest.json").write_bytes(b"nested metadata name")
    result = publish_stage(stage, directories=("data",))
    return root, result.path


def test_verify_published_source(published_source: tuple[Path, Path]) -> None:
    root, path = published_source

    result = verify_managed_artifact(root, "source", "1")

    assert result.name == "source"
    assert result.version == "1"
    assert result.path == path
    assert result.path.is_absolute()
    assert result.verification_level == "full"
    assert result.directories == ("data", "data/empty")
    assert [entry.path for entry in result.inventory] == [
        "data/manifest.json",
        "data/result.txt",
    ]
    manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
    assert result.manifest == manifest


@pytest.mark.parametrize("name", ["stage.json", "receipt.json"])
def test_reserved_metadata_is_rejected(
    published_source: tuple[Path, Path], name: str
) -> None:
    root, path = published_source
    (path / name).write_text("unexpected metadata", encoding="utf-8")

    with pytest.raises(VerificationError):
        verify_managed_artifact(root, "source", "1")


def test_relocated_artifact_is_read_only_and_offline(
    tmp_path: Path,
    published_source: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, original = published_source
    root = tmp_path / "relocated"
    destination = artifact_directory(root, "source", "1")
    destination.parent.mkdir(parents=True)
    shutil.copytree(original, destination)

    def fail_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("verification must not use the network")

    monkeypatch.setattr("socket.create_connection", fail_network)
    monkeypatch.setattr("urllib.request.urlopen", fail_network)
    before = {
        path.relative_to(root): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }

    result = verify_managed_artifact(root, "source", "1")

    after = {
        path.relative_to(root): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }
    assert result.path == destination
    assert before == after
    assert not (root / ".locks").exists()
    assert not (root / ".staging").exists()


def test_invalid_location(published_source: tuple[Path, Path]) -> None:
    root, _ = published_source
    with pytest.raises(StorageValidationError):
        verify_managed_artifact(root, "../escape", "1")
    with pytest.raises(StorageValidationError):
        verify_managed_artifact(root, "source", "../escape")
    with pytest.raises(StorageValidationError):
        verify_managed_artifact(root / ".." / "root", "source", "1")


def test_absent_installation_does_not_create_root(tmp_path: Path) -> None:
    root = tmp_path / "missing"

    assert inspect_managed_location(root, "source", "1") is None
    with pytest.raises(FileNotFoundError):
        verify_managed_artifact(root, "source", "1")
    assert not root.exists()


def test_existing_installation_without_manifest_is_not_absent(tmp_path: Path) -> None:
    root = tmp_path / "root"
    destination = root / "source" / "1"
    destination.mkdir(parents=True)

    assert inspect_managed_location(root, "source", "1") == destination
    with pytest.raises(VerificationError):
        verify_managed_artifact(root, "source", "1")
    assert not (root / ".locks").exists()
    assert not (root / ".staging").exists()


@pytest.mark.parametrize(
    "failure",
    [
        "missing",
        "malformed",
        "duplicate_keys",
        "old_schema",
        "checksum",
        "size",
        "name",
        "version",
    ],
)
def test_invalid_manifest(published_source: tuple[Path, Path], failure: str) -> None:
    root, path = published_source
    manifest_path = path / "manifest.json"
    if failure == "missing":
        manifest_path.unlink()
    elif failure == "malformed":
        manifest_path.write_text("{", encoding="utf-8")
    elif failure == "duplicate_keys":
        manifest_path.write_text(
            '{"schema_version":2,"schema_version":2}', encoding="utf-8"
        )
    elif failure == "old_schema":
        manifest_path.write_text('{"schema_version":1}', encoding="utf-8")
    else:
        manifest = cast(
            dict[str, object], json.loads(manifest_path.read_text(encoding="utf-8"))
        )
        if failure in {"checksum", "size"}:
            inventory = cast(list[dict[str, object]], manifest["inventory"])
            if failure == "checksum":
                inventory[0]["sha256"] = "g" * 64
            else:
                inventory[0]["size"] = -1
        else:
            declaration = cast(dict[str, object], manifest["declaration"])
            if failure == "name":
                declaration["name"] = "other"
            else:
                declaration["version"] = "2"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    if failure == "old_schema":
        with pytest.raises(VerificationError, match="unsupported manifest format 1"):
            verify_managed_artifact(root, "source", "1")
    else:
        with pytest.raises(VerificationError):
            verify_managed_artifact(root, "source", "1")


@pytest.mark.parametrize("failure", ["changed", "missing", "extra"])
def test_invalid_output(published_source: tuple[Path, Path], failure: str) -> None:
    root, path = published_source
    output = path / "data/result.txt"
    if failure == "changed":
        output.write_bytes(b"incorrect")
    elif failure == "missing":
        output.unlink()
    else:
        (path / "data/extra").write_bytes(b"extra")

    with pytest.raises(VerificationError):
        verify_managed_artifact(root, "source", "1")


@pytest.mark.parametrize("failure", ["missing", "extra"])
def test_invalid_directory_inventory(
    published_source: tuple[Path, Path], failure: str
) -> None:
    root, path = published_source
    if failure == "missing":
        (path / "data/empty").rmdir()
    else:
        (path / "data/unexpected").mkdir()

    with pytest.raises(VerificationError):
        verify_managed_artifact(root, "source", "1")


def test_same_size_corruption_is_detected(
    published_source: tuple[Path, Path],
) -> None:
    root, path = published_source
    output = path / "data/result.txt"
    output.write_bytes(b"x" * len(CONTENTS))

    assert output.stat().st_size == len(CONTENTS)
    with pytest.raises(VerificationError):
        verify_managed_artifact(root, "source", "1")


def _make_symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except NotImplementedError as error:
        pytest.skip(f"symlink creation unavailable: {error}")
    except OSError as error:
        if (
            error.errno
            in {
                errno.EACCES,
                errno.EPERM,
                errno.ENOSYS,
                errno.ENOTSUP,
            }
            or getattr(error, "winerror", None) == 1314
        ):
            pytest.skip(f"symlink creation unavailable: {error}")
        raise


@pytest.mark.parametrize("kind", ["artifact", "manifest", "output"])
def test_symlinks_are_rejected(
    tmp_path: Path, published_source: tuple[Path, Path], kind: str
) -> None:
    root, path = published_source
    if kind == "artifact":
        link = path
        target = tmp_path / "artifact-target"
    elif kind == "manifest":
        link = path / "manifest.json"
        target = tmp_path / "manifest-target"
    else:
        link = path / "data/result.txt"
        target = tmp_path / "output-target"

    link.rename(target)
    _make_symlink(link, target, directory=kind == "artifact")

    with pytest.raises(VerificationError):
        verify_managed_artifact(root, "source", "1")


def test_manifest_is_parsed_once(
    published_source: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, path = published_source
    parsed_paths: list[Path] = []
    original = managed_verification._parse_document

    def record_parse(*args: Any, **kwargs: Any) -> Any:
        parsed_path = args[0] if args else kwargs["path"]
        parsed_paths.append(Path(parsed_path))
        return original(*args, **kwargs)

    monkeypatch.setattr(managed_verification, "_parse_document", record_parse)

    verify_managed_artifact(root, "source", "1")

    assert parsed_paths == [path / "manifest.json"]


def test_resolve_cli(
    published_source: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, path = published_source
    arguments = [
        "resolve",
        "--root",
        str(root),
        "--name",
        "source",
        "--version",
        "1",
    ]

    assert main(arguments) == 0
    captured = capsys.readouterr()
    assert captured.out == f"{path}\n"
    assert captured.err == ""

    assert main([*arguments, "--json"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload == {
        "schema_version": 1,
        "name": "source",
        "version": "1",
        "location": str(path),
        "path": str(path),
        "verification_level": "full",
    }
    assert (
        captured.out
        == json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
    )
    assert captured.err == ""
