import hashlib
import json
import os
import shutil
import socket
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import TracebackType
from typing import IO, NoReturn, cast

import pytest

import dbmgr.fetching as fetching
from dbmgr.fetching import FetchError, fetch_record, fetch_stage
from dbmgr.identity import artifact_id
from dbmgr.publication import publish_stage
from dbmgr.storage import StorageValidationError, artifact_directory, create_stage
from dbmgr.verification import VerificationError, verify_stage


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _source_specification(files: dict[str, bytes]) -> dict[str, object]:
    return {
        "schema_version": 1,
        "kind": "source",
        "name": "test-source",
        "release": "1",
        "files": [
            {
                "path": path,
                "sha256": _sha256(data),
                "checksum_origin": "upstream",
            }
            for path, data in files.items()
        ],
        "outputs": {
            "tool_path": {"path": "data", "type": "directory"},
            "required": [{"path": path, "type": "file"} for path in files],
        },
    }


def _create_source_stage(
    root: Path,
    files: dict[str, bytes],
    urls: dict[str, list[str]] | None = None,
) -> Path:
    specification = _source_specification(files)
    source_id = artifact_id(specification)
    entry: dict[str, object] = {"specification": specification}
    if urls is not None:
        entry["acquisition"] = {
            "files": [{"path": path, "urls": mirrors} for path, mirrors in urls.items()]
        }
    lockfile: dict[str, object] = {
        "schema_version": 1,
        "artifacts": {source_id: entry},
        "requirements": {"source": {"acceptable": [source_id]}},
    }
    return create_stage(lockfile, source_id, root).path


def _write_existing(stage: Path, relative: str, data: bytes) -> None:
    destination = stage / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(data)


def _read_metadata(stage: Path) -> dict[str, object]:
    return cast(
        dict[str, object],
        json.loads((stage / "stage.json").read_text(encoding="utf-8")),
    )


def _write_metadata(stage: Path, metadata: dict[str, object]) -> None:
    (stage / "stage.json").write_text(
        json.dumps(metadata, sort_keys=True, ensure_ascii=False, allow_nan=False)
        + "\n",
        encoding="utf-8",
    )


def _assert_no_temporary_files(stage: Path) -> None:
    assert list(stage.rglob(".dbmgr-fetch-*")) == []


def _snapshot(stage: Path) -> tuple[dict[str, bytes], set[str]]:
    files: dict[str, bytes] = {}
    directories: set[str] = set()

    def visit(directory: Path) -> None:
        for child in directory.iterdir():
            relative = child.relative_to(stage).as_posix()
            if child.is_symlink():
                continue
            if child.is_dir():
                directories.add(relative)
                visit(child)
            elif child.is_file():
                files[relative] = child.read_bytes()

    visit(stage)
    return files, directories


def _forbid_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("network access or opener construction is forbidden")

    monkeypatch.setattr(fetching, "build_opener", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


def _symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"symlink creation is unavailable: {error}")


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
            "/second": Response(body=b"second bytes"),
        }
    )
    stage = _create_source_stage(
        tmp_path.resolve() / "root",
        files,
        {
            "data/second": [http_server.url("/second")],
            "data/first": [http_server.url("/first")],
        },
    )
    metadata_bytes = (stage / "stage.json").read_bytes()
    source_id = cast(str, _read_metadata(stage)["artifact_id"])

    result = fetch_stage(stage)

    assert http_server.requests == ["/first", "/second"]
    assert result.path == stage.absolute()
    assert result.artifact_id == source_id
    expected_files: list[dict[str, object]] = []
    for entry, (relative, data) in zip(result.files, files.items(), strict=True):
        assert (stage / relative).read_bytes() == data
        assert entry.path == relative
        assert entry.size == len(data)
        assert entry.sha256 == _sha256(data)
        assert entry.status == "downloaded"
        expected_files.append(
            {
                "path": relative,
                "size": len(data),
                "sha256": _sha256(data),
                "status": "downloaded",
            }
        )
    assert fetch_record(result) == {
        "schema_version": 1,
        "artifact_id": source_id,
        "path": str(stage.absolute()),
        "files": expected_files,
    }
    assert (stage / "stage.json").read_bytes() == metadata_bytes
    assert not (stage / "manifest.json").exists()
    assert not (stage / "receipt.json").exists()
    _assert_no_temporary_files(stage)


