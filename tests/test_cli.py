import hashlib
import json
import shutil
from pathlib import Path
from typing import cast

import pytest

from dbmgr import Resolver
from dbmgr.cli import main
from dbmgr.identity import artifact_id
from dbmgr.loading import CatalogLoadError
from dbmgr.manifest import validate_manifest
from dbmgr.publication import publish_stage
from dbmgr.resolution import ResolutionNotFoundError
from dbmgr.storage import create_stage


@pytest.fixture
def locked_source(tmp_path: Path) -> tuple[Path, str]:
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
    lockfile = {
        "schema_version": 1,
        "artifacts": {source_id: {"specification": specification}},
        "requirements": {"source": {"acceptable": [source_id]}},
    }
    path = tmp_path / "lock.json"
    path.write_text(json.dumps(lockfile), encoding="utf-8")
    return path, source_id


def test_stage_prints_only_path(
    tmp_path: Path,
    locked_source: tuple[Path, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    lock, source_id = locked_source
    root = tmp_path / "root"

    status = main(
        ["stage", "--lock", str(lock), "--artifact", source_id, "--root", str(root)]
    )

    captured = capsys.readouterr()
    assert status == 0
    path = Path(captured.out.removesuffix("\n"))
    assert captured.out == f"{path}\n"
    assert path.is_dir()
    assert path.parent == root / ".staging"
    assert captured.err == ""


def test_stage_json(
    tmp_path: Path,
    locked_source: tuple[Path, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    lock, source_id = locked_source
    root = tmp_path / "root"

    status = main(
        [
            "stage",
            "--lock",
            str(lock),
            "--artifact",
            source_id,
            "--root",
            str(root),
            "--json",
        ]
    )

    captured = capsys.readouterr()
    assert status == 0
    payload = json.loads(captured.out)
    assert set(payload) == {"artifact_id", "path"}
    assert payload["artifact_id"] == source_id
    assert Path(payload["path"]).is_dir()
    assert Path(payload["path"]).parent == root / ".staging"
    assert (
        captured.out
        == json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
    )
    assert captured.err == ""


def test_stage_absent_artifact_is_invalid_input(
    tmp_path: Path,
    locked_source: tuple[Path, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    lock, source_id = locked_source
    missing_id = "sha256:" + "0" * 64
    assert missing_id != source_id

    status = main(
        [
            "stage",
            "--lock",
            str(lock),
            "--artifact",
            missing_id,
            "--root",
            str(tmp_path / "root"),
        ]
    )

    captured = capsys.readouterr()
    assert status == 2
    assert captured.out == ""
    assert "missing from the lockfile" in captured.err


def test_stage_missing_lockfile(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    status = main(
        [
            "stage",
            "--lock",
            str(tmp_path / "missing.json"),
            "--artifact",
            "sha256:" + "a" * 64,
            "--root",
            str(tmp_path / "root"),
        ]
    )

    captured = capsys.readouterr()
    assert status == 3
    assert captured.out == ""
    assert captured.err


def test_stage_filesystem_error(
    tmp_path: Path,
    locked_source: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    lock, source_id = locked_source

    def fail_mkdtemp(*args: object, **kwargs: object) -> str:
        raise OSError("simulated filesystem failure")

    monkeypatch.setattr("dbmgr.storage.tempfile.mkdtemp", fail_mkdtemp)
    status = main(
        [
            "stage",
            "--lock",
            str(lock),
            "--artifact",
            source_id,
            "--root",
            str(tmp_path / "root"),
        ]
    )

    captured = capsys.readouterr()
    assert status == 6
    assert captured.out == ""
    assert "simulated filesystem failure" in captured.err


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["--artifact", "sha256:" + "a" * 64, "--root", "root"],
        ["--lock", "lock.json", "--root", "root"],
        ["--lock", "lock.json", "--artifact", "sha256:" + "a" * 64],
    ],
)
def test_stage_requires_options(
    arguments: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as error:
        main(["stage", *arguments])

    captured = capsys.readouterr()
    assert error.value.code == 2
    assert captured.out == ""
    assert "required" in captured.err


@pytest.fixture
def source_stage(tmp_path: Path) -> tuple[Path, str]:
    contents = b"source fixture\n"
    specification: dict[str, object] = {
        "schema_version": 1,
        "kind": "source",
        "name": "source",
        "release": "1",
        "files": [
            {
                "path": "data/source.txt",
                "sha256": hashlib.sha256(contents).hexdigest(),
                "checksum_origin": "upstream",
            }
        ],
        "outputs": {
            "tool_path": {"path": "data", "type": "directory"},
            "required": [{"path": "data/source.txt", "type": "file"}],
        },
    }
    source_id = artifact_id(specification)
    lockfile: dict[str, object] = {
        "schema_version": 1,
        "artifacts": {source_id: {"specification": specification}},
        "requirements": {"source": {"acceptable": [source_id]}},
    }
    stage = create_stage(lockfile, source_id, tmp_path.resolve() / "root").path
    (stage / "data").mkdir()
    (stage / "data/source.txt").write_bytes(contents)
    return stage, source_id


def test_verify_stage_output(
    source_stage: tuple[Path, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    stage, _ = source_stage

    status = main(["verify-stage", "--stage", str(stage)])

    captured = capsys.readouterr()
    assert status == 0
    assert stage.is_absolute()
    assert captured.out == f"Verified stage: {stage}\n"
    assert captured.err == ""


def test_verify_stage_json(
    source_stage: tuple[Path, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    stage, source_id = source_stage

    status = main(["verify-stage", "--stage", str(stage), "--json"])

    captured = capsys.readouterr()
    assert status == 0
    payload = json.loads(captured.out)
    assert set(payload) == {
        "artifact_id",
        "path",
        "content_digest",
        "inventory",
        "verification_level",
    }
    assert payload["artifact_id"] == source_id
    assert payload["path"] == str(stage)
    assert payload["verification_level"] == "full"
    assert len(payload["inventory"]) == 1
    for entry in payload["inventory"]:
        assert set(entry) == {"path", "size", "sha256"}
    assert (
        captured.out
        == json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
    )
    assert captured.err == ""


@pytest.mark.parametrize("failure", ["missing", "checksum"])
def test_verify_stage_output_failure(
    source_stage: tuple[Path, str],
    failure: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stage, _ = source_stage
    output = stage / "data/source.txt"
    if failure == "missing":
        output.unlink()
    else:
        output.write_bytes(b"incorrect")

    status = main(["verify-stage", "--stage", str(stage)])

    captured = capsys.readouterr()
    assert status == 4
    assert captured.out == ""
    assert captured.err


def test_verify_stage_malformed_metadata(
    source_stage: tuple[Path, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    stage, _ = source_stage
    (stage / "stage.json").write_text("{", encoding="utf-8")

    status = main(["verify-stage", "--stage", str(stage)])

    captured = capsys.readouterr()
    assert status == 2
    assert captured.out == ""
    assert captured.err


@pytest.mark.parametrize("missing", ["stage", "metadata"])
def test_verify_stage_not_found(
    source_stage: tuple[Path, str],
    missing: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stage, _ = source_stage
    if missing == "stage":
        stage = stage.parent / "missing"
    else:
        (stage / "stage.json").unlink()

    status = main(["verify-stage", "--stage", str(stage)])

    captured = capsys.readouterr()
    assert status == 3
    assert captured.out == ""
    assert captured.err


def test_verify_stage_filesystem_error(
    source_stage: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stage, _ = source_stage

    def fail_verification(*args: object, **kwargs: object) -> None:
        raise OSError("simulated filesystem failure")

    monkeypatch.setattr("dbmgr.cli.verify_stage", fail_verification)

    status = main(["verify-stage", "--stage", str(stage)])

    captured = capsys.readouterr()
    assert status == 6
    assert captured.out == ""
    assert "simulated filesystem failure" in captured.err


def test_verify_stage_requires_stage(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as error:
        main(["verify-stage"])

    captured = capsys.readouterr()
    assert error.value.code == 2
    assert captured.out == ""
    assert "required" in captured.err


@pytest.fixture
def external_source(
    tmp_path: Path,
    source_stage: tuple[Path, str],
) -> tuple[Path, Path, Path, str, Path]:
    stage, source_id = source_stage
    published = publish_stage(stage).path
    manifest = json.loads((published / "manifest.json").read_text(encoding="utf-8"))
    lockfile = {
        "schema_version": 1,
        "artifacts": {source_id: {"specification": manifest["specification"]}},
        "requirements": {"source": {"acceptable": [source_id]}},
    }
    lock = tmp_path / "external-lock.json"
    lock.write_text(json.dumps(lockfile), encoding="utf-8")
    external = tmp_path.resolve() / "external"
    shutil.copytree(published / "data", external / "data")
    manifest_path = tmp_path.resolve() / "external-manifest.json"
    shutil.copyfile(published / "manifest.json", manifest_path)
    catalog = tmp_path / "catalog.json"
    catalog.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "artifacts": [
                    {
                        "id": source_id,
                        "root": str(external),
                        "manifest": str(manifest_path),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return lock, catalog, external, source_id, published


def test_external_resolve_and_explain_cli(
    tmp_path: Path,
    external_source: tuple[Path, Path, Path, str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    lock, catalog, external, source_id, _ = external_source
    record = tmp_path / "record.json"
    arguments = [
        "--lock",
        str(lock),
        "--requirement",
        "source",
        "--root",
        str(tmp_path / "missing-root"),
        "--catalog",
        str(catalog),
    ]

    assert main(["resolve", *arguments, "--record", str(record)]) == 0
    captured = capsys.readouterr()
    assert captured.out == f"{external / 'data'}\n"
    assert captured.err == ""
    result = json.loads(record.read_text(encoding="utf-8"))
    assert result["artifact_id"] == source_id
    assert result["source_type"] == "external"
    assert result["location"] == str(external)
    assert result["tool_path"] == str(external / "data")
    assert result["verification_level"] == "manifest_and_required_paths"

    assert main(["explain", *arguments, "--json"]) == 0
    explanation = json.loads(capsys.readouterr().out)
    assert explanation["result"] == result
    assert len(explanation["rejections"]) == 1


def test_managed_precedes_external_for_same_id(
    external_source: tuple[Path, Path, Path, str, Path],
) -> None:
    lock, catalog, _, source_id, published = external_source
    root = published.parents[3]
    result = Resolver(lock, [root], [catalog]).resolve("source")
    assert result.artifact_id == source_id
    assert result.source_type == "managed"
    assert result.location == published


def test_catalog_order_and_invalid_entry_fallback(
    tmp_path: Path,
    external_source: tuple[Path, Path, Path, str, Path],
) -> None:
    lock, catalog, external, source_id, _ = external_source
    first = tmp_path / "first.json"
    first.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "artifacts": [
                    {
                        "id": source_id,
                        "root": str(tmp_path.resolve() / "missing"),
                        "manifest": str(tmp_path.resolve() / "missing.json"),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    resolver = Resolver(lock, [], [first, catalog])
    explanation = resolver.explain("source")
    assert explanation.result is not None
    assert explanation.result.location == external
    assert explanation.result.source_type == "external"
    assert len(explanation.rejections) == 1
    assert explanation.rejections[0].location == tmp_path.resolve() / "missing"
    assert resolver.resolve("source") == explanation.result


def test_external_candidate_precedes_managed_fallback(
    tmp_path: Path,
    external_source: tuple[Path, Path, Path, str, Path],
) -> None:
    lock, catalog, external, source_id, published = external_source
    payload = json.loads(lock.read_text(encoding="utf-8"))
    original = payload["artifacts"][source_id]["specification"]
    fallback = dict(original)
    fallback["name"] = "fallback"
    fallback_id = artifact_id(fallback)
    payload["artifacts"][fallback_id] = {"specification": fallback}
    payload["requirements"]["source"]["acceptable"] = [source_id, fallback_id]
    lock.write_text(json.dumps(payload), encoding="utf-8")

    root = tmp_path.resolve() / "fallback-root"
    stage = create_stage(cast(dict[str, object], payload), fallback_id, root).path
    (stage / "data").mkdir()
    (stage / "data/source.txt").write_bytes(b"source fixture\n")
    publish_stage(stage)

    result = Resolver(lock, [root], [catalog]).resolve("source")
    assert result.artifact_id == source_id
    assert result.location == external
    assert result.source_type == "external"
    assert published.exists()


@pytest.mark.parametrize("damage", ["manifest", "output", "wrong-id"])
def test_external_invalid_candidate_is_explained(
    tmp_path: Path,
    external_source: tuple[Path, Path, Path, str, Path],
    damage: str,
) -> None:
    lock, catalog, external, _, _ = external_source
    manifest = tmp_path / "external-manifest.json"
    if damage == "manifest":
        manifest.write_text("{", encoding="utf-8")
    elif damage == "output":
        (external / "data/source.txt").unlink()
    else:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        payload["artifact_id"] = "sha256:" + "0" * 64
        manifest.write_text(json.dumps(payload), encoding="utf-8")

    resolver = Resolver(lock, [], [catalog])
    explanation = resolver.explain("source")
    assert explanation.result is None
    assert len(explanation.rejections) == 1
    assert explanation.rejections[0].reason
    with pytest.raises(ResolutionNotFoundError):
        resolver.resolve("source")


def test_invalid_catalog_is_configuration_error(
    external_source: tuple[Path, Path, Path, str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    lock, catalog, _, _, _ = external_source
    catalog.write_text('{"schema_version":1,"schema_version":1}', encoding="utf-8")
    with pytest.raises(CatalogLoadError):
        Resolver(lock, [], [catalog])
    assert (
        main(
            [
                "resolve",
                "--lock",
                str(lock),
                "--requirement",
                "source",
                "--catalog",
                str(catalog),
            ]
        )
        == 2
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err


def test_external_resolution_does_not_hash(
    external_source: tuple[Path, Path, Path, str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock, catalog, external, _, _ = external_source

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("unexpected data hashing")

    monkeypatch.setattr("dbmgr.verification._hash_file", forbidden)
    (external / "data/source.txt").write_bytes(b"changed")
    assert Resolver(lock, [], [catalog]).resolve("source").source_type == "external"


def _register_arguments(
    lock: Path, artifact: str, directory: Path, manifest: Path
) -> list[str]:
    return [
        "register",
        "--lock",
        str(lock),
        "--artifact",
        artifact,
        "--directory",
        str(directory),
        "--manifest-out",
        str(manifest),
    ]


def test_register_default_output(
    tmp_path: Path,
    external_source: tuple[Path, Path, Path, str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    lock, catalog, directory, source_id, _ = external_source
    manifest = tmp_path.resolve() / "registered.json"
    catalog_bytes = catalog.read_bytes()

    assert main(_register_arguments(lock, source_id, directory, manifest)) == 0

    captured = capsys.readouterr()
    assert captured.out == f"{manifest}\n"
    assert captured.err == ""
    validate_manifest(json.loads(manifest.read_text(encoding="utf-8")))
    assert catalog.read_bytes() == catalog_bytes


def test_register_json_output(
    tmp_path: Path,
    external_source: tuple[Path, Path, Path, str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    lock, catalog, directory, source_id, _ = external_source
    manifest = tmp_path.resolve() / "registered.json"
    catalog_bytes = catalog.read_bytes()

    assert (
        main([*_register_arguments(lock, source_id, directory, manifest), "--json"])
        == 0
    )

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    manifest_data = json.loads(manifest.read_text(encoding="utf-8"))
    validate_manifest(manifest_data)
    assert payload == {
        "schema_version": 1,
        "artifact_id": source_id,
        "directory": str(directory),
        "manifest_path": str(manifest),
        "content_digest": manifest_data["content_digest"],
        "source_type": "external",
        "verification_level": "full",
        "catalog_entry": {
            "id": source_id,
            "root": str(directory),
            "manifest": str(manifest),
        },
    }
    assert (
        captured.out
        == json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
    )
    assert captured.err == ""
    assert catalog.read_bytes() == catalog_bytes


def test_register_existing_manifest(
    tmp_path: Path,
    external_source: tuple[Path, Path, Path, str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    lock, _, directory, source_id, _ = external_source
    manifest = tmp_path.resolve() / "external-manifest.json"
    original = manifest.read_bytes()

    assert main(_register_arguments(lock, source_id, directory, manifest)) == 6

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err
    assert manifest.read_bytes() == original


def test_register_unknown_artifact(
    tmp_path: Path,
    external_source: tuple[Path, Path, Path, str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    lock, _, directory, source_id, _ = external_source
    missing_id = "sha256:" + "0" * 64
    assert missing_id != source_id
    manifest = tmp_path.resolve() / "registered.json"

    assert main(_register_arguments(lock, missing_id, directory, manifest)) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err
    assert not manifest.exists()


def test_register_missing_lockfile(
    tmp_path: Path,
    external_source: tuple[Path, Path, Path, str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, _, directory, source_id, _ = external_source
    manifest = tmp_path.resolve() / "registered.json"

    assert (
        main(
            _register_arguments(
                tmp_path / "missing.json", source_id, directory, manifest
            )
        )
        == 3
    )

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err
    assert not manifest.exists()


@pytest.mark.parametrize("damage", ["missing", "checksum"])
def test_register_verification_failure(
    tmp_path: Path,
    external_source: tuple[Path, Path, Path, str, Path],
    damage: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    lock, _, directory, source_id, _ = external_source
    output = directory / "data/source.txt"
    if damage == "missing":
        output.unlink()
    else:
        output.write_bytes(b"incorrect")
    manifest = tmp_path.resolve() / "registered.json"

    assert main(_register_arguments(lock, source_id, directory, manifest)) == 4

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err
    assert not manifest.exists()


def test_register_filesystem_error(
    tmp_path: Path,
    external_source: tuple[Path, Path, Path, str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    lock, _, directory, source_id, _ = external_source
    manifest = tmp_path.resolve() / "registered.json"

    def fail_registration(*args: object, **kwargs: object) -> None:
        raise OSError("simulated filesystem failure")

    monkeypatch.setattr("dbmgr.cli.register_external_artifact", fail_registration)

    assert main(_register_arguments(lock, source_id, directory, manifest)) == 6

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "simulated filesystem failure" in captured.err
    assert not manifest.exists()


@pytest.mark.parametrize(
    "omitted", ["--lock", "--artifact", "--directory", "--manifest-out"]
)
def test_register_requires_options(
    omitted: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    options = {
        "--lock": "lock.json",
        "--artifact": "sha256:" + "a" * 64,
        "--directory": "data",
        "--manifest-out": "manifest.json",
    }
    arguments = [
        item
        for option, value in options.items()
        if option != omitted
        for item in (option, value)
    ]
    with pytest.raises(SystemExit) as error:
        main(["register", *arguments])

    captured = capsys.readouterr()
    assert error.value.code == 2
    assert captured.out == ""
    assert "required" in captured.err
    assert omitted in captured.err
