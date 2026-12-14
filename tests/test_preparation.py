import hashlib
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NoReturn

import pytest

import dbmgr.fetching as fetching
from dbmgr.cli import main
from dbmgr.definition import DefinitionValidationError, validate_definition
from dbmgr.identity import canonical_specification_bytes
from dbmgr.loading import load_definition
from dbmgr.preparation import preparation_record, prepare
from dbmgr.publication import PublicationConflictError, publish_stage
from dbmgr.resolution import Resolver
from dbmgr.storage import StorageValidationError, create_stage
from dbmgr.verification import VerificationError, load_stage_metadata


def external() -> dict[str, object]:
    return {
        "name": "tiny",
        "version": "local-build-1",
        "acquisition": {"schema_version": 1, "mode": "external"},
    }


def downloads() -> dict[str, object]:
    return {
        "name": "tiny",
        "version": "local-build-1",
        "downloads": [
            {
                "path": "source",
                "url": "https://example.org/source",
                "sha256": "0" * 64,
            }
        ],
    }


def build(outputs: Path, contents: bytes = b"database") -> None:
    database = outputs / "database"
    database.mkdir()
    (database / "data").write_bytes(contents)
    (database / "index").write_bytes(b"index")
    (database / "empty").mkdir()


def write_definition(path: Path) -> None:
    path.write_text(json.dumps(external()), encoding="utf-8")


def forbid_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("preparation must not acquire data")

    monkeypatch.setattr(fetching, "build_opener", forbidden)
    monkeypatch.setattr("socket.create_connection", forbidden)
    monkeypatch.setattr("urllib.request.urlopen", forbidden)


def test_external_definition_and_download_canonical_bytes() -> None:
    validate_definition(external())

    declaration = downloads()
    validate_definition(declaration)
    expected = (
        b'{"downloads":[{"path":"source","sha256":"'
        + b"0" * 64
        + b'","url":"https://example.org/source"}],'
        b'"name":"tiny","version":"local-build-1"}'
    )
    assert canonical_specification_bytes(declaration) == expected


@pytest.mark.parametrize("extension", [".json", ".yaml"])
def test_load_external_definition(tmp_path: Path, extension: str) -> None:
    path = tmp_path / f"external{extension}"
    if extension == ".json":
        write_definition(path)
    else:
        path.write_text(
            "name: tiny\n"
            'version: "local-build-1"\n'
            "acquisition:\n"
            "  schema_version: 1\n"
            "  mode: external\n",
            encoding="utf-8",
        )

    assert load_definition(path) == external()


@pytest.mark.parametrize(
    "acquisition",
    [
        None,
        [],
        {},
        {"schema_version": True, "mode": "external"},
        {"schema_version": 2, "mode": "external"},
        {"schema_version": 1, "mode": "download"},
        {"schema_version": 1, "mode": None},
        {"schema_version": 1, "mode": "external", "command": "installer"},
        {"schema_version": 1, "mode": "external", "url": "https://example.org"},
    ],
)
def test_invalid_acquisition(acquisition: object) -> None:
    declaration = external()
    declaration["acquisition"] = acquisition

    with pytest.raises(DefinitionValidationError):
        validate_definition(declaration)


def test_mutually_exclusive_acquisition() -> None:
    declaration = external()
    declaration["downloads"] = downloads()["downloads"]

    with pytest.raises(DefinitionValidationError, match="mutually exclusive"):
        validate_definition(declaration)


def test_unknown_external_field() -> None:
    declaration = external()
    declaration["secret"] = "unsupported"

    with pytest.raises(DefinitionValidationError, match="unknown field"):
        validate_definition(declaration)


@pytest.mark.parametrize("field", ["name", "version"])
@pytest.mark.parametrize("value", ["", "../unsafe", "with space", 1])
def test_invalid_identity(field: str, value: object) -> None:
    declaration = external()
    declaration[field] = value

    with pytest.raises(DefinitionValidationError):
        validate_definition(declaration)


@pytest.mark.parametrize(
    "invalid",
    ["", "relative", "bad\x00path", "missing/../path"],
)
def test_invalid_root(tmp_path: Path, invalid: str) -> None:
    with pytest.raises(StorageValidationError):
        prepare(external(), invalid)


def test_absolute_root_traversal_is_rejected(tmp_path: Path) -> None:
    root = str(tmp_path / "unused") + "/../database"

    with pytest.raises(StorageValidationError, match="traversal"):
        prepare(external(), root)

    assert not (tmp_path / "database").exists()


