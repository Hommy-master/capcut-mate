"""草稿 ID 的格式定义与校验。

草稿 ID 由 create_draft 生成：14 位时间戳（YYYYMMDDHHMMSS）+ 8 位小写 hex。
任何把 draft_id 拼进文件路径、数据库键或 URL 的入口都应先经过这里，
避免 ``../``、绝对路径、盘符等被当作草稿 ID 使用。
"""
import re
from typing import Optional

# 与 src/utils/draft_cleanup.py 中的目录名规则保持一致
DRAFT_ID_PATTERN = re.compile(r"^[0-9]{14}[0-9a-f]{8}$")


def is_valid_draft_id(value: Optional[str]) -> bool:
    """判断 value 是否为服务端生成格式的草稿 ID。"""
    return isinstance(value, str) and bool(DRAFT_ID_PATTERN.fullmatch(value))
