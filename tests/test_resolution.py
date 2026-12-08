import hashlib
import json
import shutil
import socket
import urllib.request
from pathlib import Path

import pytest

from dbmgr import Resolver
from dbmgr.cli import main
from dbmgr.publication import publish_stage
from dbmgr.resolution import ResolutionNotFoundError, ResolutionValidationError
from dbmgr.storage import artifact_directory, create_stage
from dbmgr.verification import VerificationError

CONTENTS = b"published fixture\n"
NAME = "fixture-source"


def declaration(version: str) -> dict[str, object]:
    return {
        "name": NAME,
        "version": version,
        "downloads": [
            {
                "path": "input.txt",
                "url": "https://example.org/input.txt",
                "sha256": hashlib.sha256(b"input").hexdigest(),
            }
        ],
    }


def install_artifact(root: Path, version: str, contents: bytes = CONTENTS) -> Path:
    stage = create_stage(declaration(version), root).path
    outputs = stage / "outputs"
    (outputs / "data" / "empty").mkdir(parents=True, exist_ok=True)
    (outputs / "data" / "result.txt").write_bytes(contents)
    (outputs / "other.txt").write_bytes(b"other")
    return publish_stage(stage, files=("other.txt",), directories=("data",)).path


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


def test_result_for_artifact_directory(tmp_path: Path) -> None:
    root = tmp_path / "root"
    published = install_artifact(root, "1.1")

    result = Resolver(root).resolve(NAME, ["1.1"])

    assert result.name == NAME
    assert result.version == "1.1"
    assert result.location == published
    assert result.path == published
    assert result.path.is_absolute()
    assert result.verification_level == "full"


@pytest.mark.parametrize("relative", ["data", "data/empty", "data/result.txt"])
def test_resolves_published_file_or_directory(tmp_path: Path, relative: str) -> None:
    root = tmp_path / "root"
    published = install_artifact(root, "1.1")

    result = Resolver(root).resolve(NAME, ["1.1"], path=relative)

    assert result.location == published
    assert result.path == published.joinpath(*relative.split("/"))
    assert result.path.exists()


def test_versions_are_tried_in_supplied_order(tmp_path: Path) -> None:
    root = tmp_path / "root"
    first = install_artifact(root, "1.1")
    second = install_artifact(root, "1.0")

    preferred = Resolver(root).resolve(NAME, ["1.1", "1.0"])
    reversed_preference = Resolver(root).resolve(NAME, ["1.0", "1.1"])

    assert preferred.version == "1.1"
    assert preferred.location == first
    assert reversed_preference.version == "1.0"
    assert reversed_preference.location == second


def test_versions_are_not_sorted(tmp_path: Path) -> None:
    root = tmp_path / "root"
    preferred = install_artifact(root, "2")
    install_artifact(root, "10")

    result = Resolver(root).resolve(NAME, ["2", "10"])

    assert result.version == "2"
    assert result.location == preferred


def test_missing_preferred_version_falls_back(tmp_path: Path) -> None:
    root = tmp_path / "root"
    fallback = install_artifact(root, "1.0")

    result = Resolver(root).resolve(NAME, ["1.1", "1.0"])

    assert result.version == "1.0"
    assert result.location == fallback


def test_all_versions_absent_without_creating_root(tmp_path: Path) -> None:
    root = tmp_path / "missing"

    with pytest.raises(ResolutionNotFoundError):
        Resolver(root).resolve(NAME, ["1.1", "1.0"])

    assert not root.exists()


@pytest.mark.parametrize(
    "damage",
    [
        "missing-manifest",
        "malformed-manifest",
        "duplicate-keys",
        "old-schema",
        "missing-file",
        "changed-file",
        "extra-file",
        "missing-directory",
        "extra-directory",
        "wrong-name",
        "wrong-version",
        "symlink-manifest",
        "symlink-output",
        "symlink-artifact",
    ],
)
def test_present_invalid_preferred_version_fails_without_fallback(
    tmp_path: Path, damage: str
) -> None:
    root = tmp_path / "root"
    preferred = install_artifact(root, "1.1")
    fallback = install_artifact(root, "1.0")
    manifest = preferred / "manifest.json"
    output = preferred / "data" / "result.txt"

    if damage == "missing-manifest":
        manifest.unlink()
    elif damage == "malformed-manifest":
        manifest.write_text("{", encoding="utf-8")
    elif damage == "duplicate-keys":
        manifest.write_text('{"schema_version":2,"schema_version":2}', encoding="utf-8")
    elif damage == "old-schema":
        manifest.write_text('{"schema_version":1}', encoding="utf-8")
    elif damage == "missing-file":
        output.unlink()
    elif damage == "changed-file":
        output.write_bytes(b"x" * len(CONTENTS))
    elif damage == "extra-file":
        (preferred / "data" / "extra").write_bytes(b"extra")
    elif damage == "missing-directory":
        (preferred / "data" / "empty").rmdir()
    elif damage == "extra-directory":
        (preferred / "data" / "extra").mkdir()
    elif damage in {"wrong-name", "wrong-version"}:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        key = "name" if damage == "wrong-name" else "version"
        payload["declaration"][key] = "different"
        manifest.write_text(json.dumps(payload), encoding="utf-8")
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
        target = tmp_path / "moved-artifact"
        preferred.rename(target)
        make_symlink(preferred, target, directory=True)

    with pytest.raises(VerificationError):
        Resolver(root).resolve(NAME, ["1.1", "1.0"])

    assert (fallback / "data" / "result.txt").read_bytes() == CONTENTS