def test_existing_files_need_no_acquisition_or_opener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {"data/first": b"first", "data/second": b"second"}
    stage = _create_source_stage(tmp_path.resolve() / "root", files)
    for relative, data in files.items():
        _write_existing(stage, relative, data)
    _forbid_network(monkeypatch)

    result = fetch_stage(stage)

    assert [entry.status for entry in result.files] == ["existing", "existing"]
    assert [entry.sha256 for entry in result.files] == [
        _sha256(data) for data in files.values()
    ]
    _assert_no_temporary_files(stage)


def test_partial_acquisition_metadata(tmp_path: Path, http_server: ServerState) -> None:
    files = {"data/existing": b"existing", "data/download": b"download"}
    http_server.responses["/download"] = Response(body=b"download")
    stage = _create_source_stage(
        tmp_path.resolve() / "root",
        files,
        {"data/download": [http_server.url("/download")]},
    )
    _write_existing(stage, "data/existing", b"existing")

    result = fetch_stage(stage)

    assert [entry.status for entry in result.files] == ["existing", "downloaded"]
    assert (stage / "data/download").read_bytes() == b"download"
    assert http_server.requests == ["/download"]


def test_download_verify_and_publish(tmp_path: Path, http_server: ServerState) -> None:
    root = tmp_path.resolve() / "root"
    data = b"verified source"
    http_server.responses["/source"] = Response(body=data)
    stage = _create_source_stage(
        root, {"data/source": data}, {"data/source": [http_server.url("/source")]}
    )
    source_id = cast(str, _read_metadata(stage)["artifact_id"])

    fetch_stage(stage)
    verified = verify_stage(stage)

    assert [(entry.path, entry.size, entry.sha256) for entry in verified.inventory] == [
        ("data/source", len(data), _sha256(data))
    ]
    publish_stage(stage)
    assert (artifact_directory(root, source_id) / "data/source").read_bytes() == data


def test_existing_mismatch_is_preserved_without_request(
    tmp_path: Path, http_server: ServerState
) -> None:
    stage = _create_source_stage(
        tmp_path.resolve() / "root",
        {"data/source": b"expected"},
        {"data/source": [http_server.url("/source")]},
    )
    _write_existing(stage, "data/source", b"wrong")

    with pytest.raises(VerificationError, match="data/source.*checksum mismatch"):
        fetch_stage(stage)

    assert (stage / "data/source").read_bytes() == b"wrong"
    assert http_server.requests == []


def test_offline_existing_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = _create_source_stage(tmp_path.resolve() / "root", {"data/source": b"ok"})
    _write_existing(stage, "data/source", b"ok")
    _forbid_network(monkeypatch)

    result = fetch_stage(stage, offline=True)

    assert [entry.status for entry in result.files] == ["existing"]


def test_offline_missing_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stage = _create_source_stage(tmp_path.resolve() / "root", {"data/source": b"ok"})
    _forbid_network(monkeypatch)

    with pytest.raises(FileNotFoundError, match="data/source.*offline"):
        fetch_stage(stage, offline=True)

    assert not (stage / "data").exists()


