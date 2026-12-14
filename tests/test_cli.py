import hashlib
import json
import os
from collections.abc import Sequence
from pathlib import Path

import pytest

import dbmgr.cli as cli
import dbmgr.publication as publication
from dbmgr.cli import main
from dbmgr.managed_verification import verify_managed_artifact
from dbmgr.publication import PublicationResult, publish_stage
from dbmgr.resolution import ResolutionResult
from dbmgr.storage import create_stage


def declaration(version: str = "1") -> dict[str, object]:
    return {
        "name": "source",
        "version": version,
        "downloads": [
            {
                "path": "input.txt",
                "url": "https://example.org/input.txt",
                "sha256": hashlib.sha256(b"input").hexdigest(),
            }
        ],
    }


def make_stage(root: Path, version: str = "1") -> Path:
    stage = create_stage(declaration(version), root).path
    outputs = stage / "outputs"
    (outputs / "data" / "empty").mkdir(parents=True)
    (outputs / "data" / "result.txt").write_bytes(b"published output")
    (outputs / "standalone.txt").write_bytes(b"standalone")
    return stage


def install(root: Path, version: str = "1") -> Path:
    stage = make_stage(root, version)
    return publish_stage(
        stage,
        files=("standalone.txt",),
        directories=("data",),
    ).path


