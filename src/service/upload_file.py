# 客户端上传文件到服务器：流式中继到对象存储，不在服务端落盘；仅上传成功后按文件体积计费
import asyncio
from typing import Any, Dict, Optional, Tuple

from fastapi import Request
from starlette.concurrency import run_in_threadpool

import config
from exceptions import CustomError, CustomException
from src.schemas.validators import validate_api_key_uuid
from src.utils.logger import logger
from src.utils.points import deduct_user_points, get_user_points
from src.utils.storage_key import build_upload_object_key, sanitize_object_filename
from src.utils.upload_file import create_streaming_uploader, ensure_storage_configured

try:
    import python_multipart as multipart
    from python_multipart.exceptions import FormParserError
    from python_multipart.multipart import parse_options_header
except ModuleNotFoundError:  # pragma: no cover
    import multipart  # type: ignore[no-redef]
    from multipart.exceptions import FormParserError  # type: ignore[no-redef]
    from multipart.multipart import parse_options_header  # type: ignore[no-redef]

# 上传计费单价（元/MB），按文件实际字节数计费
UPLOAD_PRICE_PER_MB = 0.005

# 单次上传最低扣费（元），避免小文件因 6 位小数舍入被算成 0
UPLOAD_MIN_PRICE = 0.002

# 单文件大小上限（500MB）
MAX_UPLOAD_SIZE_BYTES = 500 * 1024 * 1024

# 请求体上限（文件上限 + multipart 封装开销），供中间件按 Content-Length 提前拦截
MAX_UPLOAD_BODY_BYTES = MAX_UPLOAD_SIZE_BYTES + 1024 * 1024

# 流式中继分片大小（8MB）：每收满一片直接上传对象存储，服务端只保留一片内存缓冲
_STREAM_PART_SIZE = 8 * 1024 * 1024

# 同时处理的流式上传数上限（内存占用约 并发数 × 分片大小）
_MAX_CONCURRENT_UPLOADS = 4

# 非文件字段（apiKey）的最大长度，避免字段数据占满内存
_MAX_FIELD_BYTES = 1024 * 1024

# multipart part 数量上限（与 Starlette 默认的 max_files/max_fields 一致）
_MAX_PARTS = 1000

# 允许上传的文件扩展名（不含点，大小写不敏感）：只放行常见音视频/图片格式，避免对象存储被当作任意文件托管
_ALLOWED_EXTENSIONS = frozenset({
    "mp4", "mov", "m4v", "avi", "mkv", "flv", "webm", "wmv",
    "mp3", "wav", "m4a", "aac", "flac", "ogg",
    "jpg", "jpeg", "png", "gif", "webp", "bmp",
})

_upload_semaphore: Optional[asyncio.Semaphore] = None


def _get_upload_semaphore() -> asyncio.Semaphore:
    """懒创建上传并发信号量，避免模块导入时绑定事件循环。"""
    global _upload_semaphore
    if _upload_semaphore is None:
        _upload_semaphore = asyncio.Semaphore(_MAX_CONCURRENT_UPLOADS)
    return _upload_semaphore


def _ensure_api_key(api_key: Optional[str]) -> Optional[float]:
    """
    校验 apiKey 与余额门槛；开启 apiKey 时余额需大于 0 才可继续（与 gen_video 一致）。

    Returns:
        Optional[float]: 开启计费时返回当前充值余额，否则返回 None（供按体积精确校验用）

    Raises:
        CustomException: apiKey 格式非法（1001）、缺失（2036）或余额不足（2035）
    """
    try:
        api_key = validate_api_key_uuid(api_key)
    except ValueError as e:
        raise CustomException(CustomError.PARAM_VALIDATION_FAILED, detail=str(e))

    if not config.ENABLE_APIKEY:
        return None

    if not api_key:  # 未传或空字符串
        raise CustomException(CustomError.INVALID_APIKEY)

    balance = get_user_points(api_key)
    if balance <= 0:
        raise CustomException(CustomError.INSUFFICIENT_ACCOUNT_BALANCE)
    return balance


def _extract_extension(file_name: str) -> str:
    """取小写扩展名（不含点）；没有扩展名时返回空串。"""
    _, _, extension = file_name.rpartition(".")
    if not extension or extension == file_name:
        return ""
    return extension.lower()


