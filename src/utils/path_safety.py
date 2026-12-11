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


_WINDOWS_EXTENDED_PREFIX = "\\\\?\\"
_WINDOWS_EXTENDED_UNC_PREFIX = "\\\\?\\UNC\\"


def _normalize_for_compare(path: str) -> str:
    """去掉 Windows 扩展长度前缀并统一大小写，便于比较。

    ``\\\\?\\C:\\foo`` 与 ``C:\\foo`` 指向同一位置，但 commonpath 会把
    ``\\\\?\\C:`` 和 ``C:`` 当成两个不同盘符而抛 ValueError。

    CPython 的 ntpath.realpath 在路径尚不存在、且解析过程中文件系统状态
    发生变化时，可能把 ``\\\\?\\`` 前缀留在返回值里：它只有在「去掉前缀后
    再解析一次」的结果完全相同或报同样的 winerror 时才剥前缀。并发下载时
    另一线程刚好把缺失的父目录建出来，winerror 会从
    ERROR_PATH_NOT_FOUND(3) 变成 ERROR_FILE_NOT_FOUND(2)，前缀因此残留。
    """
    if path.startswith(_WINDOWS_EXTENDED_UNC_PREFIX):
        path = "\\\\" + path[len(_WINDOWS_EXTENDED_UNC_PREFIX):]
    elif path.startswith(_WINDOWS_EXTENDED_PREFIX):
        path = path[len(_WINDOWS_EXTENDED_PREFIX):]
    return os.path.normcase(path)


def is_within_directory(directory: str, path: str) -> bool:
    """判断 path 规范化后是否仍位于 directory 之内。

    使用 realpath 解析符号链接与 ``..``，再按规范化后的路径前缀比较。
    这里刻意不用 ``commonpath`` 直接比较两个 realpath 结果：Windows 上
    realpath 可能返回带 ``\\\\?\\`` 前缀的等价路径（见
    :func:`_normalize_for_compare`），commonpath 会因此在合法路径上
    抛 ValueError，导致并发下载偶发地把素材判成越界。
    """
    if not directory or not path:
        return False
    try:
        base = _normalize_for_compare(os.path.realpath(directory)).rstrip(
            os.sep + (os.altsep or "")
        )
        target = _normalize_for_compare(os.path.realpath(path))
    except (OSError, ValueError):
        return False
    # base 为空串表示目录就是 POSIX 根 "/"，此时任何绝对路径都在其内。
    return target == base or target.startswith(base + os.sep)