def assert_failure_output(
    capsys: pytest.CaptureFixture[str], status: int, expected: int
) -> str:
    captured = capsys.readouterr()
    assert status == expected
    assert captured.out == ""
    assert captured.err
    return captured.err


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["fetch"],
        ["fetch", "--definition", "definition.json"],
        ["fetch", "--root", "root"],
        ["publish", "--file", "result.txt"],
        ["resolve"],
        ["resolve", "--name", "source", "--version", "1"],
        ["resolve", "--root", "root", "--version", "1"],
        ["resolve", "--root", "root", "--name", "source"],
        ["validate-definition"],
        ["validate-lock"],
        ["artifact-id"],
        ["stage"],
        ["verify-stage"],
        ["verify"],
        ["verify-external"],
        ["register"],
        ["explain"],
        ["prepare"],
        ["prepare", "--definition", "definition.json"],
        ["prepare", "--root", "root"],
    ],
)
def test_parser_rejects_missing_options_and_removed_commands(
    arguments: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as error:
        main(arguments)

    captured = capsys.readouterr()
    assert error.value.code == 2
    assert captured.out == ""
    assert captured.err


def test_top_level_help(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as error:
        main(["--help"])

    captured = capsys.readouterr()
    assert error.value.code == 0
    assert "{fetch,prepare,publish,resolve}" in captured.out
    assert captured.err == ""


def test_publish_requires_selector_before_loading_metadata(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def unexpected_load(*args: object, **kwargs: object) -> None:
        raise AssertionError("stage metadata must not be loaded without selectors")

    monkeypatch.setattr(cli, "load_stage_metadata", unexpected_load)

    status = main(["publish", "--stage", "missing"])

    assert_failure_output(capsys, status, 2)


@pytest.mark.parametrize("as_json", [False, True])
def test_publish_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], as_json: bool
) -> None:
    root = tmp_path / "root"
    stage = make_stage(root)
    installed = root / "source" / "1"
    arguments = [
        "publish",
        "--stage",
        str(stage),
        "--file",
        "standalone.txt",
        "--directory",
        "data",
    ]
    if as_json:
        arguments.append("--json")

    status = main(arguments)

    captured = capsys.readouterr()
    assert status == 0
    assert installed.is_absolute()
    if as_json:
        expected = {
            "schema_version": 1,
            "status": "published",
            "name": "source",
            "version": "1",
            "location": str(installed),
        }
        assert json.loads(captured.out) == expected
        assert (
            captured.out
            == json.dumps(expected, sort_keys=True, separators=(",", ":")) + "\n"
        )
    else:
        assert captured.out == f"{installed}\n"
    assert captured.err == ""
    assert not stage.exists()
    verify_managed_artifact(root, "source", "1")


@pytest.mark.parametrize("relative", [None, "data/result.txt", "data/empty"])
@pytest.mark.parametrize("as_json", [False, True])
def test_resolve_output(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    relative: str | None,
    as_json: bool,
) -> None:
    root = tmp_path / "root"
    installed = install(root)
    resolved = installed if relative is None else installed / relative
    arguments = [
        "resolve",
        "--root",
        str(root),
        "--name",
        "source",
        "--version",
        "1",
    ]
    if relative is not None:
        arguments.extend(["--path", relative])
    if as_json:
        arguments.append("--json")

    status = main(arguments)

    captured = capsys.readouterr()
    assert status == 0
    if as_json:
        expected = {
            "schema_version": 1,
            "name": "source",
            "version": "1",
            "location": str(installed),
            "path": str(resolved),
            "verification_level": "full",
        }
        assert json.loads(captured.out) == expected
        assert (
            captured.out
            == json.dumps(expected, sort_keys=True, separators=(",", ":")) + "\n"
        )
    else:
        assert captured.out == f"{resolved}\n"
    assert captured.err == ""
    assert verify_managed_artifact(root, "source", "1").path == installed


def test_publish_forwards_repeated_selectors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "root"
    stage = make_stage(root)
    (stage / "outputs" / "additional.txt").write_bytes(b"additional")
    calls: list[tuple[str | Path, tuple[str, ...], tuple[str, ...]]] = []

    def wrapped(
        stage: str | Path,
        *,
        files: Sequence[str] = (),
        directories: Sequence[str] = (),
    ) -> PublicationResult:
        calls.append((stage, tuple(files), tuple(directories)))
        return publish_stage(stage, files=files, directories=directories)

    monkeypatch.setattr(cli, "publish_stage", wrapped)

    status = main(
        [
            "publish",
            "--stage",
            str(stage),
            "--file",
            "standalone.txt",
            "--file",
            "additional.txt",
            "--directory",
            "data",
        ]
    )

    captured = capsys.readouterr()
    assert status == 0
    assert calls == [(str(stage), ("standalone.txt", "additional.txt"), ("data",))]
    assert captured.out == f"{root / 'source' / '1'}\n"
    assert captured.err == ""
    assert (root / "source" / "1" / "additional.txt").read_bytes() == b"additional"


def test_resolve_forwards_version_order_and_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "root"
    installed = root / "source" / "custom"
    resolved = installed / "data" / "result.txt"
    roots: list[str | Path] = []
    calls: list[tuple[str, tuple[str, ...], str | None]] = []

    class FakeResolver:
        def __init__(self, root: str | Path) -> None:
            roots.append(root)

        def resolve(
            self,
            name: str,
            versions: Sequence[str],
            path: str | None = None,
        ) -> ResolutionResult:
            calls.append((name, tuple(versions), path))
            return ResolutionResult(
                name="source",
                version="custom",
                location=installed,
                path=resolved,
                verification_level="full",
            )

    monkeypatch.setattr(cli, "Resolver", FakeResolver)

    status = main(
        [
            "resolve",
            "--root",
            str(root),
            "--name",
            "source",
            "--version",
            "custom",
            "--version",
            "2",
            "--version",
            "10",
            "--path",
            "data/result.txt",
        ]
    )

    captured = capsys.readouterr()
    assert status == 0
    assert roots == [str(root)]
    assert calls == [("source", ("custom", "2", "10"), "data/result.txt")]
    assert captured.out == f"{resolved}\n"
    assert captured.err == ""


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("missing-declaration", 6),
        ("invalid-declaration", 2),
        ("missing-stage", 3),
        ("missing-metadata", 3),
        ("malformed-metadata", 2),
        ("missing-output", 3),
        ("file-type-mismatch", 4),
        ("directory-type-mismatch", 4),
        ("no-installation", 3),
        ("missing-requested-path", 3),
        ("publication-conflict", 5),
    ],
)
def test_failure_codes_and_clean_stdout(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    failure: str,
    expected: int,
) -> None:
    root = tmp_path / "root"
    if failure in {"missing-declaration", "invalid-declaration"}:
        definition = tmp_path / "definition.json"
        if failure == "invalid-declaration":
            definition.write_text("{}", encoding="utf-8")
        arguments = ["fetch", "--definition", str(definition), "--root", str(root)]
    elif failure in {"no-installation", "missing-requested-path"}:
        if failure == "missing-requested-path":
            install(root)
        arguments = [
            "resolve",
            "--root",
            str(root),
            "--name",
            "source",
            "--version",
            "1",
        ]
        if failure == "missing-requested-path":
            arguments.extend(["--path", "missing.txt"])
    else:
        if failure == "missing-stage":
            stage = tmp_path / "missing-stage"
        else:
            stage = make_stage(root)
        selector = ["--file", "standalone.txt"]
        if failure == "missing-metadata":
            (stage / "stage.json").unlink()
        elif failure == "malformed-metadata":
            (stage / "stage.json").write_text("{", encoding="utf-8")
        elif failure == "missing-output":
            (stage / "outputs" / "standalone.txt").unlink()
        elif failure == "file-type-mismatch":
            selector = ["--file", "data"]
        elif failure == "directory-type-mismatch":
            selector = ["--directory", "standalone.txt"]
        elif failure == "publication-conflict":
            install(root)
            (stage / "outputs" / "standalone.txt").write_bytes(b"different")
            selector.extend(["--directory", "data"])
        arguments = ["publish", "--stage", str(stage), *selector]

    status = main(arguments)

    assert_failure_output(capsys, status, expected)