def _ensure_extension_allowed(extension: str) -> None:
    """按扩展名白名单校验。"""
    if extension not in _ALLOWED_EXTENSIONS:
        raise CustomException(
            CustomError.FILE_TYPE_NOT_ALLOWED,
            detail=f"extension: {extension or '(none)'}"
        )


def _user_safe_decode(src: bytes, codec: str) -> str:
    """按 multipart charset 解码字段/文件名，失败时回退 latin-1（与 Starlette 行为一致）。"""
    try:
        return src.decode(codec)
    except (UnicodeDecodeError, LookupError):
        return src.decode("latin-1")


def _parse_multipart_boundary(content_type: Optional[str]) -> Tuple[bytes, str]:
    """解析 multipart/form-data 的 boundary 与 charset。"""
    if not content_type:
        raise CustomException(
            CustomError.PARAM_VALIDATION_FAILED,
            detail="Content-Type must be multipart/form-data",
        )

    media_type, params = parse_options_header(content_type.encode("latin-1"))
    if media_type != b"multipart/form-data":
        raise CustomException(
            CustomError.PARAM_VALIDATION_FAILED,
            detail="Content-Type must be multipart/form-data",
        )

    boundary = params.get(b"boundary")
    if not boundary:
        raise CustomException(CustomError.PARAM_VALIDATION_FAILED, detail="Missing boundary in multipart")

    charset = params.get(b"charset", b"utf-8")
    if isinstance(charset, bytes):
        charset = charset.decode("latin-1")
    if not charset:
        charset = "utf-8"
    return boundary, charset


