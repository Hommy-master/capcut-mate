"""REST API 安全回归：草稿路径穿越、SSRF、gen_video 下载路径校验。"""
import os
import socket
from urllib.parse import urlparse

import pytest
import requests
from pydantic import ValidationError

import config
import src.utils.draft_downloader as dd
from exceptions import CustomException
from src.schemas.get_draft import GetDraftRequest
from src.service.gen_video import validate_draft_url
from src.service.get_draft import get_draft
from src.utils.draft_id import is_valid_draft_id
from src.utils.download import download
from src.utils.path_safety import is_safe_file_component
from src.utils.url_safety import (
    SafeHTTPAdapter,
    UnsafeUrlError,
    validate_public_http_url,
)

VALID_DRAFT_ID = "20251204214904ccb1af38"


def _service_draft_url(draft_id: str = VALID_DRAFT_ID) -> str:
    parsed = urlparse(config.DRAFT_URL)
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}?draft_id={draft_id}"


class TestDraftIdFormat:
    def test_accepts_generated_format(self) -> None:
        assert is_valid_draft_id(VALID_DRAFT_ID) is True

    @pytest.mark.parametrize(
        "value",
        [
            None,
            "",
            "../../../../app/output",
            "/app/output/draft/./",
            "20251204214904CCB1AF38",
            "2025120421490",
        ],
    )
    def test_rejects_other_values(self, value) -> None:
        assert is_valid_draft_id(value) is False

    @pytest.mark.parametrize(
        "value,expected",
        [
            ("20251204214904ccb1af38", True),
            ("draft000", True),
            ("", False),
            (".", False),
            ("..", False),
            ("../evil", False),
            ("..\\evil", False),
            ("/etc/passwd", False),
            ("C:\\Windows", False),
        ],
    )
    def test_safe_file_component(self, value: str, expected: bool) -> None:
        assert is_safe_file_component(value) is expected


