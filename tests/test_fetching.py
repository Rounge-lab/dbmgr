import hashlib
import io
import json
import os
import socket
import threading
import traceback
from collections.abc import Callable, Iterator
from copy import deepcopy
from dataclasses import dataclass, field
from http.client import HTTPMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import TracebackType
from typing import IO, NoReturn, cast
from urllib.request import Request

import pytest

import dbmgr.fetching as fetching
from dbmgr.definition import DefinitionValidationError
from dbmgr.fetching import FetchError, fetch, fetch_record
from dbmgr.publication import publish_stage
from dbmgr.storage import (
    StageResult,
    StorageValidationError,
    artifact_directory,
    create_stage,
)
from dbmgr.verification import VerificationError


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _definition(
    files: dict[str, bytes],
    urls: dict[str, str],
) -> dict[str, object]:
    return {
        "name": "test-source",
        "version": "1",
        "downloads": [
            {"path": path, "url": urls[path], "sha256": _sha256(data)}
            for path, data in files.items()
        ],
    }


def _write_file(root: Path, relative: str, data: bytes) -> None:
    destination = root / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(data)


def _read_metadata(stage: Path) -> dict[str, object]:
    return cast(
        dict[str, object],
        json.loads((stage / "stage.json").read_text(encoding="utf-8")),
    )


def _assert_no_temporary_files(stage: Path) -> None:
    assert list(stage.rglob(".dbmgr-fetch-*")) == []


def _snapshot(root: Path) -> tuple[dict[str, bytes], set[str]]:
    files: dict[str, bytes] = {}
    directories: set[str] = set()

    def visit(directory: Path) -> None:
        for child in directory.iterdir():
            relative = child.relative_to(root).as_posix()
            if child.is_symlink():
                continue
            if child.is_dir():
                directories.add(relative)
                visit(child)
            elif child.is_file():
                files[relative] = child.read_bytes()

    visit(root)
    return files, directories