class _MultipartUploadState:
    """
    流式 multipart 解析状态。

    只把第一个名为 file 的文件 part 的字节中继到对象存储（每收满 _STREAM_PART_SIZE 上传一片），
    其余文件 part 直接丢弃；apiKey 等普通字段在内存中解析。整个过程不写本地文件。
    """

    def __init__(self, boundary: bytes, charset: str, expire_days: int) -> None:
        self._charset = charset
        self._expire_days = expire_days
        self.api_key: Optional[str] = None
        self.file_seen = False
        self.file_size = 0
        self.completed = False
        self.safe_name: Optional[str] = None
        self.object_key: Optional[str] = None
        self.uploader: Any = None

        self._part_number = 0
        self._part_count = 0
        self._file_buffer = bytearray()
        self._file_active = False
        self._file_finished = False

        self._header_field = bytearray()
        self._header_value = bytearray()
        self._content_disposition: Optional[bytes] = None

        self._capture_field = False
        self._field_buffer = bytearray()
        self._api_key_seen = False

        self._parser = multipart.MultipartParser(boundary, self._callbacks())

    def _callbacks(self) -> Dict[str, Any]:
        return {
            "on_part_begin": self._on_part_begin,
            "on_part_data": self._on_part_data,
            "on_part_end": self._on_part_end,
            "on_header_field": self._on_header_field,
            "on_header_value": self._on_header_value,
            "on_header_end": self._on_header_end,
            "on_headers_finished": self._on_headers_finished,
            "on_end": self._on_end,
        }

    def feed(self, chunk: bytes) -> None:
        try:
            self._parser.write(chunk)
        except FormParserError as e:
            raise CustomException(CustomError.PARAM_VALIDATION_FAILED, detail=str(e))

    def finalize(self) -> None:
        try:
            self._parser.finalize()
        except FormParserError as e:
            raise CustomException(CustomError.PARAM_VALIDATION_FAILED, detail=str(e))
        if self.file_seen and not self._file_finished:
            # 客户端在文件 part 结束前断流/截断：禁止用不完整文件 complete 分片上传
            raise CustomException(
                CustomError.PARAM_VALIDATION_FAILED,
                detail="unexpected end of multipart data",
            )

    # ---- multipart 回调（同步，不得做网络 IO）----

    def _on_part_begin(self) -> None:
        self._part_count += 1
        if self._part_count > _MAX_PARTS:
            raise CustomException(
                CustomError.PARAM_VALIDATION_FAILED,
                detail=f"Too many parts. Maximum number of parts is {_MAX_PARTS}.",
            )
        self._content_disposition = None
        self._file_active = False
        self._capture_field = False

    def _on_header_field(self, data: bytes, start: int, end: int) -> None:
        self._header_field.extend(data[start:end])

    def _on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._header_value.extend(data[start:end])

    def _on_header_end(self) -> None:
        field = bytes(self._header_field).lower()
        value = bytes(self._header_value)
        if field == b"content-disposition":
            self._content_disposition = value
        self._header_field = bytearray()
        self._header_value = bytearray()

    def _on_headers_finished(self) -> None:
        if self._content_disposition is None:
            raise CustomException(
                CustomError.PARAM_VALIDATION_FAILED,
                detail="missing Content-Disposition",
            )

        _, options = parse_options_header(self._content_disposition)
        raw_name = options.get(b"name")
        if raw_name is None:
            raise CustomException(
                CustomError.PARAM_VALIDATION_FAILED,
                detail='Content-Disposition header field "name" must be provided',
            )
        field_name = _user_safe_decode(raw_name, self._charset)

        filename_raw = options.get(b"filename")
        if filename_raw is not None:
            filename = _user_safe_decode(filename_raw, self._charset)
            if field_name == "file" and not self.file_seen:
                self._start_file(filename)
            return

        if field_name == "apiKey" and not self._api_key_seen:
            self._api_key_seen = True
            self._capture_field = True
            self._field_buffer = bytearray()

    def _start_file(self, filename: str) -> None:
        """校验文件名/扩展名并生成 object key；此时还没有上传任何字节。"""
        self.file_seen = True
        if not filename:
            raise CustomException(CustomError.INVALID_FILE_NAME)
        try:
            safe_name = sanitize_object_filename(filename)
        except ValueError as e:
            logger.warning(f"Invalid upload file name: {e}")
            raise CustomException(CustomError.INVALID_FILE_NAME)

        _ensure_extension_allowed(_extract_extension(safe_name))
        self.safe_name = safe_name
        self.object_key = build_upload_object_key(safe_name)
        self._file_active = True

    def _on_part_data(self, data: bytes, start: int, end: int) -> None:
        length = end - start
        if length <= 0:
            return

        if self._file_active:
            self.file_size += length
            if self.file_size > MAX_UPLOAD_SIZE_BYTES:
                raise CustomException(
                    CustomError.FILE_SIZE_LIMIT_EXCEEDED,
                    detail=f"{MAX_UPLOAD_SIZE_BYTES / 1024 / 1024:.2f} MB",
                )
            self._file_buffer.extend(data[start:end])
        elif self._capture_field:
            if len(self._field_buffer) + length > _MAX_FIELD_BYTES:
                raise CustomException(
                    CustomError.PARAM_VALIDATION_FAILED,
                    detail="apiKey field too large",
                )
            self._field_buffer.extend(data[start:end])

    def _on_part_end(self) -> None:
        if self._file_active:
            self._file_active = False
            self._file_finished = True
        elif self._capture_field:
            self.api_key = _user_safe_decode(bytes(self._field_buffer), self._charset)
            self._capture_field = False

    def _on_end(self) -> None:
        pass

    # ---- 异步侧：把缓冲的分片写入对象存储 ----

    async def flush(self) -> None:
        """创建上传器并清空已收满的分片缓冲。每次 parser.write 后调用。"""
        if self.uploader is None and self.file_size > 0:
            self.uploader = await run_in_threadpool(
                create_streaming_uploader, self.object_key, self._expire_days
            )

        if self.uploader is None:
            return

        while len(self._file_buffer) >= _STREAM_PART_SIZE:
            part = bytes(self._file_buffer[:_STREAM_PART_SIZE])
            del self._file_buffer[:_STREAM_PART_SIZE]
            await self._upload_part(part)

        if self._file_finished and self._file_buffer:
            part = bytes(self._file_buffer)
            self._file_buffer.clear()
            await self._upload_part(part)

    async def _upload_part(self, data: bytes) -> None:
        self._part_number += 1
        part_number = self._part_number
        try:
            await run_in_threadpool(self.uploader.upload_part, part_number, data)
        except CustomException:
            raise
        except Exception as e:
            logger.error(f"Streaming upload part {part_number} failed: {e}")
            raise CustomException(CustomError.INTERNAL_SERVER_ERROR, "Storage upload failed")

    def abort(self) -> None:
        """尽力取消未完成的分片上传；complete 成功后不再 abort。"""
        if self.uploader is None or self.completed:
            return
        try:
            self.uploader.abort()
        except Exception as e:
            logger.warning(f"Abort streaming upload failed: {e}")