def test_corrupt_preferred_installation_does_not_fall_back(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "root"
    preferred = install(root, "2")
    fallback = install(root, "1")
    output = preferred / "data" / "result.txt"
    output.write_bytes(b"x" * len(b"published output"))

    status = main(
        [
            "resolve",
            "--root",
            str(root),
            "--name",
            "source",
            "--version",
            "2",
            "--version",
            "1",
        ]
    )

    assert_failure_output(capsys, status, 4)
    assert (fallback / "data" / "result.txt").read_bytes() == b"published output"
    assert verify_managed_artifact(root, "source", "1").path == fallback


def test_publication_permission_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stage = make_stage(tmp_path / "root")

    def fail_publish(*args: object, **kwargs: object) -> None:
        raise PermissionError("simulated publication permission failure")

    monkeypatch.setattr(cli, "publish_stage", fail_publish)

    status = main(["publish", "--stage", str(stage), "--file", "standalone.txt"])

    diagnostic = assert_failure_output(capsys, status, 6)
    assert "simulated publication permission failure" in diagnostic
    assert stage.is_dir()


def test_publication_exception_notes_are_reported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stage = make_stage(tmp_path / "root")
    error = OSError("simulated publication failure")
    error.add_note("first retained workspace")
    error.add_note("second retained workspace")

    def fail_publish(*args: object, **kwargs: object) -> None:
        raise error

    monkeypatch.setattr(cli, "publish_stage", fail_publish)

    status = main(["publish", "--stage", str(stage), "--file", "standalone.txt"])

    diagnostic = assert_failure_output(capsys, status, 6)
    assert "simulated publication failure" in diagnostic
    assert "first retained workspace" in diagnostic
    assert "second retained workspace" in diagnostic


@pytest.mark.parametrize("command", ["publish", "resolve"])
def test_record_matches_emitted_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    root = tmp_path / "root"
    record = tmp_path / "record.json"
    if command == "publish":
        stage = make_stage(root)
        arguments = [
            "publish",
            "--stage",
            str(stage),
            "--file",
            "standalone.txt",
            "--directory",
            "data",
        ]
    else:
        install(root)
        arguments = [
            "resolve",
            "--root",
            str(root),
            "--name",
            "source",
            "--version",
            "1",
            "--path",
            "data/result.txt",
        ]

    status = main([*arguments, "--record", str(record), "--json"])

    captured = capsys.readouterr()
    assert status == 0
    assert json.loads(record.read_text(encoding="utf-8")) == json.loads(captured.out)
    assert captured.err == ""
    verify_managed_artifact(root, "source", "1")


@pytest.mark.parametrize("command", ["publish", "resolve"])
@pytest.mark.parametrize("failure", ["existing", "missing-parent", "inside-root"])
def test_record_destination_failures(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: str,
    failure: str,
) -> None:
    root = tmp_path / "root"
    if command == "publish":
        stage = make_stage(root)
        arguments = [
            "publish",
            "--stage",
            str(stage),
            "--file",
            "standalone.txt",
            "--directory",
            "data",
        ]
        before = None
    else:
        install(root)
        before = verify_managed_artifact(root, "source", "1")
        arguments = [
            "resolve",
            "--root",
            str(root),
            "--name",
            "source",
            "--version",
            "1",
        ]

    if failure == "existing":
        record = tmp_path / "existing.json"
        record.write_bytes(b"existing record bytes")
    elif failure == "missing-parent":
        record = tmp_path / "missing-parent" / "record.json"
    else:
        record = root / "record.json"

    status = main([*arguments, "--record", str(record), "--json"])

    assert_failure_output(capsys, status, 6)
    if failure == "existing":
        assert record.read_bytes() == b"existing record bytes"
    elif failure == "missing-parent":
        assert not record.parent.exists()
    else:
        assert not record.exists()
    if before is not None:
        assert verify_managed_artifact(root, "source", "1") == before


def test_record_failure_after_publication_preserves_installation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "root"
    stage = make_stage(root)
    record = tmp_path / "record.json"
    error = PermissionError("simulated record permission failure")

    def fail_record(*args: object, **kwargs: object) -> None:
        raise error

    monkeypatch.setattr(cli, "write_record", fail_record)

    status = main(
        [
            "publish",
            "--stage",
            str(stage),
            "--file",
            "standalone.txt",
            "--directory",
            "data",
            "--record",
            str(record),
        ]
    )

    diagnostic = assert_failure_output(capsys, status, 6)
    assert "publication succeeded" in diagnostic.lower()
    assert "simulated record permission failure" in diagnostic
    assert not stage.exists()
    assert not record.exists()
    verified = verify_managed_artifact(root, "source", "1")
    assert verified.path == root / "source" / "1"
    assert verified.verification_level == "full"


def test_cleanup_failure_after_publication_preserves_installation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "root"
    stage = make_stage(root)
    real_rmtree = publication.shutil.rmtree

    def selective_rmtree(path: str | os.PathLike[str]) -> None:
        if Path(path) == stage:
            raise PermissionError("simulated stage cleanup failure")
        real_rmtree(path)

    monkeypatch.setattr(publication.shutil, "rmtree", selective_rmtree)

    status = main(
        [
            "publish",
            "--stage",
            str(stage),
            "--file",
            "standalone.txt",
            "--directory",
            "data",
        ]
    )

    diagnostic = assert_failure_output(capsys, status, 6)
    assert "publication succeeded" in diagnostic.lower()
    assert "simulated stage cleanup failure" in diagnostic
    assert stage.is_dir()
    verified = verify_managed_artifact(root, "source", "1")
    assert verified.path == root / "source" / "1"
    assert verified.verification_level == "full"