def _forbid_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("network access or opener construction is forbidden")

    monkeypatch.setattr(fetching, "build_opener", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


def _forbid_stage_creation(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("stage creation is forbidden")

    monkeypatch.setattr(fetching, "create_stage", forbidden)


def _capture_stages(
    monkeypatch: pytest.MonkeyPatch,
    stages: list[Path],
    mutate: Callable[[Path], None] | None = None,
) -> None:
    def capture(definition: object, root: str | Path) -> StageResult:
        result = create_stage(definition, root)
        stages.append(result.path)
        if mutate is not None:
            mutate(result.path)
        return result

    monkeypatch.setattr(fetching, "create_stage", capture)


def _assert_retained_stage(error: BaseException, stage: Path) -> None:
    assert stage.is_absolute()
    assert stage.is_dir()
    assert any(
        f"retained stage: {stage}" in note
        for note in getattr(error, "__notes__", [])
    )


def _symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"symlink creation is unavailable: {error}")


def _install(
    definition: dict[str, object],
    root: Path,
    *,
    empty_directory: bool = False,
) -> Path:
    stage = create_stage(definition, root).path
    _write_file(stage / "outputs", "result.txt", b"published data")
    directories: tuple[str, ...] = ()
    if empty_directory:
        (stage / "outputs" / "tree" / "empty").mkdir(parents=True)
        directories = ("tree",)
    result = publish_stage(stage, files=("result.txt",), directories=directories)
    return result.path


@dataclass(frozen=True)
class Response:
    status: int = 200
    body: bytes = b""
    location: str | None = None
    content_length: int | None = None
    reason: str | None = None


@dataclass
class ServerState:
    responses: dict[str, Response] = field(default_factory=dict)
    requests: list[str] = field(default_factory=list)
    base_url: str = ""

    def url(self, path: str) -> str:
        return self.base_url + path


@pytest.fixture
def http_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[ServerState]:
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("NO_PROXY", "*")
    state = ServerState()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            state.requests.append(self.path)
            response = state.responses.get(self.path, Response(status=404))
            self.send_response(response.status, response.reason)
            length = (
                len(response.body)
                if response.content_length is None
                else response.content_length
            )
            self.send_header("Content-Length", str(length))
            if response.location is not None:
                self.send_header("Location", response.location)
            self.end_headers()
            self.wfile.write(response.body)
            self.wfile.flush()
            if length > len(response.body):
                self.close_connection = True

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state.base_url = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_download_and_record(tmp_path: Path, http_server: ServerState) -> None:
    files = {"data/first": b"first bytes", "data/second": b"second bytes"}
    http_server.responses.update(
        {
            "/first": Response(body=files["data/first"]),
            "/second": Response(body=files["data/second"]),
        }
    )
    definition = _definition(
        files,
        {
            "data/second": http_server.url("/second"),
            "data/first": http_server.url("/first"),
        },
    )
    original = deepcopy(definition)
    root = tmp_path / "root"

    result = fetch(definition, root)

    assert result.status == "staged"
    assert result.name == "test-source"
    assert result.version == "1"
    assert result.stage is not None
    stage = result.stage
    assert stage.is_absolute()
    assert stage.parent == root / ".staging"
    assert result.location is None
    assert http_server.requests == ["/first", "/second"]
    for relative, data in files.items():
        assert (stage / "inputs" / relative).read_bytes() == data
    assert list((stage / "outputs").iterdir()) == []
    assert list((stage / "scratch").iterdir()) == []
    assert _read_metadata(stage) == {
        "schema_version": 2,
        "declaration": original,
        "install_root": str(root),
    }
    assert definition == original
    assert fetch_record(result) == {
        "schema_version": 1,
        "status": "staged",
        "name": "test-source",
        "version": "1",
        "stage": str(stage),
        "location": None,
    }
    assert not (stage / "manifest.json").exists()
    assert not (stage / "receipt.json").exists()
    _assert_no_temporary_files(stage)


def test_matching_installed_declaration_is_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition = _definition(
        {"data/source": b"source"}, {"data/source": "https://example.org/source"}
    )
    root = tmp_path / "root"
    installed = _install(definition, root)
    before = _snapshot(root)
    _forbid_network(monkeypatch)
    _forbid_stage_creation(monkeypatch)

    result = fetch(definition, root)

    assert result.status == "already_exists"
    assert result.name == "test-source"
    assert result.version == "1"
    assert result.stage is None
    assert result.location == installed
    assert fetch_record(result) == {
        "schema_version": 1,
        "status": "already_exists",
        "name": "test-source",
        "version": "1",
        "stage": None,
        "location": str(installed),
    }
    assert _snapshot(root) == before


def test_reuse_ignores_mapping_key_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition = _definition(
        {"first": b"first", "second": b"second"},
        {
            "first": "https://example.org/first",
            "second": "https://example.org/second",
        },
    )
    root = tmp_path / "root"
    installed = _install(definition, root)
    downloads = cast(list[dict[str, object]], definition["downloads"])
    reordered = {
        "downloads": [
            {"sha256": entry["sha256"], "url": entry["url"], "path": entry["path"]}
            for entry in downloads
        ],
        "version": definition["version"],
        "name": definition["name"],
    }
    before = _snapshot(root)
    _forbid_network(monkeypatch)
    _forbid_stage_creation(monkeypatch)

    result = fetch(reordered, root)

    assert result.status == "already_exists"
    assert result.stage is None
    assert result.location == installed
    assert _snapshot(root) == before


@pytest.mark.parametrize("change", ["url", "checksum", "order"])
def test_different_installed_declaration_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    definition = _definition(
        {"first": b"first", "second": b"second"},
        {
            "first": "https://example.org/first",
            "second": "https://example.org/second",
        },
    )
    root = tmp_path / "root"
    _install(definition, root)
    requested = deepcopy(definition)
    downloads = cast(list[dict[str, object]], requested["downloads"])
    if change == "url":
        downloads[0]["url"] = "https://example.org/different"
    elif change == "checksum":
        downloads[0]["sha256"] = "0" * 64
    else:
        downloads.reverse()
    before = _snapshot(root)
    _forbid_network(monkeypatch)
    _forbid_stage_creation(monkeypatch)

    with pytest.raises(StorageValidationError, match="declaration differs"):
        fetch(requested, root)

    assert _snapshot(root) == before


@pytest.mark.parametrize(
    "corruption",
    [
        "missing-manifest",
        "invalid-json",
        "duplicate-keys",
        "old-schema",
        "missing-file",
        "changed-file",
        "unexpected-file",
        "unexpected-directory",
        "missing-empty-directory",
        "wrong-name",
        "wrong-version",
        "stage-metadata",
        "receipt",
        "manifest-symlink",
        "file-symlink",
        "fifo",
    ],
)
def test_corrupt_installation_is_not_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, corruption: str
) -> None:
    definition = _definition(
        {"input": b"input"}, {"input": "https://example.org/input"}
    )
    root = tmp_path / "root"
    installed = _install(definition, root, empty_directory=True)
    manifest = installed / "manifest.json"
    published = installed / "result.txt"
    if corruption == "missing-manifest":
        manifest.unlink()
    elif corruption == "invalid-json":
        manifest.write_text("{", encoding="utf-8")
    elif corruption == "duplicate-keys":
        manifest.write_text(
            '{"schema_version":2,"schema_version":2}', encoding="utf-8"
        )
    elif corruption in ("old-schema", "wrong-name", "wrong-version"):
        data = json.loads(manifest.read_text(encoding="utf-8"))
        if corruption == "old-schema":
            data["schema_version"] = 1
        elif corruption == "wrong-name":
            data["declaration"]["name"] = "different"
        else:
            data["declaration"]["version"] = "different"
        manifest.write_text(json.dumps(data), encoding="utf-8")
    elif corruption == "missing-file":
        published.unlink()
    elif corruption == "changed-file":
        published.write_bytes(b"x" * len(b"published data"))
    elif corruption == "unexpected-file":
        (installed / "unexpected").write_bytes(b"unexpected")
    elif corruption == "unexpected-directory":
        (installed / "unexpected").mkdir()
    elif corruption == "missing-empty-directory":
        (installed / "tree" / "empty").rmdir()
    elif corruption == "stage-metadata":
        (installed / "stage.json").write_text("{}", encoding="utf-8")
    elif corruption == "receipt":
        (installed / "receipt.json").write_text("{}", encoding="utf-8")
    elif corruption == "manifest-symlink":
        target = tmp_path / "manifest-target"
        target.write_bytes(manifest.read_bytes())
        manifest.unlink()
        _symlink(manifest, target)
    elif corruption == "file-symlink":
        target = tmp_path / "file-target"
        target.write_bytes(published.read_bytes())
        published.unlink()
        _symlink(published, target)
    elif corruption == "fifo":
        mkfifo = getattr(os, "mkfifo", None)
        if mkfifo is None:
            pytest.skip("FIFO creation is unavailable")
        try:
            mkfifo(installed / "fifo")
        except (NotImplementedError, OSError) as error:
            pytest.skip(f"FIFO creation is unavailable: {error}")

    before = _snapshot(root)
    _forbid_network(monkeypatch)
    _forbid_stage_creation(monkeypatch)

    with pytest.raises(VerificationError):
        fetch(definition, root)

    assert _snapshot(root) == before