def test_missing_acquisition(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stage = _create_source_stage(tmp_path.resolve() / "root", {"data/source": b"ok"})
    _forbid_network(monkeypatch)

    with pytest.raises(StorageValidationError, match="data/source.*acquisition"):
        fetch_stage(stage)

    assert not (stage / "data").exists()


@pytest.mark.parametrize(
    "first",
    [
        Response(status=503),
        Response(body=b"wrong"),
        Response(body=b"short", content_length=100),
    ],
    ids=["http-error", "checksum-mismatch", "truncated"],
)
def test_ordered_mirror_fallback(
    tmp_path: Path, http_server: ServerState, first: Response
) -> None:
    http_server.responses.update(
        {
            "/first": first,
            "/second": Response(body=b"correct"),
            "/third": Response(body=b"correct"),
        }
    )
    stage = _create_source_stage(
        tmp_path.resolve() / "root",
        {"data/source": b"correct"},
        {
            "data/source": [
                http_server.url("/first"),
                http_server.url("/second"),
                http_server.url("/third"),
            ]
        },
    )

    result = fetch_stage(stage)

    assert result.files[0].status == "downloaded"
    assert (stage / "data/source").read_bytes() == b"correct"
    assert http_server.requests == ["/first", "/second"]
    _assert_no_temporary_files(stage)


@pytest.mark.parametrize(
    ("responses", "error_type"),
    [
        ([Response(status=503), Response(status=404)], FetchError),
        ([Response(body=b"wrong"), Response(body=b"also wrong")], VerificationError),
        ([Response(body=b"wrong"), Response(status=503)], VerificationError),
    ],
    ids=["http-failures", "checksum-failures", "mixed-failures"],
)
def test_all_mirrors_fail_safely(
    tmp_path: Path,
    http_server: ServerState,
    responses: list[Response],
    error_type: type[Exception],
) -> None:
    paths = ["/first?token=SECRET", "/second?token=SECRET"]
    for path, response in zip(paths, responses, strict=True):
        http_server.responses[path] = Response(
            status=response.status,
            body=response.body + b"SECRET",
            reason="SECRET",
        )
    urls = [http_server.url(path) for path in paths]
    stage = _create_source_stage(
        tmp_path.resolve() / "root", {"data/source": b"correct"}, {"data/source": urls}
    )

    with pytest.raises(error_type) as error:
        fetch_stage(stage)

    message = str(error.value)
    assert "data/source" in message
    assert message.index("mirror 1") < message.index("mirror 2")
    assert "SECRET" not in message
    assert all(url not in message for url in urls)
    assert http_server.requests == paths
    assert not (stage / "data/source").exists()
    _assert_no_temporary_files(stage)


def test_multi_file_failure_and_retry(tmp_path: Path, http_server: ServerState) -> None:
    http_server.responses.update(
        {
            "/first": Response(body=b"first"),
            "/second": Response(status=503),
            "/backup": Response(status=404),
        }
    )
    stage = _create_source_stage(
        tmp_path.resolve() / "root",
        {"data/first": b"first", "data/second": b"second"},
        {
            "data/first": [http_server.url("/first")],
            "data/second": [http_server.url("/second"), http_server.url("/backup")],
        },
    )

    with pytest.raises(FetchError):
        fetch_stage(stage)

    assert (stage / "data/first").read_bytes() == b"first"
    assert not (stage / "data/second").exists()
    _assert_no_temporary_files(stage)
    http_server.responses["/second"] = Response(body=b"second")

    result = fetch_stage(stage)

    assert [entry.status for entry in result.files] == ["existing", "downloaded"]
    assert (stage / "data/second").read_bytes() == b"second"
    assert http_server.requests == ["/first", "/second", "/backup", "/second"]
    _assert_no_temporary_files(stage)


def test_relative_redirect(tmp_path: Path, http_server: ServerState) -> None:
    http_server.responses.update(
        {
            "/redirect": Response(status=302, location="/target"),
            "/target": Response(body=b"ok"),
        }
    )
    stage = _create_source_stage(
        tmp_path.resolve() / "root",
        {"data/source": b"ok"},
        {"data/source": [http_server.url("/redirect")]},
    )

    fetch_stage(stage)

    assert (stage / "data/source").read_bytes() == b"ok"
    assert http_server.requests == ["/redirect", "/target"]
    _assert_no_temporary_files(stage)


@pytest.mark.parametrize("target_kind", ["credentials", "file", "loop"])
def test_failed_redirects_are_safe(
    tmp_path: Path, http_server: ServerState, target_kind: str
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
    stage = _create_source_stage(
        tmp_path.resolve() / "root", {"data/source": b"ok"}, {"data/source": [url]}
    )

    with pytest.raises(FetchError) as error:
        fetch_stage(stage)

    assert "SECRET" not in str(error.value)
    assert url not in str(error.value)
    assert target not in str(error.value)
    assert "/target" not in http_server.requests
    if target_kind != "loop":
        assert http_server.requests == ["/redirect"]
    assert not (stage / "data/source").exists()
    _assert_no_temporary_files(stage)


@pytest.mark.parametrize(
    ("mutation", "error_type"),
    [
        ("missing-stage", FileNotFoundError),
        ("missing-metadata", FileNotFoundError),
        ("duplicate-keys", StorageValidationError),
        ("unknown-field", StorageValidationError),
        ("mismatched-id", StorageValidationError),
        ("invalid-acquisition", StorageValidationError),
        ("outside-staging", StorageValidationError),
        ("supplied-traversal", StorageValidationError),
        ("root-traversal", StorageValidationError),
    ],
)
def test_invalid_stage_before_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
    error_type: type[Exception],
) -> None:
    root = tmp_path.resolve() / "root"
    stage = _create_source_stage(root, {"data/source": b"ok"})
    supplied = stage
    metadata_path = stage / "stage.json"
    if mutation == "missing-stage":
        supplied = stage.parent / "missing"
    elif mutation == "missing-metadata":
        metadata_path.unlink()
    elif mutation == "duplicate-keys":
        metadata_path.write_text(
            '{"schema_version": 1, "schema_version": 1}', encoding="utf-8"
        )
    elif mutation == "outside-staging":
        supplied = root / stage.name
        shutil.copytree(stage, supplied)
    elif mutation == "supplied-traversal":
        supplied = stage.parent / ".." / ".staging" / stage.name
    else:
        metadata = _read_metadata(stage)
        if mutation == "unknown-field":
            metadata["unexpected"] = True
        elif mutation == "mismatched-id":
            metadata["artifact_id"] = "sha256:" + "0" * 64
        elif mutation == "invalid-acquisition":
            metadata["acquisition"] = {"files": "not a list"}
        elif mutation == "root-traversal":
            metadata["install_root"] = str(root / ".." / root.name)
        _write_metadata(stage, metadata)
    _forbid_network(monkeypatch)

    with pytest.raises(error_type):
        fetch_stage(supplied)


@pytest.mark.parametrize("name", ["manifest.json", "receipt.json"])
@pytest.mark.parametrize("is_directory", [False, True])
def test_publication_metadata_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, is_directory: bool
) -> None:
    stage = _create_source_stage(tmp_path.resolve() / "root", {"data/source": b"ok"})
    path = stage / name
    if is_directory:
        path.mkdir()
    else:
        path.write_bytes(b"")
    _forbid_network(monkeypatch)

    with pytest.raises(VerificationError):
        fetch_stage(stage)


