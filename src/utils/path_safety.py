"""本地路径包含关系校验，防止路径穿越写盘/读盘。"""
import os


def is_safe_file_component(name: str) -> bool:
    """判断 name 是否可安全地作为一个目录/文件名使用。

    拒绝空值、``.``/``..``、路径分隔符、绝对路径和 Windows 盘符；
    不限制具体字符集（脚本/测试可能使用自定义草稿 ID）。
    """
    if not isinstance(name, str) or not name:
        return False
    if name in (".", ".."):
        return False
    if "/" in name or "\\" in name:
        return False
    if os.path.isabs(name):
        return False
    drive, _ = os.path.splitdrive(name)
    return not drive


def is_within_directory(directory: str, path: str) -> bool:
    """判断 path 规范化后是否仍位于 directory 之内。

    使用 realpath + commonpath，能识别 ``..``、绝对路径、Windows 盘符
    以及不同驱动器（commonpath 抛 ValueError）等情况。
    """
    if not directory or not path:
        return False
    try:
        base = os.path.realpath(directory)
        target = os.path.realpath(path)
        return os.path.commonpath([base, target]) == base
    except (OSError, ValueError):
        return False