def test_corruption_takes_precedence_over_declaration_difference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition = _definition(
        {"input": b"input"}, {"input": "https://example.org/input"}
    )
    root = tmp_path / "root"
    installed = _install(definition, root)
    (installed / "result.txt").unlink()
    requested = deepcopy(definition)
    downloads = cast(list[dict[str, object]], requested["downloads"])
    downloads[0]["url"] = "https://example.org/different"
    before = _snapshot(root)
    _forbid_network(monkeypatch)
    _forbid_stage_creation(monkeypatch)

    with pytest.raises(VerificationError):
        fetch(requested, root)

    assert _snapshot(root) == before


def test_download_transform_and_publish(
    tmp_path: Path, http_server: ServerState
) -> None:
    root = tmp_path / "root"
    data = b"source data"
    http_server.responses["/source"] = Response(body=data)
    definition = _definition(
        {"data/source": data}, {"data/source": http_server.url("/source")}
    )

    result = fetch(definition, root)

    assert result.stage is not None
    stage = result.stage
    transformed = (stage / "inputs" / "data/source").read_bytes().upper()
    _write_file(stage / "outputs", "result.txt", transformed)
    _write_file(stage / "scratch", "temporary.txt", b"temporary")
    publication = publish_stage(stage, files=("result.txt",))
    installed = artifact_directory(root, "test-source", "1")

    assert publication.path == installed
    assert (installed / "result.txt").read_bytes() == transformed
    assert not (installed / "inputs").exists()
    assert not (installed / "data").exists()
    assert not (installed / "scratch").exists()
    assert not (installed / "stage.json").exists()
    assert not (installed / "receipt.json").exists()
    assert not stage.exists()


