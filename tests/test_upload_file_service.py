"""Unit tests for the streaming upload_file service (流式中继 / 计费 / abort 清理)."""
import asyncio
from unittest.mock import patch

import pytest
from starlette.requests import Request

import config
from exceptions import CustomError, CustomException
from src.service.upload_file import (
    MAX_UPLOAD_SIZE_BYTES,
    UPLOAD_MIN_PRICE,
    UPLOAD_PRICE_PER_MB,
    upload_file,
)

_API_KEY = "11111111-1111-1111-1111-111111111111"
_BOUNDARY = "----capcut-test"


class _FakeUploader:
    def __init__(self, url: str = "https://bucket.example/signed-url", fail_on_part=None, fail_on_complete=False):
        self.url = url
        self.parts = []
        self.completed = False
        self.aborted = False
        self._fail_on_part = fail_on_part
        self._fail_on_complete = fail_on_complete

    def upload_part(self, part_number: int, data: bytes) -> None:
        if self._fail_on_part is not None and part_number == self._fail_on_part:
            raise RuntimeError("storage part down")
        self.parts.append((part_number, data))

    def complete(self) -> str:
        if self._fail_on_complete:
            raise RuntimeError("storage complete down")
        self.completed = True
        return self.url

    def abort(self) -> None:
        self.aborted = True


def _multipart_body(parts, boundary: str = _BOUNDARY) -> bytes:
    """parts: list of (name, filename or None, content bytes)."""
    out = bytearray()
    for name, filename, content in parts:
        out.extend(f"--{boundary}\r\n".encode())
        disposition = f'Content-Disposition: form-data; name="{name}"'
        if filename is not None:
            disposition += f'; filename="{filename}"'
        out.extend(disposition.encode() + b"\r\n")
        if filename is not None:
            out.extend(b"Content-Type: application/octet-stream\r\n")
        out.extend(b"\r\n")
        out.extend(content)
        out.extend(b"\r\n")
    out.extend(f"--{boundary}--\r\n".encode())
    return bytes(out)


def _make_request(
    body: bytes,
    boundary: str = _BOUNDARY,
    with_content_length: bool = True,
    chunk_size: int = 65536,
    content_type: str = None,
) -> Request:
    headers = [
        (b"content-type", (content_type or f"multipart/form-data; boundary={boundary}").encode()),
    ]
    if with_content_length:
        headers.append((b"content-length", str(len(body)).encode()))

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/openapi/capcut-mate/v1/upload_file",
        "headers": headers,
        "query_string": b"",
    }

    chunks = [body[i:i + chunk_size] for i in range(0, len(body), chunk_size)]

    async def receive():
        if chunks:
            chunk = chunks.pop(0)
            return {"type": "http.request", "body": chunk, "more_body": bool(chunks)}
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)


@pytest.fixture
def upload_env():
    uploader = _FakeUploader()
    with (
        patch("src.service.upload_file.create_streaming_uploader", return_value=uploader) as m_create,
        patch("src.service.upload_file.ensure_storage_configured") as m_storage,
        patch("src.service.upload_file.get_user_points") as m_points,
        patch("src.service.upload_file.deduct_user_points") as m_deduct,
    ):
        m_points.return_value = 100.0
        m_deduct.return_value = True
        yield uploader, m_create, m_storage, m_points, m_deduct


def _run(request: Request) -> dict:
    return asyncio.run(upload_file(request))


def test_success_streams_parts_and_charges_by_size(upload_env) -> None:
    uploader, m_create, m_storage, m_points, m_deduct = upload_env
    payload = b"x" * (1024 * 1024)  # 1MB
    body = _multipart_body([
        ("file", "../../tmp/我的 视频.MP4", payload),
        ("apiKey", None, _API_KEY.encode()),
    ])

    with patch.object(config, "ENABLE_APIKEY", True):
        result = _run(_make_request(body))

    size_mb = len(payload) / (1024 * 1024)
    expected_cost = round(size_mb * UPLOAD_PRICE_PER_MB, 6)

    assert set(result) == {"url", "key", "size", "size_mb", "cost", "url_expire_days"}
    assert result["url"] == uploader.url
    assert result["size"] == len(payload)
    assert result["size_mb"] == round(size_mb, 3)
    assert result["cost"] == expected_cost == 0.005
    assert result["url_expire_days"] == config.VIDEO_GEN_RETENTION_DAYS
    assert result["key"].endswith("_我的_视频.mp4")

    assert b"".join(data for _, data in uploader.parts) == payload
    assert [number for number, _ in uploader.parts] == [1]
    assert uploader.completed is True
    assert uploader.aborted is False

    m_create.assert_called_once()
    m_storage.assert_called_once()
    m_deduct.assert_called_once()
    assert m_deduct.call_args.kwargs["points"] == expected_cost
    assert "1.00MB" in m_deduct.call_args.kwargs["desc"]


