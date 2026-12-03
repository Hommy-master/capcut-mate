# 实现腾讯云对象存储（COS）的上传功能
import os
import time
import datetime
from typing import Optional
import config
from qcloud_cos import CosConfig
from qcloud_cos import CosS3Client
from src.utils.logger import logger
from src.utils.storage_key import build_storage_object_key
from src.utils.storage_upload_retry import run_with_storage_retry
from exceptions import CustomException, CustomError


def cos_upload_file(
    file_path: str,
    expire_days: Optional[int] = None,
    object_key: Optional[str] = None,
) -> str:
    """
    上传文件到COS，返回带签名的临时URL，链接在指定天数后失效（见 config.VIDEO_GEN_RETENTION_DAYS）。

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

    filename = os.path.basename(file_path)
    key = object_key or build_storage_object_key(filename)

    cfg = CosConfig(
        Region=config.COS_REGION,
        SecretId=config.COS_SECRET_ID,
        SecretKey=config.COS_SECRET_KEY,
        Token=None
    )

    def do_upload() -> str:
        # SDK 内 retry；业务层在 storage_upload_retry 中再套一层
        cli = CosS3Client(cfg, retry=5)
        expire_time = datetime.datetime.now() + datetime.timedelta(days=expire_days)
        expire_time_str = expire_time.strftime("%Y-%m-%dT%H:%M:%S.000Z")

        response = cli.upload_file(
            Bucket=config.COS_BUCKET_NAME,
            Key=key,
            LocalFilePath=file_path
        )
        logger.info(f"COS upload success, key: {key}, expire time: {expire_time_str}, response: {response}")

        signed_url = cli.get_presigned_url(
            Method='GET',
            Bucket=config.COS_BUCKET_NAME,
            Key=key,
            Expired=expire_days * 24 * 3600
        )
        logger.info(f"Generated COS signed URL valid for {expire_days} day(s), URL: {signed_url[:100]}...")
        return signed_url

    _t0 = time.perf_counter()
    success = False
    try:
        result = run_with_storage_retry(do_upload, context="COS")
        success = True
        return result
    except Exception as e:
        logger.error(f"COS upload failed: {e}")
        raise CustomException(CustomError.INTERNAL_SERVER_ERROR, "COS upload failed")
    finally:
        elapsed = time.perf_counter() - _t0
        logger.info(
            "COS upload %s, file=%s, key=%s, total_duration_sec=%.3f",
            "success" if success else "failed",
            file_path,
            key,
            elapsed,
        )


class CosMultipartUploader:
    """COS 分片上传器：分片直接从内存上传，不在服务端落盘。"""

    def __init__(
        self,
        client: CosS3Client,
        bucket: str,
        key: str,
        upload_id: str,
        expire_days: int,
    ) -> None:
        self._client = client
        self._bucket = bucket
        self._key = key
        self._upload_id = upload_id
        self._expire_days = expire_days
        self._parts: list[dict] = []

    def upload_part(self, part_number: int, data: bytes) -> None:
        try:
            response = run_with_storage_retry(
                lambda: self._client.upload_part(
                    Bucket=self._bucket,
                    Key=self._key,
                    Body=data,
                    PartNumber=part_number,
                    UploadId=self._upload_id,
                ),
                context="COS",
            )
        except CustomException:
            raise
        except Exception as e:
            logger.error(f"COS upload part {part_number} failed, key={self._key}: {e}")
            raise CustomException(CustomError.INTERNAL_SERVER_ERROR, "COS upload failed")

        etag = response.get("ETag")
        if not etag:
            logger.error(f"COS upload part {part_number} missing ETag, key={self._key}: {response!r}")
            raise CustomException(CustomError.INTERNAL_SERVER_ERROR, "COS upload failed")
        self._parts.append({"PartNumber": part_number, "ETag": etag})

    def complete(self) -> str:
        try:
            run_with_storage_retry(
                lambda: self._client.complete_multipart_upload(
                    Bucket=self._bucket,
                    Key=self._key,
                    UploadId=self._upload_id,
                    MultipartUpload={"Part": self._parts},
                ),
                context="COS",
            )
        except CustomException:
            raise
        except Exception as e:
            logger.error(f"COS complete multipart upload failed, key={self._key}: {e}")
            raise CustomException(CustomError.INTERNAL_SERVER_ERROR, "COS upload failed")

        signed_url = self._client.get_presigned_url(
            Method="GET",
            Bucket=self._bucket,
            Key=self._key,
            Expired=self._expire_days * 24 * 3600,
        )
        logger.info(
            f"Generated COS signed URL valid for {self._expire_days} day(s), URL: {signed_url[:100]}..."
        )
        return signed_url

    def abort(self) -> None:
        try:
            self._client.abort_multipart_upload(
                Bucket=self._bucket,
                Key=self._key,
                UploadId=self._upload_id,
            )
            logger.info(f"COS multipart upload aborted, key={self._key}")
        except Exception as e:
            logger.warning(f"COS abort multipart upload failed, key={self._key}: {e}")


def create_cos_multipart_uploader(object_key: str, expire_days: int) -> CosMultipartUploader:
    """创建 COS 分片上传器（只创建 UploadId，不上传数据）。"""
    cfg = CosConfig(
        Region=config.COS_REGION,
        SecretId=config.COS_SECRET_ID,
        SecretKey=config.COS_SECRET_KEY,
        Token=None,
    )
    cli = CosS3Client(cfg, retry=5)
    try:
        response = run_with_storage_retry(
            lambda: cli.create_multipart_upload(Bucket=config.COS_BUCKET_NAME, Key=object_key),
            context="COS",
        )
    except Exception as e:
        logger.error(f"COS create multipart upload failed, key={object_key}: {e}")
        raise CustomException(CustomError.INTERNAL_SERVER_ERROR, "COS upload failed")

    upload_id = response.get("UploadId")
    if not upload_id:
        logger.error(f"COS create multipart upload missing UploadId, key={object_key}: {response!r}")
        raise CustomException(CustomError.INTERNAL_SERVER_ERROR, "COS upload failed")
    return CosMultipartUploader(cli, config.COS_BUCKET_NAME, object_key, upload_id, expire_days)