def test_fetch_creates_unique_stages(
    tmp_path: Path, http_server: ServerState
) -> None:
    http_server.responses["/source"] = Response(body=b"source")
    definition = _definition(
        {"source": b"source"}, {"source": http_server.url("/source")}
    )
    root = tmp_path / "root"

    first = fetch(definition, root)
    second = fetch(definition, root)

    assert first.stage is not None
    assert second.stage is not None
    assert first.stage != second.stage
    assert (first.stage / "inputs" / "source").read_bytes() == b"source"
    assert (second.stage / "inputs" / "source").read_bytes() == b"source"
    assert http_server.requests == ["/source", "/source"]


@pytest.mark.parametrize(
    ("response", "error_type"),
    [
        (Response(status=503, body=b"SECRET", reason="SECRET"), FetchError),
        (Response(status=404, body=b"SECRET", reason="SECRET"), FetchError),
        (Response(body=b"wrong SECRET"), VerificationError),
        (Response(body=b"short SECRET", content_length=100), FetchError),
    ],
    ids=["http-503", "http-404", "checksum", "truncated"],
)
def test_single_download_failures_are_retained_and_redacted(
    tmp_path: Path,
    http_server: ServerState,
    monkeypatch: pytest.MonkeyPatch,
    response: Response,
    error_type: type[Exception],
) -> None:
    request_path = "/source?token=SECRET"
    http_server.responses[request_path] = response
    url = http_server.url(request_path)
    definition = _definition({"data/source": b"expected"}, {"data/source": url})
    stages: list[Path] = []
    _capture_stages(monkeypatch, stages)

    with pytest.raises(error_type) as error:
        fetch(definition, tmp_path / "root")

    assert len(stages) == 1
    stage = stages[0]
    _assert_retained_stage(error.value, stage)
    assert not (stage / "inputs" / "data/source").exists()
    _assert_no_temporary_files(stage)
    assert http_server.requests == [request_path]
    diagnostics = [str(error.value), *getattr(error.value, "__notes__", [])]
    assert all("SECRET" not in item and url not in item for item in diagnostics)
    if error_type is FetchError:
        formatted = "".join(traceback.format_exception(error.value))
        assert "SECRET" not in formatted
        assert url not in formatted


def test_multiple_download_failure_and_fresh_retry(
    tmp_path: Path, http_server: ServerState, monkeypatch: pytest.MonkeyPatch
) -> None:
    http_server.responses.update(
        {
            "/first": Response(body=b"first"),
            "/second": Response(status=503),
        }
    )
    definition = _definition(
        {"data/first": b"first", "data/second": b"second"},
        {
            "data/first": http_server.url("/first"),
            "data/second": http_server.url("/second"),
        },
    )
    root = tmp_path / "root"
    stages: list[Path] = []
    _capture_stages(monkeypatch, stages)

    with pytest.raises(FetchError) as error:
        fetch(definition, root)

    assert len(stages) == 1
    failed_stage = stages[0]
    _assert_retained_stage(error.value, failed_stage)
    assert (failed_stage / "inputs" / "data/first").read_bytes() == b"first"
    assert not (failed_stage / "inputs" / "data/second").exists()
    _assert_no_temporary_files(failed_stage)
    before = _snapshot(failed_stage)
    http_server.responses["/second"] = Response(body=b"second")

    result = fetch(definition, root)

    assert result.stage is not None
    assert result.stage != failed_stage
    assert (result.stage / "inputs" / "data/first").read_bytes() == b"first"
    assert (result.stage / "inputs" / "data/second").read_bytes() == b"second"
    assert http_server.requests == ["/first", "/second", "/first", "/second"]
    assert _snapshot(failed_stage) == before
    _assert_no_temporary_files(result.stage)


def test_relative_redirect(tmp_path: Path, http_server: ServerState) -> None:
    http_server.responses.update(
        {
            "/redirect": Response(status=302, location="/target"),
            "/target": Response(body=b"ok"),
        }
    )
    definition = _definition(
        {"data/source": b"ok"}, {"data/source": http_server.url("/redirect")}
    )

    result = fetch(definition, tmp_path / "root")

    assert result.stage is not None
    assert (result.stage / "inputs" / "data/source").read_bytes() == b"ok"
    assert http_server.requests == ["/redirect", "/target"]
    _assert_no_temporary_files(result.stage)