def test_multiple_parts_are_streamed_in_order(upload_env) -> None:
    uploader, _, _, _, _ = upload_env
    payload = b"a" * 2500
    body = _multipart_body([("file", "demo.mp4", payload)])

    with (
        patch.object(config, "ENABLE_APIKEY", False),
        patch("src.service.upload_file._STREAM_PART_SIZE", 1024),
    ):
        result = _run(_make_request(body))

    assert result["size"] == len(payload)
    assert [number for number, _ in uploader.parts] == [1, 2, 3]
    assert [len(data) for _, data in uploader.parts] == [1024, 1024, 452]
    assert b"".join(data for _, data in uploader.parts) == payload
    assert uploader.completed is True


def test_requires_apikey_when_enabled(upload_env) -> None:
    uploader, _, _, m_points, _ = upload_env
    body = _multipart_body([("file", "demo.mp4", b"x" * 128)])

    with patch.object(config, "ENABLE_APIKEY", True):
        with pytest.raises(CustomException) as ei:
            _run(_make_request(body))

    assert ei.value.err == CustomError.INVALID_APIKEY
    assert "https://jcaigc.cn/user-info" in ei.value.err.cn_message
    m_points.assert_not_called()
    assert uploader.completed is False
    assert uploader.aborted is True


def test_invalid_apikey_format_rejected(upload_env) -> None:
    uploader, _, _, m_points, _ = upload_env
    body = _multipart_body([
        ("file", "demo.mp4", b"x" * 128),
        ("apiKey", None, b"not-a-uuid"),
    ])

    with patch.object(config, "ENABLE_APIKEY", True):
        with pytest.raises(CustomException) as ei:
            _run(_make_request(body))

    assert ei.value.err == CustomError.PARAM_VALIDATION_FAILED
    m_points.assert_not_called()
    assert uploader.aborted is True


def test_low_balance_rejected_after_stream(upload_env) -> None:
    uploader, _, _, m_points, m_deduct = upload_env
    m_points.return_value = 0.0
    body = _multipart_body([
        ("file", "demo.mp4", b"x" * 1024),
        ("apiKey", None, _API_KEY.encode()),
    ])

    with patch.object(config, "ENABLE_APIKEY", True):
        with pytest.raises(CustomException) as ei:
            _run(_make_request(body))

    assert ei.value.err == CustomError.INSUFFICIENT_ACCOUNT_BALANCE
    assert "https://jcaigc.cn/recharge" in ei.value.err.cn_message
    assert uploader.completed is False
    assert uploader.aborted is True
    m_deduct.assert_not_called()


def test_balance_below_upload_cost_rejected_before_complete(upload_env) -> None:
    uploader, _, _, m_points, m_deduct = upload_env
    m_points.return_value = 5.0
    body = _multipart_body([
        ("file", "demo.mp4", b"x" * (1024 * 1024)),
        ("apiKey", None, _API_KEY.encode()),
    ])

    with (
        patch.object(config, "ENABLE_APIKEY", True),
        patch("src.service.upload_file.UPLOAD_PRICE_PER_MB", 10.0),
    ):
        with pytest.raises(CustomException) as ei:
            _run(_make_request(body))

    assert ei.value.err == CustomError.INSUFFICIENT_ACCOUNT_BALANCE
    assert uploader.completed is False
    assert uploader.aborted is True
    m_deduct.assert_not_called()