def test_missing_requested_path_does_not_fall_back(tmp_path: Path) -> None:
    root = tmp_path / "root"
    install_artifact(root, "1.1")
    install_artifact(root, "1.0")

    with pytest.raises(FileNotFoundError, match="missing.txt") as error:
        Resolver(root).resolve(NAME, ["1.1", "1.0"], path="missing.txt")

    assert str(artifact_directory(root, NAME, "1.1")) in str(error.value)


def test_manifest_is_not_a_resolvable_output(tmp_path: Path) -> None:
    root = tmp_path / "root"
    install_artifact(root, "1.1")

    with pytest.raises(FileNotFoundError, match=r"manifest\.json"):
        Resolver(root).resolve(NAME, ["1.1"], path="manifest.json")


@pytest.mark.parametrize("name", ["", "../escape", "bad/name"])
def test_invalid_name(tmp_path: Path, name: str) -> None:
    with pytest.raises(ResolutionValidationError):
        Resolver(tmp_path / "root").resolve(name, ["1"])


@pytest.mark.parametrize(
    "versions",
    [
        [],
        [""],
        ["../escape"],
        ["1", "1"],
    ],
)
def test_invalid_versions(tmp_path: Path, versions: list[str]) -> None:
    with pytest.raises(ResolutionValidationError):
        Resolver(tmp_path / "root").resolve(NAME, versions)


@pytest.mark.parametrize(
    "path",
    ["", "/absolute", "../escape", "data/../result.txt", "data\\result.txt"],
)
def test_invalid_requested_path(tmp_path: Path, path: str) -> None:
    with pytest.raises(ResolutionValidationError):
        Resolver(tmp_path / "root").resolve(NAME, ["1"], path=path)


@pytest.mark.parametrize("root", ["", "root\x00bad", "root/../other"])
def test_invalid_root(tmp_path: Path, root: str) -> None:
    with pytest.raises(ResolutionValidationError):
        Resolver(root).resolve(NAME, ["1"])

    assert list(tmp_path.iterdir()) == []


def test_resolution_is_offline_read_only_and_fully_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_root = tmp_path / "original"
    published = install_artifact(original_root, "1.1")
    root = tmp_path / "relocated"
    destination = artifact_directory(root, NAME, "1.1")
    destination.parent.mkdir(parents=True)
    shutil.copytree(published, destination)
    before = snapshot(root)

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("resolution must not access the network")

    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)

    result = Resolver(root).resolve(NAME, ["1.1"], path="data/result.txt")

    assert result.path == destination / "data" / "result.txt"
    assert result.verification_level == "full"
    assert snapshot(root) == before
    assert not (root / ".locks").exists()
    assert not (root / ".staging").exists()

    output = destination / "data" / "result.txt"
    output.write_bytes(b"x" * len(CONTENTS))
    with pytest.raises(VerificationError):
        Resolver(root).resolve(NAME, ["1.1"], path="other.txt")


def test_resolve_cli_json_and_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "root"
    published = install_artifact(root, "1.1")
    record = tmp_path / "resolved.json"

    status = main(
        [
            "resolve",
            "--root",
            str(root),
            "--name",
            NAME,
            "--version",
            "1.1",
            "--version",
            "1.0",
            "--path",
            "data/result.txt",
            "--record",
            str(record),
            "--json",
        ]
    )

    captured = capsys.readouterr()
    expected = {
        "schema_version": 1,
        "name": NAME,
        "version": "1.1",
        "location": str(published),
        "path": str(published / "data" / "result.txt"),
        "verification_level": "full",
    }
    assert status == 0
    assert json.loads(captured.out) == expected
    assert json.loads(record.read_text(encoding="utf-8")) == expected
    assert captured.err == ""


def test_resolve_cli_corrupt_preferred_version(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "root"
    preferred = install_artifact(root, "1.1")
    install_artifact(root, "1.0")
    (preferred / "data" / "result.txt").write_bytes(b"x" * len(CONTENTS))

    status = main(
        [
            "resolve",
            "--root",
            str(root),
            "--name",
            NAME,
            "--version",
            "1.1",
            "--version",
            "1.0",
        ]
    )

    captured = capsys.readouterr()
    assert status == 4
    assert captured.out == ""
    assert captured.err


def test_resolve_cli_missing_versions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "missing"

    status = main(
        [
            "resolve",
            "--root",
            str(root),
            "--name",
            NAME,
            "--version",
            "1.1",
            "--version",
            "1.0",
        ]
    )

    captured = capsys.readouterr()
    assert status == 3
    assert captured.out == ""
    assert captured.err
    assert not root.exists()
