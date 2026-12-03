"""Unit tests for src.utils.upload_file routing (COS / OSS / TOS selection)."""
from unittest.mock import patch

import pytest

import config
from exceptions import CustomError, CustomException


@pytest.fixture
def upload_mocks():
    with (
        patch("src.utils.upload_file.cos_upload_file") as m_cos,
        patch("src.utils.upload_file.oss_upload_file") as m_oss,
        patch("src.utils.upload_file.tos_upload_file") as m_tos,
        patch("src.utils.upload_file._is_cos_configured") as m_ic,
        patch("src.utils.upload_file._is_oss_configured") as m_io,
        patch("src.utils.upload_file._is_tos_configured") as m_it,
    ):
        yield m_cos, m_oss, m_tos, m_ic, m_io, m_it


def test_upload_file_prefers_cos_when_configured(upload_mocks) -> None:
    m_cos, m_oss, m_tos, m_ic, m_io, m_it = upload_mocks
    m_ic.return_value = True
    m_io.return_value = True
    m_it.return_value = True
    m_cos.return_value = "https://cos.example/signed"
    from src.utils.upload_file import upload_file

    assert upload_file("/tmp/a.mp4") == "https://cos.example/signed"
    m_cos.assert_called_once()
    m_oss.assert_not_called()
    m_tos.assert_not_called()


def test_upload_file_fallback_oss_when_cos_not_configured(upload_mocks) -> None:
    m_cos, m_oss, m_tos, m_ic, m_io, m_it = upload_mocks
    m_ic.return_value = False
    m_io.return_value = True
    m_it.return_value = True
    m_oss.return_value = "https://oss.example/signed"
    from src.utils.upload_file import upload_file

    assert upload_file("/tmp/b.mp4") == "https://oss.example/signed"
    m_oss.assert_called_once()
    m_cos.assert_not_called()
    m_tos.assert_not_called()


def test_upload_file_fallback_tos_when_cos_oss_not_configured(upload_mocks) -> None:
    m_cos, m_oss, m_tos, m_ic, m_io, m_it = upload_mocks
    m_ic.return_value = False
    m_io.return_value = False
    m_it.return_value = True
    m_tos.return_value = "https://tos.example/signed"
    from src.utils.upload_file import upload_file

    assert upload_file("/tmp/c.mp4") == "https://tos.example/signed"
    m_tos.assert_called_once()
    m_cos.assert_not_called()
    m_oss.assert_not_called()


def test_upload_file_neither_storage_raises(upload_mocks) -> None:
    m_cos, m_oss, m_tos, m_ic, m_io, m_it = upload_mocks
    m_ic.return_value = False
    m_io.return_value = False
    m_it.return_value = False
    from src.utils.upload_file import upload_file

    with pytest.raises(CustomException) as ei:
        upload_file("/tmp/d.mp4")
    assert ei.value.err == CustomError.INTERNAL_SERVER_ERROR
    m_cos.assert_not_called()
    m_oss.assert_not_called()
    m_tos.assert_not_called()


def test_upload_file_passes_expire_days(upload_mocks) -> None:
    m_cos, m_oss, m_tos, m_ic, m_io, m_it = upload_mocks
    m_ic.return_value = True
    m_cos.return_value = "u"
    from src.utils.upload_file import upload_file

    upload_file("/x", expire_days=14)
    m_cos.assert_called_once_with(file_path="/x", expire_days=14, object_key=None)


def test_upload_file_forwards_object_key(upload_mocks) -> None:
    m_cos, m_oss, m_tos, m_ic, m_io, m_it = upload_mocks
    m_ic.return_value = True
    m_cos.return_value = "u"
    from src.utils.upload_file import upload_file

    upload_file("/x", object_key="jianchuang/2026-10-06/abc_demo.mp4")
    m_cos.assert_called_once_with(
        file_path="/x", expire_days=config.VIDEO_GEN_RETENTION_DAYS,
        object_key="jianchuang/2026-10-06/abc_demo.mp4",
    )


def test_upload_file_forwards_object_key_to_oss_and_tos(upload_mocks) -> None:
    m_cos, m_oss, m_tos, m_ic, m_io, m_it = upload_mocks
    m_ic.return_value = False
    m_io.return_value = True
    m_tos.return_value = "u"
    from src.utils.upload_file import upload_file

    upload_file("/x", object_key="k/a.mp4")
    m_oss.assert_called_once_with(
        file_path="/x", expire_days=config.VIDEO_GEN_RETENTION_DAYS, object_key="k/a.mp4"
    )

    m_io.return_value = False
    m_it.return_value = True
    upload_file("/y", object_key="k/b.mp4")
    m_tos.assert_called_once_with(
        file_path="/y", expire_days=config.VIDEO_GEN_RETENTION_DAYS, object_key="k/b.mp4"
    )


def test_create_streaming_uploader_prefers_cos(upload_mocks) -> None:
    _, _, _, m_ic, m_io, m_it = upload_mocks
    m_ic.return_value = True
    m_io.return_value = True
    m_it.return_value = True
    from src.utils.upload_file import create_streaming_uploader

    with patch("src.utils.upload_file.create_cos_multipart_uploader") as m_cos:
        m_cos.return_value = object()
        assert create_streaming_uploader("k/a.mp4") is m_cos.return_value
        m_cos.assert_called_once_with(
            object_key="k/a.mp4", expire_days=config.VIDEO_GEN_RETENTION_DAYS
        )


def test_create_streaming_uploader_fallback_oss(upload_mocks) -> None:
    _, _, _, m_ic, m_io, m_it = upload_mocks
    m_ic.return_value = False
    m_io.return_value = True
    m_it.return_value = True
    from src.utils.upload_file import create_streaming_uploader

    with patch("src.utils.upload_file.create_oss_multipart_uploader") as m_oss:
        m_oss.return_value = object()
        assert create_streaming_uploader("k/a.mp4") is m_oss.return_value
        m_oss.assert_called_once_with(
            object_key="k/a.mp4", expire_days=config.VIDEO_GEN_RETENTION_DAYS
        )


def test_create_streaming_uploader_fallback_tos(upload_mocks) -> None:
    _, _, _, m_ic, m_io, m_it = upload_mocks
    m_ic.return_value = False
    m_io.return_value = False
    m_it.return_value = True
    from src.utils.upload_file import create_streaming_uploader

    with patch("src.utils.upload_file.create_tos_multipart_uploader") as m_tos:
        m_tos.return_value = object()
        assert create_streaming_uploader("k/a.mp4") is m_tos.return_value
        m_tos.assert_called_once_with(
            object_key="k/a.mp4", expire_days=config.VIDEO_GEN_RETENTION_DAYS
        )


def test_create_streaming_uploader_without_storage_raises(upload_mocks) -> None:
    _, _, _, m_ic, m_io, m_it = upload_mocks
    m_ic.return_value = False
    m_io.return_value = False
    m_it.return_value = False
    from src.utils.upload_file import create_streaming_uploader

    with pytest.raises(CustomException) as ei:
        create_streaming_uploader("k/a.mp4")
    assert ei.value.err == CustomError.INTERNAL_SERVER_ERROR


def test_ensure_storage_configured(upload_mocks) -> None:
    _, _, _, m_ic, m_io, m_it = upload_mocks
    from src.utils.upload_file import ensure_storage_configured

    m_ic.return_value = False
    m_io.return_value = False
    m_it.return_value = False
    with pytest.raises(CustomException) as ei:
        ensure_storage_configured()
    assert ei.value.err == CustomError.INTERNAL_SERVER_ERROR

    m_it.return_value = True
    ensure_storage_configured()