def test_disallowed_extension_rejected(upload_env) -> None:
    _, m_create, _, _, _ = upload_env
    body = _multipart_body([("file", "evil.exe", b"x" * 128)])

    with patch.object(config, "ENABLE_APIKEY", False):
        with pytest.raises(CustomException) as ei:
            _run(_make_request(body))

    assert ei.value.err == CustomError.FILE_TYPE_NOT_ALLOWED
    m_create.assert_not_called()


def test_no_extension_rejected(upload_env) -> None:
    _, m_create, _, _, _ = upload_env
    body = _multipart_body([("file", "README", b"x")])

    with patch.object(config, "ENABLE_APIKEY", False):
        with pytest.raises(CustomException) as ei:
            _run(_make_request(body))

    assert ei.value.err == CustomError.FILE_TYPE_NOT_ALLOWED
    m_create.assert_not_called()


def test_invalid_file_name_rejected(upload_env) -> None:
    _, m_create, _, _, _ = upload_env
    for filename in ("", ".."):
        body = _multipart_body([("file", filename, b"x")])
        with patch.object(config, "ENABLE_APIKEY", False):
            with pytest.raises(CustomException) as ei:
                _run(_make_request(body))
        assert ei.value.err == CustomError.INVALID_FILE_NAME
    m_create.assert_not_called()


def test_missing_file_part_rejected(upload_env) -> None:
    _, m_create, _, _, _ = upload_env
    body = _multipart_body([("apiKey", None, _API_KEY.encode())])

    with patch.object(config, "ENABLE_APIKEY", False):
        with pytest.raises(CustomException) as ei:
            _run(_make_request(body))

    assert ei.value.err == CustomError.PARAM_VALIDATION_FAILED
    assert "file" in ei.value.detail
    m_create.assert_not_called()


def test_empty_file_rejected(upload_env) -> None:
    uploader, m_create, _, _, _ = upload_env
    body = _multipart_body([("file", "demo.mp4", b"")])

    with patch.object(config, "ENABLE_APIKEY", False):
        with pytest.raises(CustomException) as ei:
            _run(_make_request(body))

    assert ei.value.err == CustomError.PARAM_VALIDATION_FAILED
    assert "empty file" in ei.value.detail
    m_create.assert_not_called()
    assert uploader.aborted is False


def test_oversize_aborts_partial_upload(upload_env) -> None:
    uploader, _, _, _, _ = upload_env
    payload = b"x" * 2048
    body = _multipart_body([("file", "demo.mp4", payload)])

    with (
        patch.object(config, "ENABLE_APIKEY", False),
        patch("src.service.upload_file.MAX_UPLOAD_SIZE_BYTES", 1024),
        patch("src.service.upload_file._STREAM_PART_SIZE", 256),
        patch("src.service.upload_file.MAX_UPLOAD_BODY_BYTES", 1024 * 1024),
    ):
        with pytest.raises(CustomException) as ei:
            _run(_make_request(body, chunk_size=512))

    assert ei.value.err == CustomError.FILE_SIZE_LIMIT_EXCEEDED
    assert uploader.completed is False
    assert uploader.aborted is True


def test_truncated_multipart_is_rejected_and_aborted(upload_env) -> None:
    uploader, _, _, _, _ = upload_env
    payload = b"x" * 128
    body = (
        f"--{_BOUNDARY}\r\n"
        'Content-Disposition: form-data; name="file"; filename="demo.mp4"\r\n'
        "Content-Type: video/mp4\r\n\r\n"
    ).encode() + payload  # 故意不带结束 boundary

    with patch.object(config, "ENABLE_APIKEY", False):
        with pytest.raises(CustomException) as ei:
            _run(_make_request(body))

    assert ei.value.err == CustomError.PARAM_VALIDATION_FAILED
    assert uploader.completed is False
    assert uploader.aborted is True


def test_chunked_body_without_content_length_is_still_limited(upload_env) -> None:
    uploader, _, _, _, _ = upload_env
    payload = b"x" * 2048
    body = _multipart_body([("file", "demo.mp4", payload)])

    with (
        patch.object(config, "ENABLE_APIKEY", False),
        patch("src.service.upload_file.MAX_UPLOAD_BODY_BYTES", 1024),
    ):
        with pytest.raises(CustomException) as ei:
            _run(_make_request(body, with_content_length=False, chunk_size=256))

    assert ei.value.err == CustomError.FILE_SIZE_LIMIT_EXCEEDED
    assert uploader.completed is False
    assert uploader.aborted is True