@pytest.mark.parametrize("mutation", ["destination-directory", "parent-file"])
def test_wrong_destination_types_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    stage = _create_source_stage(tmp_path.resolve() / "root", {"data/source": b"ok"})
    if mutation == "destination-directory":
        (stage / "data/source").mkdir(parents=True)
    else:
        (stage / "data").write_bytes(b"not a directory")
    _forbid_network(monkeypatch)

    with pytest.raises(VerificationError):
        fetch_stage(stage)


@pytest.mark.parametrize(
    "invalid_path",
    [
        "/absolute",
        "data/../escape",
        "stage.json/file",
        "manifest.json",
        "receipt.json/file",
    ],
)
def test_invalid_specification_paths_do_not_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid_path: str
) -> None:
    stage = _create_source_stage(tmp_path.resolve() / "root", {"data/source": b"ok"})
    metadata = _read_metadata(stage)
    specification = cast(dict[str, object], metadata["specification"])
    files = cast(list[dict[str, object]], specification["files"])
    files[0]["path"] = invalid_path
    encoded = json.dumps(
        specification, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    new_id = "sha256:" + hashlib.sha256(encoded).hexdigest()
    metadata["artifact_id"] = new_id
    _write_metadata(stage, metadata)
    renamed = stage.parent / f"sha256-{new_id[7:]}-renamed"
    stage.rename(renamed)
    before = _snapshot(renamed)
    _forbid_network(monkeypatch)

    with pytest.raises(StorageValidationError):
        fetch_stage(renamed)

    assert _snapshot(renamed) == before


def test_index_stage_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = _source_specification({"data/source": b"source"})
    source_id = artifact_id(source)
    index: dict[str, object] = {
        "schema_version": 1,
        "kind": "index",
        "name": "test-index",
        "release": "1",
        "inputs": [{"name": "source", "artifact_id": source_id}],
        "builder": {"name": "test-builder", "version": "1", "parameters": {}},
        "constraints": {"index_format": "test"},
        "outputs": {
            "tool_path": {"path": "data/index", "type": "prefix"},
            "required": [{"path": "data/index.bin", "type": "file"}],
        },
    }
    index_id = artifact_id(index)
    lockfile: dict[str, object] = {
        "schema_version": 1,
        "artifacts": {
            source_id: {"specification": source},
            index_id: {"specification": index},
        },
        "requirements": {"index": {"acceptable": [index_id]}},
    }
    stage = create_stage(lockfile, index_id, tmp_path.resolve() / "root").path
    _forbid_network(monkeypatch)

    with pytest.raises(StorageValidationError, match="source"):
        fetch_stage(stage)


@pytest.mark.parametrize("kind", ["stage", "ancestor"])
def test_stage_path_symlinks_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    root = tmp_path.resolve() / "root"
    stage = _create_source_stage(root, {"data/source": b"ok"})
    if kind == "stage":
        supplied = stage.parent / "linked-stage"
        _symlink(supplied, stage, directory=True)
    else:
        link = tmp_path.resolve() / "linked-root"
        _symlink(link, root, directory=True)
        supplied = link / ".staging" / stage.name
    _forbid_network(monkeypatch)

    with pytest.raises(StorageValidationError):
        fetch_stage(supplied)


@pytest.mark.parametrize("kind", ["parent", "destination", "dangling", "unrelated"])
def test_output_symlinks_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    stage = _create_source_stage(tmp_path.resolve() / "root", {"data/source": b"ok"})
    outside = tmp_path.resolve() / "outside"
    outside.mkdir()
    if kind == "parent":
        _symlink(stage / "data", outside, directory=True)
    elif kind == "unrelated":
        _symlink(stage / "unrelated", outside, directory=True)
    else:
        (stage / "data").mkdir()
        target = outside / "target"
        if kind == "destination":
            target.write_bytes(b"ok")
        _symlink(stage / "data/source", target)
    _forbid_network(monkeypatch)

    with pytest.raises(VerificationError):
        fetch_stage(stage)


def test_fifo_rejected_without_opening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mkfifo = getattr(os, "mkfifo", None)
    if mkfifo is None:
        pytest.skip("FIFO creation is unavailable")
    stage = _create_source_stage(tmp_path.resolve() / "root", {"data/source": b"ok"})
    try:
        mkfifo(stage / "unrelated-fifo")
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"FIFO creation is unavailable: {error}")
    _forbid_network(monkeypatch)

    with pytest.raises(VerificationError):
        fetch_stage(stage)


