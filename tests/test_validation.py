import pytest

from dbmgr.validation import (
    validate_http_url,
    validate_name_or_version,
    validate_relative_path,
    validate_sha256,
)


class SharedValidationError(ValueError):
    pass


@pytest.mark.parametrize("field_path", ["$.name", "$.version"])
@pytest.mark.parametrize(
    "value",
    ["a", "Z", "0", "refseq-viral-fasta", "1.1", "v1_2", "A.b-c_0"],
)
def test_valid_name_or_version(value: str, field_path: str) -> None:
    assert validate_name_or_version(value, field_path, SharedValidationError) == value


@pytest.mark.parametrize("field_path", ["$.name", "$.version"])
@pytest.mark.parametrize(
    "value",
    [
        None,
        1,
        True,
        b"release",
        "",
        ".",
        "..",
        ".hidden",
        "-name",
        "_name",
        "a/b",
        r"a\b",
        "a:b",
        "a b",
        "a\n",
        "a\x00",
        "é",
        "a\ud800",
    ],
)
def test_invalid_name_or_version(value: object, field_path: str) -> None:
    with pytest.raises(SharedValidationError) as exc:
        validate_name_or_version(value, field_path, SharedValidationError)

    assert str(exc.value) == (
        f"{field_path}: must match [A-Za-z0-9][A-Za-z0-9._-]*"
    )


@pytest.mark.parametrize("error_type", [ValueError, SharedValidationError])
def test_name_or_version_uses_requested_exception_type(
    error_type: type[ValueError],
) -> None:
    with pytest.raises(error_type) as exc:
        validate_name_or_version("../name", "$.name", error_type)

    assert type(exc.value) is error_type


@pytest.mark.parametrize(
    "path",
    ["file", "data/file.gz", "data-name/file_1.2", "dátá/file"],
)
def test_valid_relative_paths(path: str) -> None:
    assert validate_relative_path(
        path, "$.downloads[0].path", SharedValidationError
    ) == (path)


@pytest.mark.parametrize(
    "path",
    [
        None,
        1,
        "",
        "/absolute/path",
        "data//file",
        "data/",
        "./data/file",
        "data/./file",
        "../file",
        "data/../file",
        r"data\file",
        "C:/data/file",
        "C:data/file",
        "data/\x00file",
        "data/\ud800file",
        "data/\udfff",
    ],
)
def test_invalid_relative_paths(path: object) -> None:
    with pytest.raises(SharedValidationError) as exc:
        validate_relative_path(path, "$.downloads[0].path", SharedValidationError)

    assert str(exc.value).startswith("$.downloads[0].path:")


def test_relative_path_rejects_invalid_utf8() -> None:
    with pytest.raises(SharedValidationError) as exc:
        validate_relative_path(
            "data/\ud800file", "$.downloads[0].path", SharedValidationError
        )

    assert str(exc.value) == "$.downloads[0].path: must be valid UTF-8"


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org/file",
        "https://example.org:8443/file?download=1",
        "https://[::1]:8080/file",
        "https://example.org/dátá",
    ],
)
def test_valid_urls(url: str) -> None:
    validate_http_url(url, "$.downloads[0].url", SharedValidationError)


@pytest.mark.parametrize(
    "url",
    [
        None,
        1,
        "",
        "ftp://example.org/file",
        "/relative/file",
        "https:///file",
        "https://example.org:invalid/file",
        "https://example.org:65536/file",
        "https://[invalid/file",
        "https://example.org/a b",
        "https://example.org/a\nb",
        "https://example.org/a\x00b",
        "https://example.org/a\x7fb",
        "https://example.org/a\x80b",
        "https://example.org/a\x9fb",
        "https://user:password@example.org/file",
        "https://user@example.org/file",
    ],
)
def test_invalid_urls(url: object) -> None:
    with pytest.raises(SharedValidationError) as exc:
        validate_http_url(url, "$.downloads[0].url", SharedValidationError)

    message = str(exc.value)
    assert message.startswith("$.downloads[0].url:")
    if isinstance(url, str) and url:
        assert url not in message
    if url == "https://user:password@example.org/file":
        assert "user" not in message
        assert "password" not in message
    if url == "https://user@example.org/file":
        assert "user" not in message


@pytest.mark.parametrize("error_type", [ValueError, SharedValidationError])
def test_relative_path_uses_requested_exception_type(
    error_type: type[ValueError],
) -> None:
    with pytest.raises(error_type) as exc:
        validate_relative_path("../file", "$.downloads[0].path", error_type)

    assert type(exc.value) is error_type


@pytest.mark.parametrize("error_type", [ValueError, SharedValidationError])
def test_url_uses_requested_exception_type(error_type: type[ValueError]) -> None:
    with pytest.raises(error_type) as exc:
        validate_http_url("ftp://example.org/file", "$.downloads[0].url", error_type)

    assert type(exc.value) is error_type


@pytest.mark.parametrize(
    "checksum",
    ["0" * 64, "a" * 64, "0123456789abcdef" * 4],
)
def test_valid_sha256(checksum: str) -> None:
    assert (
        validate_sha256(checksum, "$.downloads[0].sha256", SharedValidationError)
        == checksum
    )


@pytest.mark.parametrize(
    "checksum",
    [
        None,
        1,
        True,
        b"a" * 64,
        "",
        "a" * 63,
        "a" * 65,
        "A" * 64,
        "g" * 64,
        "a" * 64 + "\n",
        " " + "a" * 64,
        "é" * 64,
    ],
)
def test_invalid_sha256(checksum: object) -> None:
    with pytest.raises(SharedValidationError) as exc:
        validate_sha256(checksum, "$.downloads[0].sha256", SharedValidationError)

    assert (
        str(exc.value)
        == "$.downloads[0].sha256: must be 64 lowercase hexadecimal characters"
    )


@pytest.mark.parametrize("error_type", [ValueError, SharedValidationError])
def test_sha256_uses_requested_exception_type(error_type: type[ValueError]) -> None:
    with pytest.raises(error_type) as exc:
        validate_sha256("invalid", "$.downloads[0].sha256", error_type)

    assert type(exc.value) is error_type