def test_storage_part_failure_aborts_and_raises(upload_env) -> None:
    uploader, m_create, _, _, _ = upload_env
    failing = _FakeUploader(fail_on_part=1)
    m_create.return_value = failing
    payload = b"x" * 512
    body = _multipart_body([("file", "demo.mp4", payload)])

    with (
        patch.object(config, "ENABLE_APIKEY", False),
        patch("src.service.upload_file._STREAM_PART_SIZE", 256),
    ):
        with pytest.raises(CustomException) as ei:
            _run(_make_request(body))

    assert ei.value.err == CustomError.INTERNAL_SERVER_ERROR
    assert failing.completed is False
    assert failing.aborted is True


def test_storage_complete_failure_aborts_and_raises(upload_env) -> None:
    _, m_create, _, _, _ = upload_env
    failing = _FakeUploader(fail_on_complete=True)
    m_create.return_value = failing
    body = _multipart_body([("file", "demo.mp4", b"x" * 128)])

    with patch.object(config, "ENABLE_APIKEY", False):
        with pytest.raises(CustomException) as ei:
            _run(_make_request(body))

    assert ei.value.err == CustomError.INTERNAL_SERVER_ERROR
    assert failing.aborted is True


def test_charge_failure_still_returns_success(upload_env) -> None:
    uploader, _, _, _, m_deduct = upload_env
    body = _multipart_body([
        ("file", "demo.mp4", b"x" * 1024),
        ("apiKey", None, _API_KEY.encode()),
    ])

    with patch.object(config, "ENABLE_APIKEY", True):
        m_deduct.return_value = False
        assert _run(_make_request(body))["url"] == uploader.url

        m_deduct.side_effect = RuntimeError("points api down")
        assert _run(_make_request(body))["url"] == uploader.url


def test_tiny_file_charges_minimum_price(upload_env) -> None:
    _, _, _, _, m_deduct = upload_env
    body = _multipart_body([
        ("file", "demo.mp4", b"x" * 100),
        ("apiKey", None, _API_KEY.encode()),
    ])

    with patch.object(config, "ENABLE_APIKEY", True):
        result = _run(_make_request(body))

    assert result["cost"] == UPLOAD_MIN_PRICE == 0.002
    m_deduct.assert_called_once()
    assert m_deduct.call_args.kwargs["points"] == UPLOAD_MIN_PRICE


def test_apikey_disabled_skips_billing(upload_env) -> None:
    uploader, _, _, m_points, m_deduct = upload_env
    body = _multipart_body([("file", "demo.mp4", b"x" * 1024)])

    with patch.object(config, "ENABLE_APIKEY", False):
        result = _run(_make_request(body))

    assert result["cost"] == 0.0
    assert result["url"] == uploader.url
    m_points.assert_not_called()
    m_deduct.assert_not_called()


def test_too_many_parts_rejected(upload_env) -> None:
    _, m_create, _, _, _ = upload_env
    body = _multipart_body([("field", None, b"x")] * 1001)

    with patch.object(config, "ENABLE_APIKEY", False):
        with pytest.raises(CustomException) as ei:
            _run(_make_request(body))

    assert ei.value.err == CustomError.PARAM_VALIDATION_FAILED
    assert "Too many parts" in ei.value.detail
    m_create.assert_not_called()


def test_non_multipart_content_type_rejected(upload_env) -> None:
    _, m_create, _, _, _ = upload_env

    with patch.object(config, "ENABLE_APIKEY", False):
        with pytest.raises(CustomException) as ei:
            _run(_make_request(b"{}", content_type="application/json"))

    assert ei.value.err == CustomError.PARAM_VALIDATION_FAILED
    m_create.assert_not_called()


def test_default_max_size_is_500mb() -> None:
    assert MAX_UPLOAD_SIZE_BYTES == 500 * 1024 * 1024
    assert UPLOAD_PRICE_PER_MB == 0.005
    assert UPLOAD_MIN_PRICE == 0.002