@pytest.mark.parametrize("target_kind", ["credentials", "file", "loop"])
def test_failed_redirects_are_safe(
    tmp_path: Path,
    http_server: ServerState,
    monkeypatch: pytest.MonkeyPatch,
    target_kind: str,
) -> None:
    if target_kind == "credentials":
        target = (
            http_server.base_url.replace("http://", "http://user:SECRET@") + "/target"
        )
    elif target_kind == "file":
        target = "file:///SECRET"
    else:
        target = "/redirect"
    http_server.responses["/redirect"] = Response(status=302, location=target)
    url = http_server.url("/redirect")
    definition = _definition({"data/source": b"ok"}, {"data/source": url})
    stages: list[Path] = []
    _capture_stages(monkeypatch, stages)

    with pytest.raises(FetchError) as error:
        fetch(definition, tmp_path / "root")

    assert len(stages) == 1
    stage = stages[0]
    _assert_retained_stage(error.value, stage)
    formatted = "".join(traceback.format_exception(error.value))
    assert "SECRET" not in formatted
    assert url not in formatted
    assert target not in formatted
    assert "/target" not in http_server.requests
    if target_kind != "loop":
        assert http_server.requests == ["/redirect"]
    assert not (stage / "inputs" / "data/source").exists()
    _assert_no_temporary_files(stage)


@pytest.mark.parametrize("character", [" ", "\t", "\n", "\x01"])
def test_redirect_rejects_raw_whitespace_and_controls(character: str) -> None:
    handler = fetching._SafeRedirectHandler()
    headers = HTTPMessage()
    headers["Location"] = f"/tar{character}get"

    with pytest.raises(fetching._UnsafeRedirectError):
        handler.http_error_302(
            Request("https://example.org/source"),
            io.BytesIO(),
            302,
            "redirect",
            headers,
        )