def _two_mirror_stage(tmp_path: Path, server: ServerState) -> Path:
    server.responses.update(
        {"/first": Response(body=b"ok"), "/second": Response(body=b"ok")}
    )
    return _create_source_stage(
        tmp_path.resolve() / "root",
        {"data/source": b"ok"},
        {"data/source": [server.url("/first"), server.url("/second")]},
    )


def test_temporary_creation_failure_does_not_fallback(
    tmp_path: Path, http_server: ServerState, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = _two_mirror_stage(tmp_path, http_server)

    def fail(*args: object, **kwargs: object) -> NoReturn:
        raise OSError("simulated temporary creation failure")

    monkeypatch.setattr(fetching.tempfile, "mkstemp", fail)
    with pytest.raises(OSError, match="simulated temporary creation failure"):
        fetch_stage(stage)

    assert http_server.requests == []
    assert not (stage / "data/source").exists()
    _assert_no_temporary_files(stage)


class _FailingWriteStream:
    def __init__(self, stream: IO[bytes]) -> None:
        self.stream = stream

    def __enter__(self) -> _FailingWriteStream:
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


def test_local_write_failure_does_not_fallback(
    tmp_path: Path, http_server: ServerState, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = _two_mirror_stage(tmp_path, http_server)
    original_fdopen = fetching.os.fdopen

    def failing_fdopen(descriptor: int, mode: str) -> _FailingWriteStream:
        return _FailingWriteStream(cast(IO[bytes], original_fdopen(descriptor, mode)))

    monkeypatch.setattr(fetching.os, "fdopen", failing_fdopen)
    with pytest.raises(OSError, match="simulated write failure"):
        fetch_stage(stage)

    assert http_server.requests == ["/first"]
    assert not (stage / "data/source").exists()
    _assert_no_temporary_files(stage)


def test_rename_failure_does_not_fallback(
    tmp_path: Path, http_server: ServerState, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = _two_mirror_stage(tmp_path, http_server)

    def fail(*args: object, **kwargs: object) -> NoReturn:
        raise OSError("simulated rename failure")

    monkeypatch.setattr(fetching.os, "rename", fail)
    with pytest.raises(OSError, match="simulated rename failure"):
        fetch_stage(stage)

    assert http_server.requests == ["/first"]
    assert not (stage / "data/source").exists()
    _assert_no_temporary_files(stage)


def test_destination_appears_during_transfer(
    tmp_path: Path, http_server: ServerState, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = _two_mirror_stage(tmp_path, http_server)
    original_download = fetching._download

    def competing_download(
        opener: fetching.OpenerDirector, url: str, temporary: Path, descriptor: int
    ) -> tuple[int, str]:
        result = original_download(opener, url, temporary, descriptor)
        (stage / "data/source").write_bytes(b"competing")
        return result

    monkeypatch.setattr(fetching, "_download", competing_download)
    with pytest.raises(FileExistsError, match="data/source"):
        fetch_stage(stage)

    assert http_server.requests == ["/first"]
    assert (stage / "data/source").read_bytes() == b"competing"
    _assert_no_temporary_files(stage)


def test_cleanup_failure_preserves_original_cause(
    tmp_path: Path, http_server: ServerState, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = _two_mirror_stage(tmp_path, http_server)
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
            fetch_stage(stage)

    assert error.value.__cause__ is rename_error
    assert http_server.requests == ["/first"]
    assert not (stage / "data/source").exists()
    retained = list(stage.rglob(".dbmgr-fetch-*"))
    assert len(retained) == 1
    retained[0].unlink()
    _assert_no_temporary_files(stage)