class TestGetDraftTraversal:
    @pytest.mark.parametrize(
        "draft_id",
        [
            "../../../../app/output",  # 22 字符，逃出 DRAFT_DIR
            "/app/output/draft/./",  # 20 字符，绝对路径
            "../../../../../.././",  # 20 字符，容器根目录
        ],
    )
    def test_service_rejects_traversal(self, draft_id: str) -> None:
        with pytest.raises(CustomException) as excinfo:
            get_draft(draft_id)
        assert excinfo.value.err.code == 2001  # INVALID_DRAFT_URL

    @pytest.mark.parametrize(
        "draft_id",
        ["../../../../app/output", "/app/output/draft/./"],
    )
    def test_schema_rejects_traversal(self, draft_id: str) -> None:
        with pytest.raises(ValidationError):
            GetDraftRequest(draft_id=draft_id)

    def test_valid_draft_id_still_lists_files(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr(config, "DRAFT_DIR", str(tmp_path))
        draft_dir = tmp_path / VALID_DRAFT_ID
        draft_dir.mkdir()
        (draft_dir / "draft_content.json").write_text("{}", encoding="utf-8")

        files = get_draft(VALID_DRAFT_ID)

        assert len(files) == 1
        assert files[0].endswith("draft_content.json")


class TestGenVideoDraftUrl:
    def test_accepts_service_own_draft_url(self) -> None:
        validate_draft_url(_service_draft_url())

    @pytest.mark.parametrize(
        "draft_url",
        [
            "https://evil.example.com/get_draft?draft_id=" + VALID_DRAFT_ID,
            "http://169.254.169.254/?draft_id=" + VALID_DRAFT_ID,
            "http://127.0.0.1/get_draft?draft_id=" + VALID_DRAFT_ID,
            "file:///etc/passwd?draft_id=" + VALID_DRAFT_ID,
        ],
    )
    def test_rejects_untrusted_hosts(self, draft_url: str) -> None:
        with pytest.raises(ValueError):
            validate_draft_url(draft_url)

    @pytest.mark.parametrize(
        "draft_id",
        ["../../../../app/output", "../../etc", "not-a-draft-id"],
    )
    def test_rejects_invalid_draft_id(self, draft_id: str) -> None:
        with pytest.raises(ValueError):
            validate_draft_url(_service_draft_url(draft_id))


class TestUrlSafety:
    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1/x",
            "http://127.1.2.3/x",
            "http://10.0.0.1/x",
            "http://192.168.1.1/x",
            "http://169.254.169.254/latest/meta-data/",
            "http://100.64.0.1/x",
            "http://[::1]/x",
            "http://[fe80::1]/x",
            "http://[fe80::1%25eth0]/x",
            "http://[::ffff:127.0.0.1]/x",
            "http://[::ffff:169.254.169.254]/x",
            "file:///etc/passwd",
            "ftp://example.com/a",
        ],
    )
    def test_blocks_non_public_literals(self, url: str) -> None:
        with pytest.raises(UnsafeUrlError):
            validate_public_http_url(url)

    def test_allows_public_ip_literal(self) -> None:
        validate_public_http_url("http://8.8.8.8/x")

    def test_blocks_hostname_resolving_to_private(self, monkeypatch) -> None:
        def fake_getaddrinfo(host, port, *args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.2.3", port))]

        monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
        with pytest.raises(UnsafeUrlError):
            validate_public_http_url("http://internal.example.com/x")

    def test_blocks_when_any_resolved_address_is_private(self, monkeypatch) -> None:
        def fake_getaddrinfo(host, port, *args, **kwargs):
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.2.3", port)),
            ]

        monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
        with pytest.raises(UnsafeUrlError):
            validate_public_http_url("http://mixed.example.com/x")

    def test_allows_hostname_resolving_to_public(self, monkeypatch) -> None:
        def fake_getaddrinfo(host, port, *args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

        monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
        validate_public_http_url("http://cdn.example.com/x")

    def test_media_download_blocks_private_address(self) -> None:
        with pytest.raises(CustomException) as excinfo:
            download("http://127.0.0.1/internal", os.path.join(os.sep, "tmp"))
        assert excinfo.value.err.code == 2005  # DOWNLOAD_FILE_FAILED

    def test_adapter_blocks_before_sending(self, monkeypatch) -> None:
        sent = []
        monkeypatch.setattr(
            requests.adapters.HTTPAdapter,
            "send",
            lambda self, request, **kwargs: sent.append(request),
        )
        adapter = SafeHTTPAdapter()
        request = requests.Request("GET", "http://127.0.0.1/internal").prepare()

        with pytest.raises(UnsafeUrlError):
            adapter.send(request)
        assert sent == []


class TestDraftDownloaderPathSafety:
    def test_resolve_blocks_parent_traversal(self) -> None:
        url = (
            "https://cdn.example.com/app/output/draft/"
            f"{VALID_DRAFT_ID}/../../../../etc/passwd"
        )
        with pytest.raises(dd.DraftDownloadAbort):
            dd._resolve_download_target_path(url, f"/tmp/base/{VALID_DRAFT_ID}")

    def test_resolve_keeps_normal_path(self, tmp_path) -> None:
        target_dir = str(tmp_path / VALID_DRAFT_ID)
        url = (
            "https://cdn.example.com/app/output/draft/"
            f"{VALID_DRAFT_ID}/assets/a.bin"
        )
        full_path, _ = dd._resolve_download_target_path(url, target_dir)
        assert full_path == os.path.join(target_dir, "assets", "a.bin")

    @pytest.mark.parametrize(
        "draft_id",
        ["../../etc", "..\\..\\Windows", "/etc/passwd", "C:\\Windows"],
    )
    def test_download_rejects_unsafe_draft_id(self, draft_id: str) -> None:
        result = dd.download_draft_with_result(
            f"https://cdn.example.com/get_draft?draft_id={draft_id}"
        )
        assert result.ok is False
        assert result.kind == dd.DraftDownloadFailureKind.RESOURCE_UNAVAILABLE

    def test_verify_ready_rejects_traversal(self, tmp_path) -> None:
        result = dd.verify_local_draft_ready("../evil", save_path=str(tmp_path))
        assert result.ok is False
        assert result.kind == dd.DraftDownloadFailureKind.RESOURCE_UNAVAILABLE

    def test_remote_material_blocks_private_address(self, tmp_path) -> None:
        with pytest.raises(dd.DraftDownloadAbort) as excinfo:
            dd._download_remote_material_raising(
                "http://169.254.169.254/latest/meta-data/",
                str(tmp_path),
                "videos",
                "x",
                ".mp4",
            )
        assert excinfo.value.kind == dd.DraftDownloadFailureKind.RESOURCE_UNAVAILABLE

    def test_redirect_to_private_address_is_blocked(self, monkeypatch) -> None:
        class _RedirectResponse:
            status_code = 302
            headers = {"Location": "http://169.254.169.254/latest/meta-data/"}

            def close(self) -> None:
                pass

        monkeypatch.setattr(dd, "_http_get", lambda url, **kwargs: _RedirectResponse())

        with pytest.raises(dd.DraftDownloadAbort) as excinfo:
            dd._get_remote_url("https://cdn.example.com/a.mp4")
        assert excinfo.value.kind == dd.DraftDownloadFailureKind.RESOURCE_UNAVAILABLE
