# 对象存储统一上传入口（配置判断 + 路由分发；具体上传与重试在 cos/oss/tos + storage_upload_retry）
from typing import Optional

import config
from exceptions import CustomError, CustomException
from src.utils.logger import logger
from src.utils.cos import cos_upload_file, create_cos_multipart_uploader
from src.utils.oss import oss_upload_file, create_oss_multipart_uploader
from src.utils.tos import tos_upload_file, create_tos_multipart_uploader


def _is_valid_storage_config(value: str) -> bool:
    """判断存储配置项是否有效（空串和占位符视为未配置）。"""
    normalized = (value or "").strip()
    return normalized != "" and normalized.lower() != "xxx"


def _is_cos_configured() -> bool:
    """判断 COS 配置是否完整有效。"""
    return all(
        _is_valid_storage_config(item)
        for item in (config.COS_SECRET_ID, config.COS_SECRET_KEY, config.COS_BUCKET_NAME, config.COS_REGION)
    )


def _is_oss_configured() -> bool:
    """判断 OSS 配置是否完整有效。"""
    return all(
        _is_valid_storage_config(item)
        for item in (
            config.OSS_ACCESS_KEY_ID,
            config.OSS_ACCESS_KEY_SECRET,
            config.OSS_BUCKET_NAME,
            config.OSS_ENDPOINT,
        )
    )


def _is_tos_configured() -> bool:
    """判断 TOS 配置是否完整有效（ENDPOINT 可选，未设置时按地域自动生成）。"""
    return all(
        _is_valid_storage_config(item)
        for item in (
            config.TOS_ACCESS_KEY_ID,
            config.TOS_ACCESS_KEY_SECRET,
            config.TOS_BUCKET_NAME,
            config.TOS_REGION,
        )
    )


def upload_file(
    file_path: str,
    expire_days: Optional[int] = None,
    object_key: Optional[str] = None,
) -> str:
    """
    上传文件到对象存储并返回带签名的临时URL。

    选择策略：
    1. 若 COS 配置完整，优先使用 COS
    2. 否则若 OSS 配置完整，使用 OSS
    3. 否则若 TOS 配置完整，使用 TOS
    4. 都未配置时抛出异常

    Args:
        file_path: 本地文件路径
        expire_days: URL 有效期天数；为 None 时取 config.VIDEO_GEN_RETENTION_DAYS
        object_key: 对象存储 key；为 None 时按本地文件名自动生成（服务端中转上传需显式传入，
            以保证 key 使用客户端的原始文件名而非临时文件名）
    """
    if expire_days is None:
        expire_days = config.VIDEO_GEN_RETENTION_DAYS

    try:
        if _is_cos_configured():
            logger.info("Detected COS config, using COS upload")
            return cos_upload_file(file_path=file_path, expire_days=expire_days, object_key=object_key)

        if _is_oss_configured():
            logger.info("COS config not found, fallback to OSS upload")
            return oss_upload_file(file_path=file_path, expire_days=expire_days, object_key=object_key)

        if _is_tos_configured():
            logger.info("COS/OSS config not found, fallback to TOS upload")
            return tos_upload_file(file_path=file_path, expire_days=expire_days, object_key=object_key)

        raise CustomException(
            CustomError.INTERNAL_SERVER_ERROR,
            "Neither COS, OSS nor TOS storage config is available"
        )
    except Exception as e:
        if isinstance(e, CustomException):
            raise
        logger.error(f"Storage upload failed: {e}")
        raise CustomException(CustomError.INTERNAL_SERVER_ERROR, "Storage upload failed")


def ensure_storage_configured() -> None:
    """确认至少配置了一种对象存储；未配置时立即失败，避免读完请求体才发现。"""
    if _is_cos_configured() or _is_oss_configured() or _is_tos_configured():
        return
    raise CustomException(
        CustomError.INTERNAL_SERVER_ERROR,
        "Neither COS, OSS nor TOS storage config is available",
    )


def create_streaming_uploader(object_key: str, expire_days: Optional[int] = None):
    """
    创建流式分片上传器：分片从内存直接写入对象存储，不落服务端磁盘。

    选择策略与 upload_file 保持一致：COS 优先，其次 OSS，最后 TOS。

    Args:
        object_key: 对象存储 key
        expire_days: 签名下载 URL 有效期；为 None 时取 config.VIDEO_GEN_RETENTION_DAYS
    """
    if expire_days is None:
        expire_days = config.VIDEO_GEN_RETENTION_DAYS

    if _is_cos_configured():
        logger.info("Detected COS config, using COS streaming upload")
        return create_cos_multipart_uploader(object_key=object_key, expire_days=expire_days)

    if _is_oss_configured():
        logger.info("COS config not found, fallback to OSS streaming upload")
        return create_oss_multipart_uploader(object_key=object_key, expire_days=expire_days)

    if _is_tos_configured():
        logger.info("COS/OSS config not found, fallback to TOS streaming upload")
        return create_tos_multipart_uploader(object_key=object_key, expire_days=expire_days)

    raise CustomException(
        CustomError.INTERNAL_SERVER_ERROR,
        "Neither COS, OSS nor TOS storage config is available",
    )