def test_operations_reject_wrong_acquisition_before_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "root"
    forbid_network(monkeypatch)

    with pytest.raises(DefinitionValidationError, match="use dbmgr prepare"):
        fetching.fetch(external(), root)

    with pytest.raises(DefinitionValidationError, match="use dbmgr fetch"):
        prepare(downloads(), root)

    assert not root.exists()


def test_fresh_stages_and_staged_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "root"
    declaration = external()
    original = canonical_specification_bytes(declaration)
    forbid_network(monkeypatch)

    first = prepare(declaration, root)
    second = prepare(declaration, root)

    assert first.status == second.status == "staged"
    assert first.stage is not None
    assert second.stage is not None
    assert first.stage != second.stage
    assert first.stage.parent == root / ".staging"
    assert first.outputs == first.stage / "outputs"
    assert first.outputs is not None
    assert first.outputs.is_dir()
    assert first.location is None
    assert load_stage_metadata(first.stage)["declaration"] == declaration
    assert canonical_specification_bytes(declaration) == original
    assert not (root / "tiny" / "local-build-1").exists()

    build(first.outputs)
    record = preparation_record(first)
    assert record == {
        "schema_version": 1,
        "status": "staged",
        "name": "tiny",
        "version": "local-build-1",
        "declaration_id": hashlib.sha256(original).hexdigest(),
        "stage": str(first.stage),
        "outputs": str(first.outputs),
        "location": None,
        "verification_level": None,
    }


def test_concurrent_preparation_allocates_distinct_stages(tmp_path: Path) -> None:
    root = tmp_path / "root"

    def allocate(_: int) -> Path:
        result = prepare(external(), root)
        assert result.stage is not None
        return result.stage

    with ThreadPoolExecutor(max_workers=4) as pool:
        stages = list(pool.map(allocate, range(4)))

    assert len(set(stages)) == 4
    assert all(stage.is_dir() for stage in stages)


def test_external_lifecycle_and_verified_reuse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "root"
    forbid_network(monkeypatch)
    result = prepare(external(), root)
    assert result.stage is not None
    assert result.outputs is not None
    build(result.outputs)
    (result.outputs / "unselected").write_bytes(b"not published")

    published = publish_stage(result.stage, directories=["database"])
    assert published.status == "published"
    assert not result.stage.exists()
    assert not (published.path / "unselected").exists()

    resolved = Resolver(root).resolve("tiny", ["local-build-1"], "database")
    assert resolved.verification_level == "full"
    assert resolved.path == published.path / "database"
    assert (resolved.path / "data").read_bytes() == b"database"

    manifest_bytes = (published.path / "manifest.json").read_bytes()
    manifest = json.loads(manifest_bytes)
    assert manifest["schema_version"] == 2
    assert manifest["declaration"] == external()

    reused = prepare(external(), root)
    assert reused.status == "already_exists"
    assert reused.stage is None
    assert reused.outputs is None
    assert reused.location == published.path
    assert reused.declaration_id == result.declaration_id
    assert preparation_record(reused)["verification_level"] == "full"
    assert (published.path / "manifest.json").read_bytes() == manifest_bytes
    assert list((root / ".staging").iterdir()) == []


def test_corruption_is_not_reused(tmp_path: Path) -> None:
    root = tmp_path / "root"
    result = prepare(external(), root)
    assert result.stage is not None
    assert result.outputs is not None
    build(result.outputs)
    published = publish_stage(result.stage, directories=["database"])
    (published.path / "database" / "data").write_bytes(b"corrupted")

    with pytest.raises(VerificationError):
        prepare(external(), root)

    with pytest.raises(VerificationError):
        Resolver(root).resolve("tiny", ["local-build-1"])

    assert list((root / ".staging").iterdir()) == []


def test_incompatible_declaration_and_corruption_precedence(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    stage = create_stage(downloads(), root).path
    build(stage / "outputs")
    published = publish_stage(stage, directories=["database"])

    with pytest.raises(PublicationConflictError, match="declaration differs"):
        prepare(external(), root)

    (published.path / "database" / "data").unlink()

    with pytest.raises(VerificationError):
        prepare(external(), root)

    assert list((root / ".staging").iterdir()) == []


def test_failed_caller_build_retains_stage_without_resume(tmp_path: Path) -> None:
    root = tmp_path / "root"
    result = prepare(external(), root)
    assert result.stage is not None
    assert result.outputs is not None

    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "from pathlib import Path; import sys; "
            "(Path(sys.argv[1])/'partial').write_bytes(b'partial'); "
            "sys.exit(7)",
            str(result.outputs),
        ],
        check=False,
        capture_output=True,
    )

    assert completed.returncode == 7
    assert (result.outputs / "partial").read_bytes() == b"partial"
    assert load_stage_metadata(result.stage)["declaration"] == external()

    next_result = prepare(external(), root)
    assert next_result.stage != result.stage
    assert result.stage.is_dir()


