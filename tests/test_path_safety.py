"""is_within_directory 的回归测试，重点覆盖 Windows realpath 前缀竞态。"""
import os
import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor

import pytest

from src.utils import path_safety
from src.utils.path_safety import is_within_directory

windows_only = pytest.mark.skipif(
    os.name != "nt", reason="Windows 扩展长度路径前缀只存在于 ntpath"
)


class TestBasicContainment:
    def test_self_is_within(self, tmp_path) -> None:
        assert is_within_directory(str(tmp_path), str(tmp_path)) is True

    def test_child_is_within(self, tmp_path) -> None:
        child = tmp_path / "assets" / "audios" / "a.mp3"
        assert is_within_directory(str(tmp_path), str(child)) is True

    def test_parent_escape_is_rejected(self, tmp_path) -> None:
        escape = tmp_path / ".." / "sibling" / "a.mp3"
        assert is_within_directory(str(tmp_path), str(escape)) is False

    def test_absolute_escape_is_rejected(self, tmp_path) -> None:
        assert is_within_directory(str(tmp_path), str(tmp_path.parent)) is False

    def test_sibling_with_same_prefix_is_rejected(self, tmp_path) -> None:
        base = tmp_path / "draft"
        sibling = tmp_path / "draft-other" / "a.mp3"
        base.mkdir()
        assert is_within_directory(str(base), str(sibling)) is False

    def test_empty_inputs_are_rejected(self, tmp_path) -> None:
        assert is_within_directory("", str(tmp_path)) is False
        assert is_within_directory(str(tmp_path), "") is False


@windows_only
class TestWindowsExtendedLengthPrefix:
    r"""ntpath.realpath 偶发返回 \\?\ 前缀时，不能把合法路径判成越界。"""

    def test_prefixed_target_is_still_within(self, monkeypatch) -> None:
        base = r"C:\drafts\d1"
        child = r"C:\drafts\d1\assets\audios\a.mp3"

        def fake_realpath(path: str) -> str:
            if path == child:
                return r"\\?\C:\drafts\d1\assets\audios\a.mp3"
            return base

        monkeypatch.setattr(path_safety.os.path, "realpath", fake_realpath)
        assert is_within_directory(base, child) is True

    def test_prefixed_base_is_still_containing(self, monkeypatch) -> None:
        base = r"C:\drafts\d1"
        child = r"C:\drafts\d1\assets\a.mp3"

        def fake_realpath(path: str) -> str:
            if path == base:
                return r"\\?\C:\drafts\d1"
            return child

        monkeypatch.setattr(path_safety.os.path, "realpath", fake_realpath)
        assert is_within_directory(base, child) is True

    def test_prefixed_target_outside_is_rejected(self, monkeypatch) -> None:
        base = r"C:\drafts\d1"
        outside = r"C:\drafts\d1-other\a.mp3"

        def fake_realpath(path: str) -> str:
            if path == base:
                return base
            return r"\\?\C:\drafts\d1-other\a.mp3"

        monkeypatch.setattr(path_safety.os.path, "realpath", fake_realpath)
        assert is_within_directory(base, outside) is False

    def test_unc_extended_prefix_is_normalized(self, monkeypatch) -> None:
        base = r"\\server\share\drafts\d1"
        child = r"\\server\share\drafts\d1\a.mp3"

        def fake_realpath(path: str) -> str:
            if path == base:
                return base
            return r"\\?\UNC\server\share\drafts\d1\a.mp3"

        monkeypatch.setattr(path_safety.os.path, "realpath", fake_realpath)
        assert is_within_directory(base, child) is True


@windows_only
def test_containment_survives_concurrent_directory_creation() -> None:
    r"""回归线上故障：6 路并发建目录时 realpath 残留 \\?\ 前缀。

    修复前该场景约三分之一概率误判为 False；修复后必须恒为 True。
    """
    rounds = 100
    sub_dirs = ["audios", "videos", "images"] * 4
    root = tempfile.mkdtemp(prefix="path-safety-race-")
    base = os.path.join(root, "2026121016512560ecccba")
    os.makedirs(base)
    failures = []

    def check(sub_dir: str) -> None:
        path = os.path.join(base, "assets", sub_dir, "clip.mp3")
        if not is_within_directory(base, path):
            failures.append((sub_dir, os.path.realpath(base), os.path.realpath(path)))

    def make(sub_dir: str) -> None:
        os.makedirs(os.path.join(base, "assets", sub_dir), exist_ok=True)

    try:
        for _ in range(rounds):
            shutil.rmtree(os.path.join(base, "assets"), ignore_errors=True)
            with ThreadPoolExecutor(max_workers=12) as executor:
                futures = [executor.submit(check, s) for s in sub_dirs]
                futures += [executor.submit(make, s) for s in sub_dirs]
                for future in futures:
                    future.result()
    finally:
        shutil.rmtree(root, ignore_errors=True)

    assert failures == []
