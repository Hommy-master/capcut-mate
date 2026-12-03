# 实现阿里云对象存储（OSS）的上传功能
import datetime
import os
import time
from typing import Any, Optional

import config
from exceptions import CustomError, CustomException
from src.utils.logger import logger
from src.utils.storage_key import build_storage_object_key
from src.utils.storage_upload_retry import run_with_storage_retry

# oss2.resumable_upload：大于 1MB 走 Multipart（与 COS upload_file 默认 PartSize=1 行为一致：≤1MB 仍为单次 PutObject）
_OSS_MULTIPART_THRESHOLD_BYTES = 1024 * 1024 + 1
# 弱网可适当保留 2；并发过高易触发超时则改为 1
_OSS_MULTIPART_NUM_THREADS = 2


def oss_upload_file(
    file_path: str,
    expire_days: Optional[int] = None,
    object_key: Optional[str] = None,
) -> str:
    """
    上传文件到 OSS，返回带签名的临时URL，链接在指定天数后失效（见 config.VIDEO_GEN_RETENTION_DAYS）。
    使用 oss2.resumable_upload：大于 1MB 时用分片（Multipart）上传并支持断点续传；≤1MB 仍为单次 PutObject。

    Args:
        file_path: 文件路径
        expire_days: URL 有效期天数；为 None 时使用 config.VIDEO_GEN_RETENTION_DAYS（视频生成任务默认）
        object_key: 对象存储 key；为 None 时按本地文件名自动生成

    Returns:
        str: 带签名的临时下载URL（有效期为 expire_days 天）

    Raises:
        CustomException: 上传失败
    """
    if expire_days is None:
        expire_days = config.VIDEO_GEN_RETENTION_DAYS

    try:
        import oss2
        from oss2 import make_upload_store, resumable_upload
    except ImportError as e:
        logger.error(f"OSS SDK import failed: {e}")
        raise CustomException(CustomError.INTERNAL_SERVER_ERROR, "OSS SDK not installed")

    filename = os.path.basename(file_path)
    key = object_key or build_storage_object_key(filename)

    def do_upload() -> str:
        expire_time = datetime.datetime.now() + datetime.timedelta(days=expire_days)
        expire_time_str = expire_time.strftime("%Y-%m-%dT%H:%M:%S.000Z")

        auth = oss2.Auth(config.OSS_ACCESS_KEY_ID, config.OSS_ACCESS_KEY_SECRET)
        bucket = oss2.Bucket(auth, config.OSS_ENDPOINT, config.OSS_BUCKET_NAME)

        os.makedirs(config.TEMP_DIR, exist_ok=True)
        ckpt = make_upload_store(root=config.TEMP_DIR, dir="oss_multipart_ckpt")

        response = resumable_upload(
            bucket,
            key,
            file_path,
            store=ckpt,
            multipart_threshold=_OSS_MULTIPART_THRESHOLD_BYTES,
            part_size=None,
            num_threads=_OSS_MULTIPART_NUM_THREADS,
        )
        logger.info(f"OSS upload success, key: {key}, expire time: {expire_time_str}, status: {response.status}")

        signed_url = bucket.sign_url(
            method="GET",
            key=key,
            expires=expire_days * 24 * 3600,
        )
        logger.info(f"Generated OSS signed URL valid for {expire_days} day(s), URL: {signed_url[:100]}...")
        return signed_url

    _t0 = time.perf_counter()
    success = False
    try:
        result = run_with_storage_retry(do_upload, context="OSS")
        success = True
        return result
    except Exception as e:
        logger.error(f"OSS upload failed: {e}")
        raise CustomException(CustomError.INTERNAL_SERVER_ERROR, "OSS upload failed")
    finally:
        elapsed = time.perf_counter() - _t0
        logger.info(
            "OSS upload %s, file=%s, key=%s, total_duration_sec=%.3f",
            "success" if success else "failed",
            file_path,
            key,
            elapsed,
        )


class OssMultipartUploader:
    """OSS 分片上传器：分片直接从内存上传，不在服务端落盘。"""

    def __init__(self, bucket: Any, key: str, upload_id: str, expire_days: int) -> None:
        self._bucket = bucket
        self._key = key
        self._upload_id = upload_id
        self._expire_days = expire_days
        self._parts: list[Any] = []

    def upload_part(self, part_number: int, data: bytes) -> None:
        try:
            result = run_with_storage_retry(
                lambda: self._bucket.upload_part(
                    self._key,
                    self._upload_id,
                    part_number,
                    data,
                ),
                context="OSS",
            )
        except CustomException:
            raise
        except Exception as e:
            logger.error(f"OSS upload part {part_number} failed, key={self._key}: {e}")
            raise CustomException(CustomError.INTERNAL_SERVER_ERROR, "OSS upload failed")

        etag = getattr(result, "etag", None)
        if not etag:
            logger.error(f"OSS upload part {part_number} missing ETag, key={self._key}")
            raise CustomException(CustomError.INTERNAL_SERVER_ERROR, "OSS upload failed")

        from oss2.models import PartInfo

        self._parts.append(PartInfo(part_number, etag))

    def complete(self) -> str:
        try:
            run_with_storage_retry(
                lambda: self._bucket.complete_multipart_upload(
                    self._key,
                    self._upload_id,
                    self._parts,
                ),
                context="OSS",
            )
        except CustomException:
            raise
        except Exception as e:
            logger.error(f"OSS complete multipart upload failed, key={self._key}: {e}")
            raise CustomException(CustomError.INTERNAL_SERVER_ERROR, "OSS upload failed")

        signed_url = self._bucket.sign_url(
            method="GET",
            key=self._key,
            expires=self._expire_days * 24 * 3600,
        )
        logger.info(
            f"Generated OSS signed URL valid for {self._expire_days} day(s), URL: {signed_url[:100]}..."
        )
        return signed_url

    def abort(self) -> None:
        try:
            self._bucket.abort_multipart_upload(self._key, self._upload_id)
            logger.info(f"OSS multipart upload aborted, key={self._key}")
        except Exception as e:
            logger.warning(f"OSS abort multipart upload failed, key={self._key}: {e}")


def create_oss_multipart_uploader(object_key: str, expire_days: int) -> OssMultipartUploader:
    """创建 OSS 分片上传器（只初始化 UploadId，不上传数据）。"""
    try:
        import oss2
    except ImportError as e:
        logger.error(f"OSS SDK import failed: {e}")
        raise CustomException(CustomError.INTERNAL_SERVER_ERROR, "OSS SDK not installed")

    auth = oss2.Auth(config.OSS_ACCESS_KEY_ID, config.OSS_ACCESS_KEY_SECRET)
    bucket = oss2.Bucket(auth, config.OSS_ENDPOINT, config.OSS_BUCKET_NAME)
    try:
        result = run_with_storage_retry(
            lambda: bucket.init_multipart_upload(object_key),
            context="OSS",
        )
    except Exception as e:
        logger.error(f"OSS init multipart upload failed, key={object_key}: {e}")
        raise CustomException(CustomError.INTERNAL_SERVER_ERROR, "OSS upload failed")

    upload_id = getattr(result, "upload_id", None)
    if not upload_id:
        logger.error(f"OSS init multipart upload missing upload_id, key={object_key}")
        raise CustomException(CustomError.INTERNAL_SERVER_ERROR, "OSS upload failed")
    return OssMultipartUploader(bucket, object_key, upload_id, expire_days)