def test_unsafe_external_output_retains_stage(tmp_path: Path) -> None:
    result = prepare(external(), tmp_path / "root")
    assert result.stage is not None
    assert result.outputs is not None
    build(result.outputs)
    link = result.outputs / "database" / "link"

    try:
        link.symlink_to("data")
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"symlink creation unavailable: {error}")

    with pytest.raises(VerificationError):
        publish_stage(result.stage, directories=["database"])

    assert result.stage.is_dir()
    assert link.is_symlink()


def test_cli_record_and_reuse(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    definition = tmp_path / "external.json"
    write_definition(definition)
    root = tmp_path / "root"
    record = tmp_path / "prepare.json"

    arguments = [
        "prepare",
        "--definition",
        str(definition),
        "--root",
        str(root),
        "--json",
        "--record",
        str(record),
    ]
    assert main(arguments) == 0

    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload == json.loads(record.read_text(encoding="utf-8"))
    assert payload["status"] == "staged"
    assert payload["verification_level"] is None

    build(Path(payload["outputs"]))
    publish_stage(payload["stage"], directories=["database"])

    reuse_record = tmp_path / "reuse.json"
    arguments[-1] = str(reuse_record)
    assert main(arguments) == 0

    captured = capsys.readouterr()
    assert captured.err == ""
    reused = json.loads(captured.out)
    assert reused == json.loads(reuse_record.read_text(encoding="utf-8"))
    assert reused["status"] == "already_exists"
    assert reused["stage"] is None
    assert reused["outputs"] is None
    assert reused["verification_level"] == "full"


@pytest.mark.parametrize("failure", ["existing", "inside-root", "definition"])
def test_cli_record_failure_preserves_inputs_and_stage(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    definition = tmp_path / "external.json"
    write_definition(definition)
    original_definition = definition.read_bytes()
    root = tmp_path / "root"

    if failure == "existing":
        record = tmp_path / "existing.json"
        record.write_bytes(b"existing")
    elif failure == "inside-root":
        record = root / "record.json"
    else:
        record = definition

    assert (
        main(
            [
                "prepare",
                "--definition",
                str(definition),
                "--root",
                str(root),
                "--record",
                str(record),
                "--json",
            ]
        )
        == 6
    )

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "retained stage:" in captured.err
    assert definition.read_bytes() == original_definition
    if failure == "existing":
        assert record.read_bytes() == b"existing"
    elif failure == "inside-root":
        assert not record.exists()

    stages = list((root / ".staging").iterdir())
    assert len(stages) == 1
    assert load_stage_metadata(stages[0])["declaration"] == external()


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("missing-definition", 6),
        ("invalid-definition", 2),
        ("download-definition", 2),
        ("relative-root", 2),
        ("conflict", 5),
        ("corruption", 4),
    ],
)
def test_cli_failure_codes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    failure: str,
    expected: int,
) -> None:
    definition = tmp_path / "external.json"
    root = tmp_path / "root"
    root_argument = str(root)

    if failure != "missing-definition":
        write_definition(definition)

    if failure == "invalid-definition":
        definition.write_text("{}", encoding="utf-8")
    elif failure == "download-definition":
        definition.write_text(json.dumps(downloads()), encoding="utf-8")
    elif failure == "relative-root":
        root_argument = "relative-root"
    elif failure in {"conflict", "corruption"}:
        stage = create_stage(downloads(), root).path
        build(stage / "outputs")
        published = publish_stage(stage, directories=["database"])
        if failure == "corruption":
            (published.path / "database" / "data").unlink()

    assert (
        main(
            [
                "prepare",
                "--definition",
                str(definition),
                "--root",
                root_argument,
            ]
        )
        == expected
    )

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err


def test_prepare_help(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as error:
        main(["prepare", "--help"])

    captured = capsys.readouterr()
    assert error.value.code == 0
    assert "--definition" in captured.out
    assert "--root" in captured.out
    assert "--record" in captured.out
    assert "--json" in captured.out
    assert captured.err == ""