def test_temporary_creation_failure(
    tmp_path: Path, http_server: ServerState, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition = _definition(
        {"data/source": b"ok"}, {"data/source": http_server.url("/source")}
    )
    stages: list[Path] = []
    _capture_stages(monkeypatch, stages)

    def fail(*args: object, **kwargs: object) -> NoReturn:
        raise OSError("simulated temporary creation failure")

    monkeypatch.setattr(fetching.tempfile, "mkstemp", fail)
    with pytest.raises(OSError, match="simulated temporary creation failure") as error:
        fetch(definition, tmp_path / "root")

    assert len(stages) == 1
    _assert_retained_stage(error.value, stages[0])
    assert http_server.requests == []
    assert not (stages[0] / "inputs" / "data/source").exists()
    _assert_no_temporary_files(stages[0])


class _FailingWriteStream:
    def __init__(self, stream: IO[bytes]) -> None:
        self.stream = stream

    def __enter__(self) -> "_FailingWriteStream":
        self.stream.__enter__()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None:
        return self.stream.__exit__(exc_type, exc_value, traceback)

    def write(self, data: bytes) -> NoReturn:
        raise OSError("simulated write failure")


def test_local_write_failure(
    tmp_path: Path, http_server: ServerState, monkeypatch: pytest.MonkeyPatch
) -> None:
    http_server.responses["/source"] = Response(body=b"ok")
    definition = _definition(
        {"data/source": b"ok"}, {"data/source": http_server.url("/source")}
    )
    stages: list[Path] = []
    _capture_stages(monkeypatch, stages)
    original_fdopen = fetching.os.fdopen

    def failing_fdopen(descriptor: int, mode: str) -> _FailingWriteStream:
        return _FailingWriteStream(cast(IO[bytes], original_fdopen(descriptor, mode)))

    monkeypatch.setattr(fetching.os, "fdopen", failing_fdopen)
    with pytest.raises(OSError, match="simulated write failure") as error:
        fetch(definition, tmp_path / "root")

    assert len(stages) == 1
    _assert_retained_stage(error.value, stages[0])
    assert http_server.requests == ["/source"]
    assert not (stages[0] / "inputs" / "data/source").exists()
    _assert_no_temporary_files(stages[0])


def test_rename_failure(
    tmp_path: Path, http_server: ServerState, monkeypatch: pytest.MonkeyPatch
) -> None:
    http_server.responses["/source"] = Response(body=b"ok")
    definition = _definition(
        {"data/source": b"ok"}, {"data/source": http_server.url("/source")}
    )
    stages: list[Path] = []
    _capture_stages(monkeypatch, stages)

    def fail(*args: object, **kwargs: object) -> NoReturn:
        raise OSError("simulated rename failure")

    monkeypatch.setattr(fetching.os, "rename", fail)
    with pytest.raises(OSError, match="simulated rename failure") as error:
        fetch(definition, tmp_path / "root")

    assert len(stages) == 1
    _assert_retained_stage(error.value, stages[0])
    assert http_server.requests == ["/source"]
    assert not (stages[0] / "inputs" / "data/source").exists()
    _assert_no_temporary_files(stages[0])


def test_destination_appears_during_transfer(
    tmp_path: Path, http_server: ServerState, monkeypatch: pytest.MonkeyPatch
) -> None:
    http_server.responses["/source"] = Response(body=b"ok")
    definition = _definition(
        {"data/source": b"ok"}, {"data/source": http_server.url("/source")}
    )
    stages: list[Path] = []
    _capture_stages(monkeypatch, stages)
    original_download = fetching._download

    def competing_download(
        opener: fetching.OpenerDirector, url: str, descriptor: int
    ) -> tuple[int, str]:
        result = original_download(opener, url, descriptor)
        _write_file(stages[0] / "inputs", "data/source", b"competing")
        return result

    monkeypatch.setattr(fetching, "_download", competing_download)
    with pytest.raises(FileExistsError, match="data/source") as error:
        fetch(definition, tmp_path / "root")

    assert len(stages) == 1
    _assert_retained_stage(error.value, stages[0])
    assert http_server.requests == ["/source"]
    assert (stages[0] / "inputs" / "data/source").read_bytes() == b"competing"
    _assert_no_temporary_files(stages[0])


def test_cleanup_failure_preserves_original_cause(
    tmp_path: Path, http_server: ServerState, monkeypatch: pytest.MonkeyPatch
) -> None:
    http_server.responses["/source"] = Response(body=b"ok")
    definition = _definition(
        {"data/source": b"ok"}, {"data/source": http_server.url("/source")}
    )
    stages: list[Path] = []
    _capture_stages(monkeypatch, stages)
    original_unlink = Path.unlink
    rename_error = OSError("simulated rename failure")

    def fail_rename(*args: object, **kwargs: object) -> NoReturn:
        raise rename_error

    def fail_temporary_unlink(path: Path, missing_ok: bool = False) -> None:
        if path.name.startswith(".dbmgr-fetch-"):
            raise OSError("simulated cleanup failure")
        original_unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as patches:
        patches.setattr(fetching.os, "rename", fail_rename)
        patches.setattr(Path, "unlink", fail_temporary_unlink)
        with pytest.raises(OSError, match="simulated cleanup failure") as error:
            fetch(definition, tmp_path / "root")

    assert len(stages) == 1
    _assert_retained_stage(error.value, stages[0])
    assert error.value.__cause__ is rename_error
    assert http_server.requests == ["/source"]
    assert not (stages[0] / "inputs" / "data/source").exists()
    retained = list(stages[0].rglob(".dbmgr-fetch-*"))
    assert len(retained) == 1
    retained[0].unlink()
    _assert_no_temporary_files(stages[0])


@pytest.mark.parametrize(
    "mutation",
    [
        "name",
        "version",
        "empty-downloads",
        "duplicate-path",
        "file-ancestor",
        "absolute-path",
        "traversal-path",
        "backslash-path",
        "checksum",
        "credentials",
        "control-url",
        "unknown-root-field",
        "unknown-download-field",
    ],
)
def test_invalid_declarations_fail_before_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    definition = _definition(
        {"data/source": b"source"}, {"data/source": "https://example.org/source"}
    )
    downloads = cast(list[dict[str, object]], definition["downloads"])
    if mutation == "name":
        definition["name"] = "../invalid"
    elif mutation == "version":
        definition["version"] = ""
    elif mutation == "empty-downloads":
        definition["downloads"] = []
    elif mutation == "duplicate-path":
        downloads.append(deepcopy(downloads[0]))
    elif mutation == "file-ancestor":
        entry = deepcopy(downloads[0])
        entry["path"] = "data/source/child"
        downloads.append(entry)
    elif mutation == "absolute-path":
        downloads[0]["path"] = "/absolute"
    elif mutation == "traversal-path":
        downloads[0]["path"] = "data/../escape"
    elif mutation == "backslash-path":
        downloads[0]["path"] = "data\\source"
    elif mutation == "checksum":
        downloads[0]["sha256"] = "A" * 64
    elif mutation == "credentials":
        downloads[0]["url"] = "https://user:password@example.org/source"
    elif mutation == "control-url":
        downloads[0]["url"] = "https://example.org/\x01source"
    elif mutation == "unknown-root-field":
        definition["unknown"] = True
    elif mutation == "unknown-download-field":
        downloads[0]["unknown"] = True
    root = tmp_path / "root"
    _forbid_network(monkeypatch)

    with pytest.raises(DefinitionValidationError):
        fetch(definition, root)

    assert not root.exists()


@pytest.mark.parametrize("name", ["manifest.json", "stage.json", "receipt.json"])
def test_metadata_names_are_valid_input_paths(
    tmp_path: Path, http_server: ServerState, name: str
) -> None:
    http_server.responses["/input"] = Response(body=b"input")
    definition = _definition({name: b"input"}, {name: http_server.url("/input")})

    result = fetch(definition, tmp_path / "root")

    assert result.stage is not None
    assert (result.stage / "inputs" / name).read_bytes() == b"input"
    assert http_server.requests == ["/input"]


@pytest.mark.parametrize("kind", ["empty", "nul", "dot", "parent"])
def test_invalid_roots_fail_before_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    definition = _definition(
        {"input": b"input"}, {"input": "https://example.org/input"}
    )
    monkeypatch.chdir(tmp_path)
    if kind == "empty":
        root = ""
    elif kind == "nul":
        root = "invalid\0root"
    elif kind == "dot":
        root = f"root{os.sep}.{os.sep}child"
    else:
        root = f"root{os.sep}..{os.sep}child"
    _forbid_network(monkeypatch)

    with pytest.raises(StorageValidationError):
        fetch(definition, root)

    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "kind",
    [
        "symlink-root",
        "dangling-root",
        "file-root",
        "symlink-name",
        "file-name",
        "symlink-version",
        "file-version",
    ],
)
def test_unsafe_managed_components_fail_without_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    definition = _definition(
        {"input": b"input"}, {"input": "https://example.org/input"}
    )
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    outside.mkdir()
    if kind == "symlink-root":
        _symlink(root, outside, directory=True)
    elif kind == "dangling-root":
        _symlink(root, tmp_path / "missing", directory=True)
    elif kind == "file-root":
        root.write_bytes(b"obstruction")
    elif kind in ("symlink-name", "file-name"):
        root.mkdir()
        name = root / "test-source"
        if kind == "symlink-name":
            _symlink(name, outside, directory=True)
        else:
            name.write_bytes(b"obstruction")
    else:
        name = root / "test-source"
        name.mkdir(parents=True)
        version = name / "1"
        if kind == "symlink-version":
            _symlink(version, outside, directory=True)
        else:
            version.write_bytes(b"obstruction")
    before = _snapshot(tmp_path)
    _forbid_network(monkeypatch)
    _forbid_stage_creation(monkeypatch)

    with pytest.raises(VerificationError):
        fetch(definition, root)

    assert _snapshot(tmp_path) == before
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize(
    "obstruction",
    ["symlink-inputs", "file-inputs", "symlink-parent", "file-parent"],
)
def test_generated_input_obstructions(
    tmp_path: Path,
    http_server: ServerState,
    monkeypatch: pytest.MonkeyPatch,
    obstruction: str,
) -> None:
    http_server.responses["/source"] = Response(body=b"ok")
    definition = _definition(
        {"data/source": b"ok"}, {"data/source": http_server.url("/source")}
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    stages: list[Path] = []

    def mutate(stage: Path) -> None:
        inputs = stage / "inputs"
        if obstruction == "symlink-inputs":
            inputs.rmdir()
            _symlink(inputs, outside, directory=True)
        elif obstruction == "file-inputs":
            inputs.rmdir()
            inputs.write_bytes(b"obstruction")
        elif obstruction == "symlink-parent":
            _symlink(inputs / "data", outside, directory=True)
        else:
            (inputs / "data").write_bytes(b"obstruction")

    _capture_stages(monkeypatch, stages, mutate)

    with pytest.raises(VerificationError) as error:
        fetch(definition, tmp_path / "root")

    assert len(stages) == 1
    _assert_retained_stage(error.value, stages[0])
    assert http_server.requests == []
    assert list(outside.iterdir()) == []
    _assert_no_temporary_files(stages[0])
