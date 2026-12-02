from pydantic import BaseModel, Field
from typing import List

from src.utils.draft_id import DRAFT_ID_PATTERN


class GetDraftRequest(BaseModel):
    """获取草稿请求参数"""
    draft_id: str = Field(
        ...,
        min_length=20,
        max_length=32,
        pattern=DRAFT_ID_PATTERN.pattern,
        description="草稿ID（14 位时间戳 + 8 位小写 hex）",
    )


class GetDraftResponse(BaseModel):
    """获取草稿响应参数"""
    files: List[str] = Field(default=[], description="文件列表")
