import pytest

from dbmgr.validation import validate_http_url, validate_relative_path


class SharedValidationError(ValueError):
    pass


@pytest.mark.parametrize(
    "path",
    ["file", "data/file.gz", "data-name/file_1.2", "dátá/file"],
)
def test_valid_relative_paths(path: str) -> None:
    assert validate_relative_path(path, "$.downloads[0].path", SharedValidationError) == (
        path
    )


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
    ],
)
def test_invalid_relative_paths(path: object) -> None:
    with pytest.raises(SharedValidationError) as exc:
        validate_relative_path(path, "$.downloads[0].path", SharedValidationError)

    assert str(exc.value).startswith("$.downloads[0].path:")


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org/file",
        "https://example.org:8443/file?download=1",
        "https://[::1]:8080/file",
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
        "https://user:password@example.org/file",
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