async def upload_file(request: Request) -> dict:
    """
    服务端流式中继上传：接收客户端 multipart 请求 → 文件字节分片直传对象存储 → 按实际体积计费。

    文件内容不会写入服务端磁盘（只保留一个分片大小的内存缓冲）。apiKey 可能出现在
    文件字段之后，因此先流式上传分片，全部收完后再校验 apiKey/余额；校验失败时
    abort 未完成的分片上传，不会产生可见对象。

    Returns:
        dict: url / key / size / size_mb / cost / url_expire_days
    """
    boundary, charset = _parse_multipart_boundary(request.headers.get("content-type"))
    ensure_storage_configured()

    async with _get_upload_semaphore():
        return await _upload_file_streaming(request, boundary, charset)


async def _upload_file_streaming(request: Request, boundary: bytes, charset: str) -> dict:
    state: Optional[_MultipartUploadState] = None
    try:
        expire_days = config.VIDEO_GEN_RETENTION_DAYS
        state = _MultipartUploadState(boundary, charset, expire_days)

        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > MAX_UPLOAD_BODY_BYTES:
                raise CustomException(
                    CustomError.FILE_SIZE_LIMIT_EXCEEDED,
                    detail=f"{MAX_UPLOAD_SIZE_BYTES / 1024 / 1024:.2f} MB",
                )
            state.feed(chunk)
            await state.flush()

        state.finalize()
        await state.flush()

        if not state.file_seen:
            raise CustomException(CustomError.PARAM_VALIDATION_FAILED, detail="file: Field required")
        if state.file_size == 0:
            raise CustomException(CustomError.PARAM_VALIDATION_FAILED, detail="empty file")
        if state.uploader is None:
            raise CustomException(CustomError.INTERNAL_SERVER_ERROR, "Storage upload failed")

        size = state.file_size
        size_mb = size / (1024 * 1024)
        cost = max(round(size_mb * UPLOAD_PRICE_PER_MB, 6), UPLOAD_MIN_PRICE)

        # 校验 apiKey 与余额门槛；此时分片已在对象存储的临时 UploadId 下，失败会 abort
        balance = await run_in_threadpool(_ensure_api_key, state.api_key)

        if balance is not None and balance < cost:
            raise CustomException(
                CustomError.INSUFFICIENT_ACCOUNT_BALANCE,
                detail=f"当前余额 {balance:.6f} 元，本次上传需要 {cost:.6f} 元"
            )

        url = await run_in_threadpool(state.uploader.complete)
        state.completed = True

        charged = await run_in_threadpool(_charge_upload, state.api_key, cost, size_mb, state.object_key)

        logger.info(
            "Upload file success (streaming), key=%s, size_bytes=%s, cost=%s, charged=%s",
            state.object_key, size, cost, charged,
        )
        return {
            "url": url,
            "key": state.object_key,
            "size": size,
            "size_mb": round(size_mb, 3),
            "cost": cost if config.ENABLE_APIKEY else 0.0,
            "url_expire_days": expire_days,
        }
    except CustomException:
        raise
    except Exception as e:
        logger.error(f"Upload file failed: {e}")
        raise CustomException(CustomError.INTERNAL_SERVER_ERROR)
    finally:
        if state is not None:
            await run_in_threadpool(state.abort)


def _charge_upload(api_key: Optional[str], cost: float, size_mb: float, object_key: str) -> bool:
    """
    上传成功后的扣费（尽力而为）：失败只记日志，不影响已完成的上传。

    Returns:
        bool: 是否实际扣费成功
    """
    if not config.ENABLE_APIKEY or not api_key or cost <= 0:
        return False

    try:
        charged = deduct_user_points(
            api_key=api_key,
            points=cost,
            desc=f"上传文件，体积{size_mb:.2f}MB，费用{cost:.6f}元"
        )
        if charged:
            logger.info(f"Upload file charged, key={object_key}, cost={cost}")
        else:
            logger.warning(f"Upload file charge failed, key={object_key}, cost={cost}")
        return charged
    except Exception as charge_error:
        logger.warning(f"Upload file charge error, key={object_key}, cost={cost}: {charge_error}")
        return False
