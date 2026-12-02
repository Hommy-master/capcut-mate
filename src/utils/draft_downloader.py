"""
草稿下载工具
用于从API下载草稿文件并保存到指定目录
"""
import os
import re
import json
import time
import hashlib
import tempfile
import threading
import mimetypes
import requests
import subprocess
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from urllib.parse import urlparse, parse_qs, urljoin
from typing import Callable, Generator, Optional, Dict, Any, List, Tuple
from src.utils.logger import logger
from src.utils.deferred_delete import dequeue_path
from src.utils.path_safety import is_safe_file_component, is_within_directory
from src.utils.url_safety import UnsafeUrlError, validate_public_http_url
from exceptions import CustomError
import config


class DraftDownloadFailureKind(str, Enum):
    """草稿下载失败分类。"""

    RESOURCE_UNAVAILABLE = "resource_unavailable"  # 404/URL 无效/不可达等，不应重试
    NETWORK_RETRY_EXHAUSTED = "network_retry_exhausted"  # 可重试错误耗尽
    LOCAL_IO = "local_io"  # 本地写盘等


@dataclass(frozen=True)
class DraftDownloadResult:
    """草稿下载结构化结果；ok=True 时其余字段为空。"""

    ok: bool
    kind: Optional[DraftDownloadFailureKind] = None
    detail: str = ""
    url: str = ""
    http_status: Optional[int] = None


class DraftDownloadAbort(Exception):
    """下载链路内部中止，携带失败分类；由 with_result 转为 DraftDownloadResult。"""

    def __init__(
        self,
        kind: DraftDownloadFailureKind,
        detail: str = "",
        url: str = "",
        http_status: Optional[int] = None,
    ) -> None:
        self.kind = kind
        self.detail = detail
        self.url = url
        self.http_status = http_status
        super().__init__(detail or kind.value)


def _abort(
    kind: DraftDownloadFailureKind,
    detail: str = "",
    url: str = "",
    http_status: Optional[int] = None,
) -> None:
    raise DraftDownloadAbort(kind, detail=detail, url=url, http_status=http_status)


# 单个草稿内同时下载的文件数。草稿里通常只有 1 个视频文件较大，其余是音轨/图片/JSON，
# 6 路并发能显著缩短总耗时，又不至于把本地磁盘和带宽打满。
DRAFT_FILE_DOWNLOAD_MAX_CONCURRENT = 6

# 同时下载的草稿数上限（与 VideoGenTaskManager 的下载线程池上限一致）。
_MAX_CONCURRENT_DRAFT_DOWNLOADS = 3

# 写 draft_content.json 的全局串行锁：远程素材本地化后需要整体重写该文件，
# 多个草稿并发下载时宁可短暂排队，也不能让两次写入交错。
_CONTENT_JSON_WRITE_LOCK = threading.RLock()


class _DownloadCancelled(DraftDownloadAbort):
    """同草稿内其它文件已失败，主动中止本次下载；真实失败原因由编排层汇总。"""

    def __init__(self) -> None:
        super().__init__(
            DraftDownloadFailureKind.NETWORK_RETRY_EXHAUSTED,
            detail="download cancelled by another failure",
        )


def _raise_if_cancelled(abort_event: Optional[threading.Event]) -> None:
    if abort_event is not None and abort_event.is_set():
        raise _DownloadCancelled()


# 远程素材（草稿 JSON 中的 http(s) URL）下载：只允许公网地址，重定向逐跳校验。
_REDIRECT_HTTP_STATUSES = frozenset({301, 302, 303, 307, 308})
_MAX_REMOTE_REDIRECTS = 5


def _ensure_public_remote_url(url: str) -> None:
    """远程素材 URL 必须指向公网地址；DNS 解析失败交给实际请求重试链路。"""
    try:
        validate_public_http_url(url, require_resolvable=False)
    except UnsafeUrlError as exc:
        logger.warning(f"Blocked remote material URL: {url}, reason: {exc}")
        _abort(
            DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
            detail=f"remote URL not allowed: {exc}",
            url=url,
        )


def _get_remote_url(url: str, **kwargs) -> requests.Response:
    """请求用户提供的远程素材 URL，手动跟随重定向并逐跳做公网校验。

    requests.get 默认自动跟随重定向，会绕过入口处的地址校验；这里关闭自动
    跟随，每一跳先校验再把 Location 拼成绝对地址。
    """
    current = _normalize_http_url(url)
    for _ in range(_MAX_REMOTE_REDIRECTS + 1):
        _ensure_public_remote_url(current)
        response = _http_get(current, allow_redirects=False, **kwargs)
        if response.status_code not in _REDIRECT_HTTP_STATUSES:
            return response
        location = response.headers.get("Location")
        if not location:
            return response
        response.close()
        current = urljoin(current, location)

    _abort(
        DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
        detail="too many redirects",
        url=url,
    )


def _run_parallel_downloads(
    tasks: List[Tuple[str, Callable[[], Any]]],
    *,
    max_workers: int,
    abort_event: threading.Event,
    thread_name_prefix: str,
) -> Dict[str, Any]:
    """
    同一草稿内并行执行下载任务，key 为 URL（便于日志/去重）。

    任一任务失败会置位 abort_event，让仍在传输的任务在下一个 chunk 处停止；
    编排层只抛出第一个真实失败，避免把「被中止」误报成用户可见错误。
    """
    if not tasks:
        return {}

    results: Dict[str, Any] = {}
    first_error: Optional[DraftDownloadAbort] = None

    def _run(key: str, fn: Callable[[], Any]) -> Any:
        _raise_if_cancelled(abort_event)
        try:
            return fn()
        except _DownloadCancelled:
            raise
        except DraftDownloadAbort as exc:
            abort_event.set()
            raise
        except Exception as exc:  # noqa: BLE001 - 统一归类，避免线程内异常丢失
            abort_event.set()
            raise DraftDownloadAbort(
                DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
                detail=f"Unexpected error: {exc}",
                url=key,
            ) from exc

    with ThreadPoolExecutor(
        max_workers=max_workers, thread_name_prefix=thread_name_prefix
    ) as executor:
        future_by_key = {
            executor.submit(_run, key, fn): key for key, fn in tasks
        }
        done, not_done = wait(future_by_key, return_when=FIRST_EXCEPTION)
        for future in not_done:
            future.cancel()

        for future in done:
            exc = future.exception()
            if exc is None:
                results[future_by_key[future]] = future.result()
            elif isinstance(exc, _DownloadCancelled):
                continue
            elif first_error is None:
                first_error = exc

    if first_error is not None:
        raise first_error
    if abort_event.is_set():
        raise _DownloadCancelled()
    return results


class _DraftDownloadLockRegistry:
    """按 draft_id 串行化同一草稿的并发下载；引用计数归零后回收，避免常驻增长。"""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: Dict[str, threading.Lock] = {}
        self._refs: Dict[str, int] = {}

    @contextmanager
    def hold(self, draft_id: str) -> Generator[None, None, None]:
        with self._guard:
            lock = self._locks.get(draft_id)
            if lock is None:
                lock = threading.Lock()
                self._locks[draft_id] = lock
            self._refs[draft_id] = self._refs.get(draft_id, 0) + 1

        lock.acquire()
        try:
            yield
        finally:
            lock.release()
            with self._guard:
                remaining = self._refs.get(draft_id, 0) - 1
                if remaining <= 0:
                    self._refs.pop(draft_id, None)
                    self._locks.pop(draft_id, None)
                else:
                    self._refs[draft_id] = remaining


_DRAFT_DOWNLOAD_LOCKS = _DraftDownloadLockRegistry()
_DRAFT_DOWNLOAD_SLOTS = threading.BoundedSemaphore(_MAX_CONCURRENT_DRAFT_DOWNLOADS)


def format_draft_download_failure_message(
    result: DraftDownloadResult, draft_url: str = ""
) -> str:
    """将结构化失败结果转为用户可见错误文案（格式：草稿下载失败: XXX）。"""
    if result.ok:
        return ""
    prefix = "草稿下载失败"
    if result.kind == DraftDownloadFailureKind.NETWORK_RETRY_EXHAUSTED:
        return f"{prefix}: 网络不稳定，已多次重试仍失败，请稍后重试"
    if result.kind == DraftDownloadFailureKind.RESOURCE_UNAVAILABLE:
        if result.http_status == 416:
            return f"{prefix}: 素材断点续传失败，请稍后重试 (HTTP 416)"
        suffix = f" (HTTP {result.http_status})" if result.http_status else ""
        return f"{prefix}: 草稿或素材不存在/URL无效{suffix}"
    if result.kind == DraftDownloadFailureKind.LOCAL_IO:
        return f"{prefix}: 本地文件写入失败"
    return f"{prefix}: {draft_url or result.url or 'unknown'}"


def _result_from_abort(exc: DraftDownloadAbort) -> DraftDownloadResult:
    return DraftDownloadResult(
        ok=False,
        kind=exc.kind,
        detail=exc.detail,
        url=exc.url,
        http_status=exc.http_status,
    )


_REQUIRED_DRAFT_FILES = (
    "draft_content.json",
    "draft_meta_info.json",
)


def verify_local_draft_ready(draft_id: str, save_path: Optional[str] = None) -> DraftDownloadResult:
    """
    校验本地草稿目录是否具备进入剪映导出的最低条件。
    不完整时视为下载失败，避免误入导出流程后报 DraftNotFound。
    """
    if save_path is None:
        save_path = config.DRAFT_SAVE_PATH
    if not is_safe_file_component(draft_id):
        return DraftDownloadResult(
            ok=False,
            kind=DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
            detail="Invalid draft_id",
            url=draft_id,
        )
    target_dir = os.path.join(save_path, draft_id)
    if not is_within_directory(save_path, target_dir):
        return DraftDownloadResult(
            ok=False,
            kind=DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
            detail="Draft directory escapes save path",
            url=target_dir,
        )
    if not os.path.isdir(target_dir):
        return DraftDownloadResult(
            ok=False,
            kind=DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
            detail=f"Local draft directory missing: {target_dir}",
            url=target_dir,
        )
    for name in _REQUIRED_DRAFT_FILES:
        path = os.path.join(target_dir, name)
        if not os.path.isfile(path):
            return DraftDownloadResult(
                ok=False,
                kind=DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
                detail=f"Required draft file missing: {name}",
                url=path,
            )
    meta_path = os.path.join(target_dir, "draft_meta_info.json")
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        if not isinstance(meta, dict):
            return DraftDownloadResult(
                ok=False,
                kind=DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
                detail="draft_meta_info.json is not an object",
                url=meta_path,
            )
        if meta.get("draft_name") != draft_id:
            return DraftDownloadResult(
                ok=False,
                kind=DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
                detail=(
                    f"draft_name mismatch: expected={draft_id}, "
                    f"actual={meta.get('draft_name')!r}"
                ),
                url=meta_path,
            )
    except (OSError, json.JSONDecodeError) as e:
        return DraftDownloadResult(
            ok=False,
            kind=DraftDownloadFailureKind.LOCAL_IO,
            detail=f"Failed to read draft_meta_info.json: {e}",
            url=meta_path,
        )
    return DraftDownloadResult(ok=True)


def _localize_draft_meta_info(target_dir: str, draft_id: str) -> None:
    """
    将 draft_meta_info.json 中的名称与路径改写为本地草稿目录。

    服务端下发的 meta 常残留创建端 UUID（draft_name / draft_fold_path），
    与本地文件夹名 draft_id 不一致时，剪映首页标题对不上，导出阶段会 DraftNotFound。
    """
    meta_path = os.path.join(target_dir, "draft_meta_info.json")
    if not os.path.isfile(meta_path):
        _abort(
            DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
            detail="draft_meta_info.json missing after download",
            url=meta_path,
        )
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        if not isinstance(meta, dict):
            _abort(
                DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
                detail="draft_meta_info.json is not an object",
                url=meta_path,
            )

        # 目标目录是 <save_path>/<draft_id>，根目录取父级；
        # 不依赖全局配置，save_path 由调用方覆盖时也能写对。
        root_path = os.path.normpath(os.path.dirname(os.path.normpath(target_dir)))
        fold_path = os.path.normpath(target_dir)
        old_name = meta.get("draft_name")
        meta["draft_name"] = draft_id
        meta["draft_fold_path"] = fold_path
        meta["draft_root_path"] = root_path

        json_content = json.dumps(meta, ensure_ascii=False, indent=2)
        try:
            os.remove(meta_path)
        except OSError:
            pass
        safe_write_file(meta_path, json_content, is_binary=False)
        logger.info(
            "Localized draft_meta_info: draft_id=%s old_name=%r fold_path=%s",
            draft_id,
            old_name,
            fold_path,
        )
    except DraftDownloadAbort:
        raise
    except (OSError, json.JSONDecodeError) as e:
        logger.error("Failed to localize draft_meta_info.json: %s, error=%s", meta_path, e)
        _abort(
            DraftDownloadFailureKind.LOCAL_IO,
            detail=f"Failed to localize draft_meta_info.json: {e}",
            url=meta_path,
        )

_REQUEST_CONNECT_TIMEOUT = 10
# 单次 socket 读超时。草稿素材偶发「连接还在但长时间没有新字节」，
# 30s 会让一个卡住的连接占用并发槽位很久；10s 无新字节即中止并断点续传。
_REQUEST_READ_TIMEOUT = 10
_MAX_RETRIES = 10

# 整个下载阶段（文件列表 + 全部草稿文件 + 全部远程素材 + 其间的所有重试）共享的墙钟预算。
# 单文件已有「无进度/低速」看门狗，这里是最后的安全网。跨境 CDN（如 Cloudflare）
# 实测只有 10~300KB/s，几十 MB 素材需要十几分钟，预算过紧会把仍在推进的下载整体误杀。
_DOWNLOAD_PHASE_BUDGET_SECONDS = 1200.0

# 单文件「无新字节」看门狗：连续这么久没有收到任何数据就中止本次尝试。
# 与 _REQUEST_READ_TIMEOUT 配合，实际阻塞读最多 10s 就会抛 ReadTimeout。
_STALL_TIMEOUT_SECONDS = 10.0

# 下载进度日志：每 5s 或每 10MB 输出一次，便于区分「慢」与「卡死」。
_PROGRESS_LOG_INTERVAL_SECONDS = 5.0
_PROGRESS_LOG_INTERVAL_BYTES = 10 * 1024 * 1024

# 低速看门狗改为「相对自身基线」的劣化检测，不再使用固定带宽阈值：
# 快链路基线高、要求高；慢链路基线低、要求低；基线本身低于阈值时不做轮换，
# 交给无数据看门狗和下载阶段总预算兜底。
_DEGRADE_RATIO = 0.2
_DEGRADE_CONSECUTIVE_WINDOWS = 2
_DEGRADE_MIN_BASELINE_BYTES_PER_SEC = 256 * 1024
# 仅当当前窗口也低于该值才轮换：峰值 30MB/s 掉到 3MB/s 虽不足峰值 20%，但仍是
# 可用吞吐，频繁重连只会打断传输；真正掉到几十 KB/s 才值得换连接。
_DEGRADE_MAX_CURRENT_BYTES_PER_SEC = 256 * 1024
# 基线采用「快升慢降」：高于基线的窗口立即抬升基线，低于基线时每 5s 只衰减 2%。
# 旧 EWMA(0.3) 会跟随劣化样本一起下降，跌破 256KiB/s 门槛后看门狗永久失效。
# 2026-11-13 线上日志：82MB 素材以 20KB/s 逐窗口劣化爬了 17 分钟，重连后 2s 下完。
_BASELINE_DECAY_PER_WINDOW = 0.98
_SPEED_CHECK_WINDOW_SECONDS = 5.0

# 单次 socket 读取的块大小。不要为了吞吐盲目调大：iter_content 会攒满整块才返回，
# 块越大「无新字节/劣化」看门狗的检查间隔越长（实测 64KB 块在 50KB/s 链路首块要
# 1.7s，1KB/s 病态链路上要 64s）。8KB 在高吞吐下的额外循环开销可接受。
_READ_CHUNK_SIZE = 8 * 1024

# robocopy 仅用于触发目录扫描/复制，卡住不应拖垮整个阶段。
_ROBOCOPY_TIMEOUT_SECONDS = 120

_REQUEST_HEADERS = {
    # 标准 Chrome 120 (Windows) 请求头指纹，降低 CDN 按 UA/客户端提示限流的概率。
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "*/*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    # 禁用压缩：Range 偏移必须对应原始字节，且 Content-Length 校验才准确。
    # 这是与真实 Chrome 唯一的刻意差异（Chrome 默认 gzip, deflate, br, zstd）。
    "Accept-Encoding": "identity",
    "sec-ch-ua": '"Not_A Brand";v="8", "Chromium";v="120", "Google Chrome";v="120"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "cross-site",
}

# 网关/限流等暂时不可用，退避重试有效；500 多为 OSS/Nginx 的瞬时内部错误，与 desktop-client 一致。
# 416 不是「文件不存在」：常见于 CDN/Nginx 把上次 Range 续传的 416 缓存后，
# 后续不带 Range 的 GET 仍返回 416，属于偶发瞬时错误，应重试而非直接失败
# （desktop-client 不含 416，它在 resumableDownload 里单独处理续传边界）。
_RETRYABLE_TRANSIENT_HTTP_STATUSES = frozenset({408, 416, 429, 500, 502, 503, 504})

# 服务端错误统一为「HTTP 200 + body 里的 code」（见 src/middlewares/response.py）：
# code=0 成功，1001-2050 业务错误，9998/9999 系统内部错误；预想不到的非 200 会被
# 中间件兜底改写成 code=原始状态码。因此系统内部错误属瞬时故障，应重试。
_RETRYABLE_API_CODES = frozenset(
    {
        CustomError.INTERNAL_SERVER_ERROR.code,
        CustomError.UNKNOWN_ERROR.code,
    }
)
_NO_CACHE_HEADERS = {
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}
_TRANSIENT_HTTP_BACKOFF_MAX_SECONDS = 30
_DEFAULT_NETWORK_RETRY_DELAY_SECONDS = 1.0

# 解析失败在报错上与「域名真的不存在」无法区分：对象存储普遍用泛解析
# （bucket 被删也不会 NXDOMAIN），实际多为本地解析链路瞬时抖动。
# 因此给一个小预算快速重试，避免一次抖动直接判死；域名真不可达也只多花几秒。
_DNS_RETRY_BUDGET = 3
_DNS_RETRY_DELAY_SECONDS = 1.0
_DNS_FAILURE_MARKERS = (
    "getaddrinfo failed",
    "name or service not known",
    "nodename nor servname provided",
    "failed to resolve",
)

_NON_RETRYABLE_NETWORK_MARKERS = (
    "connection refused",
    "failed to establish a new connection",
)

# JSON/复制粘贴可能带入的不可见字符，会导致 OSS 对象 key 不匹配而 404
_INVISIBLE_URL_CHARS = ("\ufeff", "\u200b", "\u200c", "\u200d")


def _is_retryable_http_status(status_code: int) -> bool:
    return status_code in _RETRYABLE_TRANSIENT_HTTP_STATUSES


def _with_no_cache_headers(extra_headers: Optional[Dict[str, str]]) -> Dict[str, str]:
    """416 重试时绕过网关对失败 Range 响应的缓存。"""
    headers = dict(extra_headers or {})
    headers.update(_NO_CACHE_HEADERS)
    return headers


def _normalize_http_url(url: str) -> str:
    """去除首尾空白及零宽字符，避免 OSS 因 object key 偏差返回 404。"""
    if not isinstance(url, str):
        return url
    cleaned = url
    for ch in _INVISIBLE_URL_CHARS:
        cleaned = cleaned.replace(ch, "")
    return cleaned.strip()


def _is_retryable_request_exception(exc: requests.exceptions.RequestException) -> bool:
    """是否可用完整重试预算。解析失败不在此列，由 _is_dns_resolution_failure 走小预算。"""
    if isinstance(
        exc,
        (
            requests.exceptions.Timeout,
            requests.exceptions.ChunkedEncodingError,
            # 响应体解码失败最常见成因是传输被截断，属瞬时故障（它不继承 ConnectionError，
            # 不显式列出会落到「永久不可重试」）。
            requests.exceptions.ContentDecodingError,
        ),
    ):
        return True
    if isinstance(exc, requests.exceptions.ConnectionError):
        msg = str(exc).lower()
        if any(marker in msg for marker in _NON_RETRYABLE_NETWORK_MARKERS):
            return False
        return True
    return False


def _is_dns_resolution_failure(exc: requests.exceptions.RequestException) -> bool:
    """是否为 DNS 解析失败；这类错误按 _DNS_RETRY_BUDGET 快速重试后仍失败才判死。"""
    if not isinstance(exc, requests.exceptions.ConnectionError):
        return False
    msg = str(exc).lower()
    return any(marker in msg for marker in _DNS_FAILURE_MARKERS)


def _parse_retry_after_seconds(headers) -> Optional[float]:
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if raw is None or raw == "":
        return None
    try:
        seconds = int(raw)
        if seconds >= 0:
            return min(float(seconds), _TRANSIENT_HTTP_BACKOFF_MAX_SECONDS)
    except (TypeError, ValueError):
        pass
    try:
        from email.utils import parsedate_to_datetime
        from datetime import datetime, timezone

        retry_at = parsedate_to_datetime(str(raw))
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        delta = (retry_at - datetime.now(timezone.utc)).total_seconds()
        return min(max(0.0, delta), _TRANSIENT_HTTP_BACKOFF_MAX_SECONDS)
    except (TypeError, ValueError, OverflowError):
        return None
    return None


def _sleep_transient_http_backoff(
    retry_no: int, response: Optional[requests.Response] = None
) -> None:
    """限流/网关错误退避：优先 Retry-After，否则 1s 起指数增长，上限 30s。"""
    if response is not None:
        delay = _parse_retry_after_seconds(response.headers)
        if delay is not None:
            time.sleep(delay)
            return
    time.sleep(min(2 ** (retry_no - 1), _TRANSIENT_HTTP_BACKOFF_MAX_SECONDS))


def _sleep_network_retry_backoff() -> None:
    time.sleep(_DEFAULT_NETWORK_RETRY_DELAY_SECONDS)


def _sleep_dns_retry_backoff() -> None:
    time.sleep(_DNS_RETRY_DELAY_SECONDS)


def _now() -> float:
    """下载预算的取时钟入口。单调钟，不受 NTP/改系统时间影响。"""
    return time.monotonic()


def _deadline_from_budget() -> float:
    return _now() + _DOWNLOAD_PHASE_BUDGET_SECONDS


def _check_download_deadline(deadline: Optional[float], *, url: str = "") -> None:
    """总预算不足时中止下载。

    deadline 为 None 时必须先短路（在取时钟之前），内部函数被直接调用时才不会白读时钟。
    仅抛 DraftDownloadAbort：其它异常类型会被各层的 except OSError / except Exception
    误判成 LOCAL_IO / RESOURCE_UNAVAILABLE，丢掉「网络重试耗尽」的归类与对应文案。
    """
    if deadline is None:
        return
    if _now() >= deadline:
        logger.error(
            "Download phase deadline exceeded (budget %.0fs): %s",
            _DOWNLOAD_PHASE_BUDGET_SECONDS,
            url or "unknown",
        )
        _abort(
            DraftDownloadFailureKind.NETWORK_RETRY_EXHAUSTED,
            detail=f"Download phase exceeded {_DOWNLOAD_PHASE_BUDGET_SECONDS:.0f}s budget",
            url=url,
        )


def _is_retryable_api_code(code: Any) -> bool:
    """body 里的 code 是否表示瞬时故障（可重试）。业务错误码（1001-2050）不算。"""
    if not isinstance(code, int) or isinstance(code, bool):
        return False
    if code in _RETRYABLE_API_CODES:
        return True
    # 中间件兜底会把预想不到的非 200 改写为 code=原始状态码
    return _is_retryable_http_status(code)


def _handle_dns_retry(retry_no: int, exc: Exception, url: str) -> None:
    """解析失败的小预算重试：预算内仅告警（调用方睡后重试），耗尽则抛网络重试耗尽。

    耗尽后按 NETWORK_RETRY_EXHAUSTED 归类，而非 RESOURCE_UNAVAILABLE：此时仍无法区分
    「解析链路抖动」与「域名真不可达」，判成资源不可用会把用户引向错误的排查方向。
    """
    if retry_no > _DNS_RETRY_BUDGET:
        logger.error(
            f"DNS resolution failed after {_DNS_RETRY_BUDGET} retries: {url}, {exc}"
        )
        _abort(
            DraftDownloadFailureKind.NETWORK_RETRY_EXHAUSTED,
            detail=str(exc),
            url=url,
        )
    logger.warning(
        f"DNS resolution failed, retry ({retry_no}/{_DNS_RETRY_BUDGET}): {url}, {exc}"
    )


def _http_get(url: str, **kwargs) -> requests.Response:
    """发起 GET 请求，附带与 desktop-client / download.py 一致的 User-Agent。"""
    url = _normalize_http_url(url)
    headers = dict(_REQUEST_HEADERS)
    extra = kwargs.pop("headers", None)
    if extra:
        headers.update(extra)
    return requests.get(url, headers=headers, **kwargs)


# 草稿文件列表里既有 json 元数据，也有音视频/图片。仅后者需要 HTTP Range 断点续传。
_MEDIA_RESOURCE_EXTENSIONS = frozenset(
    {
        ".mp4",
        ".mov",
        ".avi",
        ".mkv",
        ".webm",
        ".m4v",
        ".flv",
        ".wmv",
        ".ts",
        ".mpeg",
        ".mpg",
        ".3gp",
        ".mp3",
        ".wav",
        ".aac",
        ".m4a",
        ".flac",
        ".ogg",
        ".wma",
        ".aiff",
        ".aif",
        ".opus",
        ".amr",
        ".jpg",
        ".jpeg",
        ".png",
        ".gif",
        ".webp",
        ".bmp",
        ".tiff",
        ".tif",
        ".heic",
        ".heif",
        ".ico",
        ".svg",
    }
)


def _extract_extension(url_or_path: str) -> str:
    """从 URL 或本地路径取出小写扩展名（忽略 query）。"""
    if not url_or_path:
        return ""
    path = urlparse(url_or_path).path if "://" in url_or_path else url_or_path
    return os.path.splitext(path)[1].lower()


def _is_media_resource(url_or_path: str) -> bool:
    """
    判断是否为需要断点续传的资源文件（视频/图片/音频）。

    json、bin、草稿元数据等返回 False，保持「失败即整文件重下」的原有行为。
    """
    return _extract_extension(url_or_path) in _MEDIA_RESOURCE_EXTENSIONS


def _local_file_size(path: str) -> int:
    """返回本地文件字节数；不存在或无法读取时视为 0。"""
    try:
        if os.path.isfile(path):
            return os.path.getsize(path)
    except OSError:
        return 0
    return 0


def _resume_request_headers(local_path: str) -> Tuple[Optional[Dict[str, str]], int]:
    """
    按本地半成品大小构造 Range 请求头。

    无半成品时返回 (None, 0)，调用方应发普通 GET，请求形态与改造前一致。
    """
    size = _local_file_size(local_path)
    if size <= 0:
        return None, 0
    return {"Range": f"bytes={size}-"}, size


def _parse_unsatisfied_range_total(headers) -> Optional[int]:
    """从 416 的 Content-Range: bytes */1234 解析远程文件总大小。"""
    if not headers:
        return None
    raw = headers.get("Content-Range") or headers.get("content-range") or ""
    match = re.match(r"bytes\s+\*/(\d+)\s*$", str(raw).strip(), flags=re.IGNORECASE)
    if not match:
        return None
    return int(match.group(1))


def _parse_int_header(headers, name: str) -> Optional[int]:
    if not headers:
        return None
    raw = headers.get(name)
    if raw is None:
        raw = headers.get(name.lower())
    if raw is None or raw == "":
        return None
    # 只接受真实响应头类型；测试里的 MagicMock 属性 int() 会返回 1，必须排除。
    if not isinstance(raw, (str, bytes, int)) or isinstance(raw, bool):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _parse_content_range_total(headers) -> Optional[int]:
    """从 206 的 Content-Range: bytes 0-99/1234 解析远程文件总大小。"""
    if not headers:
        return None
    raw = headers.get("Content-Range") or headers.get("content-range") or ""
    match = re.match(
        r"bytes\s+\d+-\d+/(\d+)\s*$", str(raw).strip(), flags=re.IGNORECASE
    )
    return int(match.group(1)) if match else None


def _expected_total_size(response, resume_from: int) -> Optional[int]:
    """根据响应头推断下载完成后的文件总大小；无法判断时返回 None。"""
    status = getattr(response, "status_code", 0)
    headers = getattr(response, "headers", None) or {}
    if status == 206:
        total = _parse_content_range_total(headers)
        if total is not None:
            return total
        length = _parse_int_header(headers, "Content-Length")
        if length is not None and resume_from > 0:
            return resume_from + length
        return length
    if status == 200:
        return _parse_int_header(headers, "Content-Length")
    return None


def _validate_downloaded_size(
    file_path: str, expected_total_size: Optional[int], url: str
) -> None:
    """校验落地文件大小；不完整时抛可重试异常，由调用方断点续传。"""
    if expected_total_size is None or expected_total_size <= 0:
        return
    actual = _local_file_size(file_path)
    if actual != expected_total_size:
        logger.warning(
            "Downloaded size mismatch: url=%s expected=%s actual=%s",
            url,
            expected_total_size,
            actual,
        )
        raise requests.exceptions.ChunkedEncodingError(
            f"incomplete download: {actual}/{expected_total_size}"
        )


def _remove_local_file(path: str) -> None:
    """删除续传残留文件；失败只记日志，由后续重试继续处理。"""
    try:
        if path and os.path.isfile(path):
            os.remove(path)
    except OSError as exc:
        logger.warning("Failed to remove stale resume file %s: %s", path, exc)


def _recover_from_unsatisfiable_range(
    status_code: int,
    headers,
    resume_from: int,
    local_path: Optional[str],
    file_url: str,
) -> Optional[str]:
    """处理 Range 续传收到的 HTTP 416。

    本地已下完时返回 ``complete``；半成品越界则删掉并返回 ``restart``；
    非续传 416 返回 None，由调用方按瞬时错误重试（并绕过网关缓存）。
    """
    if status_code != 416 or resume_from <= 0 or not local_path:
        return None
    total = _parse_unsatisfied_range_total(headers)
    local_size = _local_file_size(local_path)
    if total is not None and total > 0 and local_size == total:
        logger.info(
            "HTTP 416 resume: local file already complete (%s bytes): %s",
            local_size,
            file_url,
        )
        return "complete"
    logger.warning(
        "HTTP 416 on resume from byte %s (remote total=%s), "
        "discarding local file and re-downloading: %s",
        resume_from,
        total,
        file_url,
    )
    _remove_local_file(local_path)
    return "restart"


def _is_download_success_status(status_code: int, resume_from: int) -> bool:
    """200 始终成功；206 仅在确实携带断点（resume_from>0）时视为续传成功。"""
    if status_code == 200:
        return True
    return status_code == 206 and resume_from > 0


def _raise_progress_timeout(
    reason: str,
    *,
    url: str,
    downloaded: int,
    expected_total_size: Optional[int],
    elapsed: float,
) -> None:
    speed = downloaded / elapsed if elapsed > 0 else 0.0
    logger.warning(
        "Download %s: url=%s downloaded=%s/%s bytes elapsed=%.1fs speed=%.2fMB/s",
        reason,
        url,
        downloaded,
        expected_total_size if expected_total_size is not None else "?",
        elapsed,
        speed / 1024 / 1024,
    )
    raise requests.exceptions.ReadTimeout(
        f"download {reason}: {downloaded} bytes in {elapsed:.1f}s"
    )


def _write_http_body_to_file(
    response: requests.Response,
    file_path: str,
    *,
    append: bool,
    deadline: Optional[float] = None,
    url: str = "",
    abort_event: Optional[threading.Event] = None,
    expected_total_size: Optional[int] = None,
) -> None:
    """
    将 HTTP 响应体写入本地文件。

    append=True：断点续传，在已有内容后追加（配合 206）。
    append=False：覆盖写入（JSON 等非资源，或服务端忽略 Range 返回 200 时的整文件重下）。

    三层超时：
    1. socket 读超时 + 无新字节看门狗：10s 没有任何新字节就中止；
    2. 相对劣化看门狗：以连接自身的峰值吞吐为基线（快升慢降），掉到基线的
       20% 以下、当前速度也低于 256KiB/s，并连续两个 5s 窗口确认才中止换连接；
       基线本身低于 256KiB/s 的慢链路不轮换，避免把「本来就慢」误判成「连接变坏」；
    3. 下载阶段总预算：整个草稿的最后安全网。
    进度每 5s 或 10MB 打一条日志，便于区分「慢」和「卡死」。
    """
    parent_dir = os.path.dirname(file_path)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    mode = "ab" if append else "wb"

    started_at = _now()
    initial_size = _local_file_size(file_path) if append else 0
    downloaded = initial_size
    last_progress_at = started_at
    last_log_at = started_at
    last_log_bytes = downloaded
    last_speed_check_at = started_at
    last_speed_check_bytes = downloaded
    baseline_speed = 0.0
    speed_window_index = 0
    slow_windows = 0

    with open(file_path, mode) as out:
        for chunk in response.iter_content(chunk_size=_READ_CHUNK_SIZE):
            now = _now()
            _check_download_deadline(deadline, url=url)
            _raise_if_cancelled(abort_event)

            if chunk:
                out.write(chunk)
                downloaded += len(chunk)
                last_progress_at = now

                if (
                    now - last_log_at >= _PROGRESS_LOG_INTERVAL_SECONDS
                    or downloaded - last_log_bytes >= _PROGRESS_LOG_INTERVAL_BYTES
                ):
                    log_elapsed = max(now - last_log_at, 0.001)
                    log_speed = (downloaded - last_log_bytes) / log_elapsed
                    if expected_total_size:
                        percent = min(100.0, downloaded / expected_total_size * 100)
                        size_text = f"{downloaded}/{expected_total_size}B ({percent:.0f}%)"
                    else:
                        size_text = f"{downloaded}B"
                    logger.info(
                        "Download progress: %s %s %.2fMB/s",
                        url,
                        size_text,
                        log_speed / 1024 / 1024,
                    )
                    last_log_at = now
                    last_log_bytes = downloaded

            # 无新字节看门狗（读超时通常先触发；这里兜住 iter_content 持续返回空 chunk 的情况）。
            if now - last_progress_at > _STALL_TIMEOUT_SECONDS:
                _raise_progress_timeout(
                    "stalled (no new bytes)",
                    url=url,
                    downloaded=downloaded,
                    expected_total_size=expected_total_size,
                    elapsed=now - started_at,
                )

            # 相对劣化看门狗：基线取本次连接的峰值吞吐（快升慢降）。慢链路
            # （基线低于 _DEGRADE_MIN_BASELINE_BYTES_PER_SEC）不轮换，避免把
            # 「本来就慢」误判成「连接变坏」；快链路掉到基线 20% 以下、当前速度
            # 也低于 _DEGRADE_MAX_CURRENT_BYTES_PER_SEC，且连续两个 5s 窗口
            # 确认，才中止并换连接续传。
            if now - last_speed_check_at >= _SPEED_CHECK_WINDOW_SECONDS:
                window_elapsed = max(now - last_speed_check_at, 0.001)
                window_bytes = downloaded - last_speed_check_bytes
                window_speed = window_bytes / window_elapsed
                speed_window_index += 1
                update_baseline = True

                if (
                    speed_window_index > 1
                    and baseline_speed >= _DEGRADE_MIN_BASELINE_BYTES_PER_SEC
                ):
                    if (
                        window_speed < baseline_speed * _DEGRADE_RATIO
                        and window_speed < _DEGRADE_MAX_CURRENT_BYTES_PER_SEC
                    ):
                        slow_windows += 1
                        # 疑似劣化期间冻结基线：否则基线会被劣化样本拉低，
                        # 第二个慢窗口可能因基线跌破门槛而漏报。
                        update_baseline = False
                    else:
                        slow_windows = 0
                    if slow_windows >= _DEGRADE_CONSECUTIVE_WINDOWS:
                        _raise_progress_timeout(
                            f"degraded below 20% of baseline "
                            f"({baseline_speed / 1024:.0f}KB/s)",
                            url=url,
                            downloaded=downloaded,
                            expected_total_size=expected_total_size,
                            elapsed=now - started_at,
                        )
                else:
                    slow_windows = 0

                if update_baseline:
                    # 快升慢降：峰值窗口立即抬高基线；低于基线时只做 2%/窗口
                    # 的衰减，避免基线跟着逐窗口劣化一起沉下去直到看门狗失效。
                    if window_speed > baseline_speed:
                        baseline_speed = window_speed
                    else:
                        baseline_speed = max(
                            window_speed,
                            baseline_speed * _BASELINE_DECAY_PER_WINDOW,
                        )
                last_speed_check_at = now
                last_speed_check_bytes = downloaded


def _resolve_download_target_path(
    file_url: str, target_dir: str
) -> Tuple[str, Optional[str]]:
    """解析 file_url 对应的本地完整路径及 URL 中的草稿 ID。"""
    parsed_url = urlparse(file_url)
    path_parts = parsed_url.path.split("/")
    url_draft_id = None
    for part in path_parts:
        if re.match(r"^\d{8,}.*$", part) and len(part) >= 10:
            url_draft_id = part
            break
    draft_id_index = -1
    if url_draft_id:
        for i, part in enumerate(path_parts):
            if url_draft_id in part:
                draft_id_index = i
                break
    if draft_id_index != -1:
        rel_path_parts = path_parts[draft_id_index + 1:]
    else:
        rel_path_parts = path_parts[1:]
    rel_path = os.path.join(*rel_path_parts) if rel_path_parts else ""

    full_file_path = os.path.join(target_dir, rel_path) if rel_path else target_dir

    # URL 路径里可能包含 ../、绝对路径或空路径，必须保证落盘位置仍在草稿目录内
    if not rel_path or not is_within_directory(target_dir, full_file_path):
        _abort(
            DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
            detail=f"unsafe file path in URL: {rel_path!r}",
            url=file_url,
        )
    return full_file_path, url_draft_id


def _sync_draft_info_from_content(target_dir: str) -> bool:
    """draft_content.json 与 draft_info.json 内容一致，由前者原子复制生成后者。"""
    content_path = os.path.join(target_dir, "draft_content.json")
    info_path = os.path.join(target_dir, "draft_info.json")
    if not os.path.isfile(content_path):
        logger.error(
            "draft_content.json missing, cannot create draft_info.json: %s",
            target_dir,
        )
        return False
    try:
        with open(content_path, "rb") as f:
            content = f.read()
        with _CONTENT_JSON_WRITE_LOCK:
            safe_write_file(info_path, content, is_binary=True)
        logger.info("draft_info.json copied from draft_content.json: %s", info_path)
        return True
    except OSError as e:
        logger.error(
            "Failed to copy draft_content.json to draft_info.json: %s, error: %s",
            info_path,
            e,
        )
        return False


def safe_write_file(file_path: str, file_content: bytes, is_binary: bool = True):
    """
    原子写入文件：先写同目录临时文件，fsync 后用 os.replace 覆盖目标。

    旧实现「O_EXCL 失败 -> 删除 -> 重建」在并发/崩溃场景下存在目标文件缺失或
    只写了一半的窗口，剪映可能读到损坏的 draft_content.json。os.replace 在同一
    文件系统内是原子的，读者只会看到旧内容或完整的新内容。

    Args:
        file_path: 文件路径
        file_content: 文件内容（str 或 bytes）
        is_binary: 是否为二进制内容
    """
    parent_dir = os.path.dirname(file_path) or "."
    os.makedirs(parent_dir, exist_ok=True)

    if isinstance(file_content, str):
        payload = file_content.encode("utf-8")
    else:
        payload = file_content or b""

    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{os.path.basename(file_path)}.", suffix=".tmp", dir=parent_dir
    )
    try:
        with os.fdopen(fd, "wb") as tmp_file:
            if payload:
                tmp_file.write(payload)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        # mkstemp 固定 0600；恢复为常规可读写权限，避免剪映/其它进程读不到。
        # Windows 上 chmod 只影响只读位，0o644 等价于可写。
        try:
            os.chmod(tmp_path, 0o644)
        except OSError:
            pass
        os.replace(tmp_path, file_path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def extract_draft_id_from_url(url: str) -> Optional[str]:
    """
    从URL中提取draft_id参数
    
    Args:
        url: 草稿URL
        
    Returns:
        draft_id: 草稿ID，如果找不到则返回None
    """
    try:
        parsed_url = urlparse(url)
        query_params = parse_qs(parsed_url.query)
        draft_ids = query_params.get('draft_id', [])
        return draft_ids[0] if draft_ids else None
    except Exception as e:
        logger.error(f"Failed to parse URL: {url}, error: {e}")
        return None


def download_draft(draft_url: str, save_path: Optional[str] = None) -> bool:
    """
    下载草稿文件到指定目录
    
    Args:
        draft_url: 草稿URL
        save_path: 保存路径，默认为config.DRAFT_SAVE_PATH
        
    Returns:
        bool: 下载是否成功
    """
    return download_draft_with_result(draft_url, save_path).ok


def download_draft_with_result(
    draft_url: str, save_path: Optional[str] = None, *, deadline: Optional[float] = None
) -> DraftDownloadResult:
    """
    下载草稿并返回结构化结果（含失败分类）。

    deadline: 单调钟时间戳；None 时按 _DOWNLOAD_PHASE_BUDGET_SECONDS 从现在起算。
        在入口处计算一次并向下传递，绝不层层重置，否则重试会突破总预算。

    Returns:
        DraftDownloadResult: ok=True 表示成功；失败时 kind 区分资源不可用与网络重试耗尽等。
    """
    draft_id = extract_draft_id_from_url(draft_url)
    if not draft_id:
        logger.error(f"Cannot extract draft_id from URL: {draft_url}")
        return DraftDownloadResult(
            ok=False,
            kind=DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
            detail="Cannot extract draft_id from URL",
            url=draft_url,
        )

    # draft_id 会直接参与本地目录拼接：必须是安全的单级路径组件，防止 ../ 逃逸
    if not is_safe_file_component(draft_id):
        logger.error(f"Invalid draft_id in URL: {draft_id!r}")
        return DraftDownloadResult(
            ok=False,
            kind=DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
            detail="Invalid draft_id in URL",
            url=draft_url,
        )

    if save_path is None:
        save_path = config.DRAFT_SAVE_PATH

    target_dir = os.path.join(save_path, draft_id)
    if not is_within_directory(save_path, target_dir):
        logger.error(f"Target directory escapes save path: {target_dir!r}")
        return DraftDownloadResult(
            ok=False,
            kind=DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
            detail="Target directory escapes save path",
            url=draft_url,
        )

    # 同一草稿串行下载（不同 draft_url 可能指向同一 draft_id），
    # 全局最多 3 个草稿同时进入下载阶段。
    with _DRAFT_DOWNLOAD_LOCKS.hold(draft_id):
        _DRAFT_DOWNLOAD_SLOTS.acquire()
        try:
            # 排队等待槽位的时间不计入下载预算，也不计入耗时统计。
            if deadline is None:
                deadline = _deadline_from_budget()
            started_at = _now()

            prepare_target_directory(save_path, draft_id)
            dequeue_path(target_dir)

            logger.info(f"Downloading draft {draft_id} to {target_dir}")

            download_ok = False
            try:
                files = _get_draft_files_list(draft_url, deadline=deadline)
                if not files:
                    logger.error(f"Cannot get draft file list: {draft_id}")
                    _abort(
                        DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
                        detail=f"Empty draft file list: {draft_id}",
                        url=draft_url,
                    )
                _download_all_files(files, target_dir, draft_id, deadline=deadline)
                download_ok = True
                return DraftDownloadResult(ok=True)
            except DraftDownloadAbort as exc:
                if not exc.url:
                    exc.url = draft_url
                logger.error(
                    "Draft download failed: draft_id=%s kind=%s detail=%s url=%s http_status=%s",
                    draft_id,
                    exc.kind.value,
                    exc.detail,
                    exc.url,
                    exc.http_status,
                )
                return _result_from_abort(exc)
            finally:
                logger.info(
                    "Draft %s download %s in %.2fs",
                    draft_id,
                    "finished" if download_ok else "failed",
                    _now() - started_at,
                )
        finally:
            _DRAFT_DOWNLOAD_SLOTS.release()


def get_draft_files_list(draft_url: str) -> list:
    """
    获取草稿文件列表
    
    Args:
        draft_url: 草稿URL
        
    Returns:
        list: 文件URL列表；失败时返回空列表（兼容旧调用方）
    """
    try:
        return _get_draft_files_list(draft_url)
    except DraftDownloadAbort:
        return []


def _get_draft_files_list(draft_url: str, *, deadline: Optional[float] = None) -> list:
    """获取草稿文件列表；失败时抛出 DraftDownloadAbort。"""
    dns_retry_count = 0
    for attempt in range(_MAX_RETRIES + 1):
        _check_download_deadline(deadline, url=draft_url)
        try:
            response = _http_get(
                draft_url,
                timeout=(_REQUEST_CONNECT_TIMEOUT, _REQUEST_READ_TIMEOUT),
            )

            if response.status_code != 200:
                if (
                    _is_retryable_http_status(response.status_code)
                    and attempt < _MAX_RETRIES
                ):
                    retry_no = attempt + 1
                    logger.warning(
                        "Transient HTTP %s while fetching draft file list, retry (%s/%s)",
                        response.status_code,
                        retry_no,
                        _MAX_RETRIES,
                    )
                    response.close()
                    _sleep_transient_http_backoff(retry_no, response)
                    continue
                status = response.status_code
                response.close()
                logger.error(
                    f"Failed to get draft file list, HTTP status: {status}"
                )
                if _is_retryable_http_status(status):
                    _abort(
                        DraftDownloadFailureKind.NETWORK_RETRY_EXHAUSTED,
                        detail=f"Draft file list HTTP {status} after retries",
                        url=draft_url,
                        http_status=status,
                    )
                _abort(
                    DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
                    detail=f"Draft file list HTTP {status}",
                    url=draft_url,
                    http_status=status,
                )

            try:
                json_data = response.json()
            except json.JSONDecodeError as e:
                # 多为网关返回截断响应或 HTML 错误页，属瞬时故障，退避后重试。
                if attempt < _MAX_RETRIES:
                    retry_no = attempt + 1
                    logger.warning(
                        f"Failed to parse draft list JSON, retry "
                        f"({retry_no}/{_MAX_RETRIES}): {e}"
                    )
                    response.close()
                    _sleep_network_retry_backoff()
                    continue
                logger.error(f"Failed to parse draft list JSON: {e}")
                _abort(
                    DraftDownloadFailureKind.NETWORK_RETRY_EXHAUSTED,
                    detail=f"Failed to parse draft list JSON: {e}",
                    url=draft_url,
                )

            if json_data.get('code') != 0:
                code = json_data.get('code')
                message = json_data.get('message', 'unknown error')
                if _is_retryable_api_code(code):
                    # 服务端错误码在 body 里而非 HTTP 状态，这里才是真实错误路径
                    if attempt < _MAX_RETRIES:
                        retry_no = attempt + 1
                        logger.warning(
                            f"Draft file list API transient error (code={code}), "
                            f"retry ({retry_no}/{_MAX_RETRIES}): {message}"
                        )
                        response.close()
                        _sleep_network_retry_backoff()
                        continue
                    logger.error(
                        f"Failed to get draft file list after {_MAX_RETRIES} "
                        f"retries: code={code}, {message}"
                    )
                    _abort(
                        DraftDownloadFailureKind.NETWORK_RETRY_EXHAUSTED,
                        detail=f"Draft file list API code={code} after retries: {message}",
                        url=draft_url,
                    )
                logger.error(f"Failed to get draft file list: {message}")
                _abort(
                    DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
                    detail=f"Draft file list API error: {message}",
                    url=draft_url,
                )

            files = json_data.get('files', [])
            logger.info(f"Fetched {len(files)} draft file(s)")
            return files
        except DraftDownloadAbort:
            raise
        except requests.exceptions.RequestException as e:
            if _is_dns_resolution_failure(e):
                dns_retry_count += 1
                _handle_dns_retry(dns_retry_count, e, draft_url)
                _sleep_dns_retry_backoff()
                continue
            if not _is_retryable_request_exception(e) or attempt >= _MAX_RETRIES:
                if attempt >= _MAX_RETRIES and _is_retryable_request_exception(e):
                    logger.error(
                        f"Network error while fetching draft file list after {_MAX_RETRIES} retries: {e}"
                    )
                    _abort(
                        DraftDownloadFailureKind.NETWORK_RETRY_EXHAUSTED,
                        detail=str(e),
                        url=draft_url,
                    )
                logger.error(
                    f"Network error while fetching draft file list is not retryable: {e}"
                )
                _abort(
                    DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
                    detail=str(e),
                    url=draft_url,
                )

            retry_no = attempt + 1
            logger.warning(
                f"Network error while fetching draft file list, retry ({retry_no}/{_MAX_RETRIES}): {e}"
            )
            _sleep_network_retry_backoff()
        except Exception as e:
            logger.error(f"Unexpected error while fetching draft file list: {e}")
            _abort(
                DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
                detail=f"Unexpected error: {e}",
                url=draft_url,
            )
    _abort(
        DraftDownloadFailureKind.NETWORK_RETRY_EXHAUSTED,
        detail="Draft file list fetch exhausted retries",
        url=draft_url,
    )
    return []  # pragma: no cover


def download_all_files(files: list, target_dir: str, draft_id: str) -> bool:
    """
    下载所有草稿文件
    
    Args:
        files: 文件URL列表
        target_dir: 目标目录
        draft_id: 草稿ID
        
    Returns:
        bool: 是否全部下载成功
    """
    try:
        _download_all_files(files, target_dir, draft_id)
        return True
    except DraftDownloadAbort:
        return False


def _download_all_files(
    files: list, target_dir: str, draft_id: str, *, deadline: Optional[float] = None
) -> None:
    """并发下载所有草稿文件（单草稿上限 6 路）；任一失败快速中止。

    draft_content.json 先只落原始字节，等所有文件下载结束后再统一改写并
    本地化远程素材，避免并发写把草稿文件写坏。
    """
    started_at = _now()
    skipped_draft_info = 0
    download_urls: List[str] = []
    content_targets: List[Tuple[str, Optional[str]]] = []
    seen_targets = set()

    for file_url in files:
        full_path, url_draft_id = _resolve_download_target_path(file_url, target_dir)
        if os.path.basename(full_path) == "draft_info.json":
            skipped_draft_info += 1
            logger.debug(
                "Skip draft_info.json download (will copy from draft_content.json): %s",
                file_url,
            )
            continue

        # 同一本地路径只下载一次：文件列表里出现重复条目时，两个线程同时写
        # 同一个文件才是真正的损坏来源（尤其是 draft_content.json）。
        target_key = os.path.normcase(os.path.abspath(full_path))
        if target_key in seen_targets:
            logger.warning(
                "Duplicate draft file target skipped: url=%s path=%s",
                file_url,
                full_path,
            )
            continue
        seen_targets.add(target_key)
        download_urls.append(file_url)
        if full_path.endswith("draft_content.json"):
            content_targets.append((full_path, url_draft_id))

    abort_event = threading.Event()
    tasks: List[Tuple[str, Callable[[], Any]]] = [
        (
            file_url,
            lambda url=file_url: _download_single_file(
                url,
                target_dir,
                deadline=deadline,
                abort_event=abort_event,
                localize_json=False,
            ),
        )
        for file_url in download_urls
    ]
    logger.info(
        "Downloading %s draft file(s) with up to %s concurrent workers: draft_id=%s",
        len(tasks),
        DRAFT_FILE_DOWNLOAD_MAX_CONCURRENT,
        draft_id,
    )
    _run_parallel_downloads(
        tasks,
        max_workers=DRAFT_FILE_DOWNLOAD_MAX_CONCURRENT,
        abort_event=abort_event,
        thread_name_prefix=f"draft_{draft_id[-8:]}_file",
    )

    # 所有文件已落盘，这里只剩单线程改写 content.json（写操作本身再加锁）。
    for content_path, url_draft_id in content_targets:
        _check_download_deadline(deadline, url=content_path)
        _update_json_file_paths(
            content_path, target_dir, url_draft_id, deadline=deadline
        )

    if skipped_draft_info > 0:
        if not _sync_draft_info_from_content(target_dir):
            _abort(
                DraftDownloadFailureKind.LOCAL_IO,
                detail="Failed to sync draft_info.json from draft_content.json",
            )

    # 必须在 robocopy 扫描前改写 meta，否则剪映可能按错误 draft_name 索引
    _localize_draft_meta_info(target_dir, draft_id)
    trigger_directory_scan_with_robocopy(target_dir)

    elapsed = _now() - started_at
    logger.info(
        "Draft %s download finished in %.2fs: files=%s, skipped_draft_info=%s",
        draft_id,
        elapsed,
        len(download_urls),
        skipped_draft_info,
    )


def download_single_file(file_url: str, target_dir: str) -> bool:
    """
    下载单个文件并保持目录结构
    
    Args:
        file_url: 文件URL
        target_dir: 目标目录
        
    Returns:
        bool: 是否下载成功
    """
    try:
        _download_single_file(file_url, target_dir)
        return True
    except DraftDownloadAbort:
        return False


def _download_single_file(
    file_url: str,
    target_dir: str,
    *,
    deadline: Optional[float] = None,
    abort_event: Optional[threading.Event] = None,
    localize_json: bool = True,
) -> None:
    """下载单个文件；失败时抛出 DraftDownloadAbort。

    重试沿用本地半成品做 Range 续传（媒体文件），每次重试都重新读取本地大小，
    因此网络抖动中断后最多只回退到最后一个 chunk，而不是从头再来。
    """
    retry_count = 0
    dns_retry_count = 0

    full_file_path, url_draft_id = _resolve_download_target_path(file_url, target_dir)
    # 仅视频/图片/音频走 Range 续传；json 等仍每次整文件覆盖下载。
    enable_resume = _is_media_resource(file_url) or _is_media_resource(full_file_path)
    bypass_cache = False

    while retry_count <= _MAX_RETRIES:
        _raise_if_cancelled(abort_event)
        _check_download_deadline(deadline, url=file_url)
        try:
            extra_headers = None
            resume_from = 0
            if enable_resume:
                extra_headers, resume_from = _resume_request_headers(full_file_path)
                if resume_from > 0:
                    logger.info(
                        "Resume media download from byte %s: %s",
                        resume_from,
                        file_url,
                    )
            if bypass_cache:
                extra_headers = _with_no_cache_headers(extra_headers)

            get_kwargs = {
                "timeout": (_REQUEST_CONNECT_TIMEOUT, _REQUEST_READ_TIMEOUT),
                "stream": True,
            }
            # 无半成品时不传 headers，保持与改造前完全相同的 GET 调用形态。
            if extra_headers:
                get_kwargs["headers"] = extra_headers

            response = _http_get(file_url, **get_kwargs)
            try:
                if not _is_download_success_status(response.status_code, resume_from):
                    if response.status_code == 416:
                        bypass_cache = True
                    range_action = _recover_from_unsatisfiable_range(
                        response.status_code,
                        response.headers,
                        resume_from,
                        full_file_path,
                        file_url,
                    )
                    if range_action == "complete":
                        return
                    if range_action == "restart":
                        retry_count += 1
                        if retry_count > _MAX_RETRIES:
                            status = response.status_code
                            logger.error(
                                "HTTP 416 resume recovery failed after %s retries, URL: %s",
                                _MAX_RETRIES,
                                file_url,
                            )
                            _abort(
                                DraftDownloadFailureKind.NETWORK_RETRY_EXHAUSTED,
                                detail=f"HTTP {status} after {_MAX_RETRIES} retries",
                                url=file_url,
                                http_status=status,
                            )
                        continue
                    if not _is_retryable_http_status(response.status_code):
                        status = response.status_code
                        logger.error(
                            "Download failed (HTTP %s, not retryable), URL: %s",
                            status,
                            file_url,
                        )
                        _abort(
                            DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
                            detail=f"HTTP {status}, not retryable",
                            url=file_url,
                            http_status=status,
                        )
                    retry_count += 1
                    if retry_count > _MAX_RETRIES:
                        status = response.status_code
                        logger.error(
                            "Transient HTTP %s, download failed after %s retries, URL: %s",
                            status,
                            _MAX_RETRIES,
                            file_url,
                        )
                        _abort(
                            DraftDownloadFailureKind.NETWORK_RETRY_EXHAUSTED,
                            detail=f"HTTP {status} after {_MAX_RETRIES} retries",
                            url=file_url,
                            http_status=status,
                        )
                    logger.warning(
                        "Transient HTTP %s, retry (%s/%s), URL: %s",
                        response.status_code,
                        retry_count,
                        _MAX_RETRIES,
                        file_url,
                    )
                    _sleep_transient_http_backoff(retry_count, response)
                    continue

                # 206：从断点追加；200：整文件覆盖（含服务端忽略 Range 的情况）。
                append = response.status_code == 206 and resume_from > 0
                if resume_from > 0 and response.status_code == 200:
                    logger.info(
                        "Server ignored Range, re-downloading from start: %s",
                        file_url,
                    )
                expected_total_size = _expected_total_size(response, resume_from)
                _write_http_body_to_file(
                    response,
                    full_file_path,
                    append=append,
                    deadline=deadline,
                    url=file_url,
                    abort_event=abort_event,
                    expected_total_size=expected_total_size,
                )
            finally:
                response.close()

            # 服务端提前正常关闭连接时 iter_content 可能不报错，必须按 Content-Length
            # 再校验一次，避免把截断文件当成功。
            _validate_downloaded_size(full_file_path, expected_total_size, file_url)

            # 并发下载时由 _download_all_files 在全部文件落盘后统一处理，
            # 避免 content.json 的「下载 -> 改写」与其它文件的并发写交错。
            if localize_json and full_file_path.endswith("draft_content.json"):
                _update_json_file_paths(
                    full_file_path, target_dir, url_draft_id, deadline=deadline
                )

            return

        except DraftDownloadAbort:
            raise
        except requests.exceptions.RequestException as e:
            if _is_dns_resolution_failure(e):
                dns_retry_count += 1
                _handle_dns_retry(dns_retry_count, e, file_url)
                _sleep_dns_retry_backoff()
                continue
            if not _is_retryable_request_exception(e):
                logger.error(
                    f"Network error is not retryable: {e}, URL: {file_url}"
                )
                _abort(
                    DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
                    detail=str(e),
                    url=file_url,
                )
            retry_count += 1
            if retry_count > _MAX_RETRIES:
                logger.error(
                    f"Network error, download failed after {_MAX_RETRIES} retries: {e}, URL: {file_url}"
                )
                _abort(
                    DraftDownloadFailureKind.NETWORK_RETRY_EXHAUSTED,
                    detail=str(e),
                    url=file_url,
                )
            logger.warning(
                "Network error, retry (%s/%s): %s, downloaded=%s bytes, URL: %s",
                retry_count,
                _MAX_RETRIES,
                e,
                _local_file_size(full_file_path),
                file_url,
            )
            _sleep_network_retry_backoff()
        except OSError as e:
            logger.error(f"File write error, download failed: {e}, URL: {file_url}")
            _abort(
                DraftDownloadFailureKind.LOCAL_IO,
                detail=str(e),
                url=file_url,
            )
        except Exception as e:
            logger.error(f"Unexpected error while downloading file: {e}, URL: {file_url}")
            _abort(
                DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
                detail=f"Unexpected error: {e}",
                url=file_url,
            )


def update_json_file_paths(json_file_path: str, target_dir: str, draft_id: str) -> bool:
    """将服务端路径前缀换成本地，并下载 materials 中的 URL 素材；失败返回 False。"""
    try:
        _update_json_file_paths(json_file_path, target_dir, draft_id)
        return True
    except DraftDownloadAbort:
        return False


def _update_json_file_paths(
    json_file_path: str,
    target_dir: str,
    draft_id: str,
    *,
    deadline: Optional[float] = None,
) -> None:
    """更新 draft_content 路径并本地化远程素材；失败抛出 DraftDownloadAbort。"""
    try:
        with open(json_file_path, 'r', encoding='utf-8') as f:
            data = json.load(f)

        remote_prefix = f"/app/output/draft/{draft_id}/"
        # 以实际目标目录为准（save_path 可被调用方覆盖），而不是全局配置。
        local_prefix = os.path.normpath(target_dir).replace('/', os.sep) + os.sep

        updated_data = update_material_paths(data, remote_prefix, local_prefix)

        try:
            _localize_remote_material_paths(updated_data, target_dir, deadline=deadline)
        except DraftDownloadAbort:
            logger.error(
                f"Remote material localization failed after retries; skip JSON update: {json_file_path}"
            )
            raise

        json_content = json.dumps(updated_data, ensure_ascii=False, indent=2)
        # 串行化 content.json 的最终写入；safe_write_file 内部用临时文件 + os.replace，
        # 即使进程在写入中途退出，剪映也只会看到完整的旧文件或完整的新文件。
        with _CONTENT_JSON_WRITE_LOCK:
            safe_write_file(json_file_path, json_content, is_binary=False)

        logger.debug(f"Updated paths in JSON file: {json_file_path}")
    except DraftDownloadAbort:
        raise
    except json.JSONDecodeError as e:
        logger.error(f"JSON decode error: {e}, file: {json_file_path}")
        _abort(
            DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
            detail=f"JSON decode error: {e}",
            url=json_file_path,
        )
    except OSError as e:
        logger.error(f"Failed to update JSON paths: {e}, file: {json_file_path}")
        _abort(
            DraftDownloadFailureKind.LOCAL_IO,
            detail=str(e),
            url=json_file_path,
        )
    except Exception as e:
        logger.error(f"Failed to update JSON paths: {e}, file: {json_file_path}")
        _abort(
            DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
            detail=str(e),
            url=json_file_path,
        )


def update_material_paths(data, remote_prefix: str, local_prefix: str):
    """
    更新材料路径，处理JSON中materials下的音频和视频路径
    
    Args:
        data: JSON数据
        remote_prefix: 远程路径前缀
        local_prefix: 本地路径前缀
        
    Returns:
        更新后的数据
    """
    if isinstance(data, dict):
        # 检查是否是materials结构
        if 'materials' in data:
            materials = data.get('materials', {})
            if isinstance(materials, dict):
                # 处理音频和视频路径
                audios = materials.get('audios', [])
                videos = materials.get('videos', [])
                
                # 更新音频路径
                for audio in audios:
                    if isinstance(audio, dict) and 'path' in audio:
                        audio['path'] = update_single_path(audio['path'], remote_prefix, local_prefix)
                
                # 更新视频路径
                for video in videos:
                    if isinstance(video, dict) and 'path' in video:
                        video['path'] = update_single_path(video['path'], remote_prefix, local_prefix)

        # 递归处理其他键值
        updated_dict = {}
        for key, value in data.items():
            updated_dict[key] = update_material_paths(value, remote_prefix, local_prefix)
        return updated_dict
    elif isinstance(data, list):
        # 处理列表中的每个元素
        return [update_material_paths(item, remote_prefix, local_prefix) for item in data]
    elif isinstance(data, str):
        # 检查是否是以远程路径开头的路径
        if data.startswith(remote_prefix):
            # 提取远程前缀后的相对路径部分
            relative_path = data[len(remote_prefix):]
            # 将相对路径部分从Linux风格转换为Windows风格
            relative_path_windows = relative_path.replace('/', os.sep)
            # 组合成本地路径
            new_path = local_prefix + relative_path_windows
            # 验证文件是否存在
            if not os.path.exists(new_path):
                logger.warning(f"File missing after path rewrite: {new_path}")
            return new_path
        return data
    else:
        # 其他类型的数据保持不变
        return data


def update_single_path(path: str, remote_prefix: str, local_prefix: str) -> str:
    """
    更新单个路径值
    
    Args:
        path: 原始路径
        remote_prefix: 远程路径前缀
        local_prefix: 本地路径前缀
        
    Returns:
        更新后的路径
    """
    if isinstance(path, str) and path.startswith(remote_prefix):
        # 提取远程前缀后的相对路径部分
        relative_path = path[len(remote_prefix):]
        # 将相对路径部分从Linux风格转换为Windows风格
        relative_path_windows = relative_path.replace('/', os.sep)
        # 组合成本地路径
        new_path = local_prefix + relative_path_windows
        return new_path
    return path


def _is_http_url(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    parsed = urlparse(_normalize_http_url(value))
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _safe_name(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", name).strip(" .") or "material"


def _infer_local_subdir(material_type: str, material: Dict[str, Any]) -> str:
    if material_type == "audios":
        return "audios"
    if material_type == "videos":
        return "images" if material.get("type") == "photo" else "videos"
    return "misc"


_CONTENT_TYPE_EXT_OVERRIDES = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
}


_GENERIC_MIME_TYPES = frozenset({
    "application/octet-stream",
    "binary/octet-stream",
})


def _infer_ext_from_content_type(content_type: Optional[str], fallback: str) -> str:
    if not content_type:
        return fallback
    mime = content_type.split(";")[0].strip().lower()
    if mime in _GENERIC_MIME_TYPES:
        return fallback
    ext = _CONTENT_TYPE_EXT_OVERRIDES.get(mime) or mimetypes.guess_extension(mime)
    if ext == ".jpe":
        ext = ".jpg"
    return ext or fallback


def _build_material_filename(base_name: str, ext: str) -> str:
    return base_name if base_name.lower().endswith(ext.lower()) else f"{base_name}{ext}"


def _download_remote_material(
    file_url: str,
    target_dir: str,
    sub_dir: str,
    base_name: str,
    fallback_ext: str,
) -> Optional[str]:
    """下载 URL 素材，根据响应 Content-Type 确定扩展名并保存到本地。失败返回 None。"""
    try:
        return _download_remote_material_raising(
            file_url, target_dir, sub_dir, base_name, fallback_ext
        )
    except DraftDownloadAbort:
        return None


def _download_remote_material_raising(
    file_url: str,
    target_dir: str,
    sub_dir: str,
    base_name: str,
    fallback_ext: str,
    *,
    deadline: Optional[float] = None,
    abort_event: Optional[threading.Event] = None,
) -> str:
    """下载 URL 素材；失败抛出 DraftDownloadAbort。"""
    # 本函数只拉取音视频/图片（含无扩展名的 CDN URL），始终允许断点续传。
    local_path: Optional[str] = None
    bypass_cache = False
    dns_retry_count = 0
    # 只统计「本轮没有新字节落盘」的失败。断点续传只要仍在推进就不消耗重试次数，
    # 否则跨境慢速素材（实测 10~300KB/s）会在到达终点前把 10 次预算耗尽。
    retry_count = 0
    while retry_count <= _MAX_RETRIES:
        retry_start_size = _local_file_size(local_path) if local_path else 0
        response = None
        _raise_if_cancelled(abort_event)
        _check_download_deadline(deadline, url=file_url)
        try:
            extra_headers = None
            resume_from = 0
            if local_path:
                extra_headers, resume_from = _resume_request_headers(local_path)
                if resume_from > 0:
                    logger.info(
                        "Resume remote material from byte %s: %s",
                        resume_from,
                        file_url,
                    )
            if bypass_cache:
                extra_headers = _with_no_cache_headers(extra_headers)

            get_kwargs = {
                "timeout": (_REQUEST_CONNECT_TIMEOUT, _REQUEST_READ_TIMEOUT),
                "stream": True,
            }
            if extra_headers:
                get_kwargs["headers"] = extra_headers

            response = _get_remote_url(file_url, **get_kwargs)
            if not _is_download_success_status(response.status_code, resume_from):
                if response.status_code == 416:
                    bypass_cache = True
                range_action = _recover_from_unsatisfiable_range(
                    response.status_code,
                    response.headers,
                    resume_from,
                    local_path,
                    file_url,
                )
                if range_action == "complete":
                    return local_path
                if range_action == "restart":
                    retry_count += 1
                    if retry_count > _MAX_RETRIES:
                        status = response.status_code
                        logger.error(
                            "HTTP 416 resume recovery failed after %s retries: %s",
                            _MAX_RETRIES,
                            file_url,
                        )
                        _abort(
                            DraftDownloadFailureKind.NETWORK_RETRY_EXHAUSTED,
                            detail=f"HTTP {status} after {_MAX_RETRIES} retries",
                            url=file_url,
                            http_status=status,
                        )
                    continue
                if not _is_retryable_http_status(response.status_code):
                    status = response.status_code
                    logger.error(
                        f"Remote material download failed (HTTP {status}), "
                        f"not retryable: {file_url}"
                    )
                    _abort(
                        DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
                        detail=f"HTTP {status}, not retryable",
                        url=file_url,
                        http_status=status,
                    )
                retry_count += 1
                if retry_count > _MAX_RETRIES:
                    status = response.status_code
                    logger.error(
                        f"Remote material download failed (HTTP {status}) "
                        f"after {_MAX_RETRIES} retries: {file_url}"
                    )
                    _abort(
                        DraftDownloadFailureKind.NETWORK_RETRY_EXHAUSTED,
                        detail=f"HTTP {status} after {_MAX_RETRIES} retries",
                        url=file_url,
                        http_status=status,
                    )
                retry_no = retry_count
                logger.warning(
                    f"Remote material download transient HTTP {response.status_code}, "
                    f"retry ({retry_no}/{_MAX_RETRIES}): {file_url}"
                )
                _sleep_transient_http_backoff(retry_no, response)
                response.close()
                continue

            if local_path is None:
                ext = _infer_ext_from_content_type(
                    response.headers.get("Content-Type"), fallback_ext
                )
                filename = _build_material_filename(base_name, ext)
                local_path = os.path.join(target_dir, "assets", sub_dir, filename)
                if not is_within_directory(target_dir, local_path):
                    _abort(
                        DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
                        detail=f"unsafe remote material path: {filename!r}",
                        url=file_url,
                    )

            append = response.status_code == 206 and resume_from > 0
            if resume_from > 0 and response.status_code == 200:
                logger.info(
                    "Server ignored Range, re-downloading from start: %s",
                    file_url,
                )
            expected_total_size = _expected_total_size(response, resume_from)
            _write_http_body_to_file(
                response,
                local_path,
                append=append,
                deadline=deadline,
                url=file_url,
                abort_event=abort_event,
                expected_total_size=expected_total_size,
            )
            _validate_downloaded_size(local_path, expected_total_size, file_url)
            return local_path
        except DraftDownloadAbort:
            raise
        except requests.exceptions.RequestException as e:
            if _is_dns_resolution_failure(e):
                dns_retry_count += 1
                _handle_dns_retry(dns_retry_count, e, file_url)
                _sleep_dns_retry_backoff()
                continue
            if not _is_retryable_request_exception(e):
                logger.error(
                    f"Remote material download failed, not retryable: {file_url}, error: {e}"
                )
                _abort(
                    DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
                    detail=str(e),
                    url=file_url,
                )
            downloaded_bytes = _local_file_size(local_path) if local_path else 0
            if downloaded_bytes > retry_start_size:
                # 本轮有新字节落盘：断点续传继续，不消耗重试预算，
                # 慢但有进展的下载由下载阶段总预算兜底。
                retry_count = 0
                logger.warning(
                    "Remote material download interrupted after progress, resuming: "
                    "%s, downloaded=%s bytes, error=%s",
                    file_url,
                    downloaded_bytes,
                    e,
                )
            else:
                retry_count += 1
                if retry_count > _MAX_RETRIES:
                    logger.error(
                        f"Remote material download failed after {_MAX_RETRIES} retries: "
                        f"{file_url}, error: {e}"
                    )
                    _abort(
                        DraftDownloadFailureKind.NETWORK_RETRY_EXHAUSTED,
                        detail=str(e),
                        url=file_url,
                    )
                logger.warning(
                    "Remote material download network error, retry (%s/%s): "
                    "%s, downloaded=%s bytes, error=%s",
                    retry_count,
                    _MAX_RETRIES,
                    file_url,
                    downloaded_bytes,
                    e,
                )
            _sleep_network_retry_backoff()
        except OSError as e:
            logger.error(f"Failed to write remote material to disk: {file_url}, {e}")
            _abort(
                DraftDownloadFailureKind.LOCAL_IO,
                detail=str(e),
                url=file_url,
            )
        finally:
            if response is not None:
                response.close()
    _abort(
        DraftDownloadFailureKind.NETWORK_RETRY_EXHAUSTED,
        detail="Remote material download exhausted retries",
        url=file_url,
    )
    return ""  # pragma: no cover


def _download_remote_file(file_url: str, local_path: str) -> bool:
    """下载单个 URL 素材；网络异常或非 200 时最多重试 _MAX_RETRIES 次。"""
    try:
        _download_remote_file_raising(file_url, local_path)
        return True
    except DraftDownloadAbort:
        return False


def _download_remote_file_raising(
    file_url: str,
    local_path: str,
    *,
    abort_event: Optional[threading.Event] = None,
) -> None:
    """下载单个 URL 素材；失败抛出 DraftDownloadAbort。"""
    enable_resume = _is_media_resource(file_url) or _is_media_resource(local_path)
    bypass_cache = False
    dns_retry_count = 0
    for attempt in range(_MAX_RETRIES + 1):
        response = None
        _raise_if_cancelled(abort_event)
        try:
            extra_headers = None
            resume_from = 0
            if enable_resume:
                extra_headers, resume_from = _resume_request_headers(local_path)
                if resume_from > 0:
                    logger.info(
                        "Resume remote file from byte %s: %s",
                        resume_from,
                        file_url,
                    )
            if bypass_cache:
                extra_headers = _with_no_cache_headers(extra_headers)

            get_kwargs = {
                "timeout": (_REQUEST_CONNECT_TIMEOUT, _REQUEST_READ_TIMEOUT),
                "stream": True,
            }
            if extra_headers:
                get_kwargs["headers"] = extra_headers

            response = _get_remote_url(file_url, **get_kwargs)
            if not _is_download_success_status(response.status_code, resume_from):
                if response.status_code == 416:
                    bypass_cache = True
                range_action = _recover_from_unsatisfiable_range(
                    response.status_code,
                    response.headers,
                    resume_from,
                    local_path,
                    file_url,
                )
                if range_action == "complete":
                    response.close()
                    return
                if range_action == "restart":
                    response.close()
                    if attempt >= _MAX_RETRIES:
                        status = response.status_code
                        logger.error(
                            "HTTP 416 resume recovery failed after %s retries: %s",
                            _MAX_RETRIES,
                            file_url,
                        )
                        _abort(
                            DraftDownloadFailureKind.NETWORK_RETRY_EXHAUSTED,
                            detail=f"HTTP {status} after {_MAX_RETRIES} retries",
                            url=file_url,
                            http_status=status,
                        )
                    continue
                if not _is_retryable_http_status(response.status_code):
                    status = response.status_code
                    logger.error(
                        f"Remote material download failed (HTTP {status}), "
                        f"not retryable: {file_url}"
                    )
                    _abort(
                        DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
                        detail=f"HTTP {status}, not retryable",
                        url=file_url,
                        http_status=status,
                    )
                if attempt >= _MAX_RETRIES:
                    status = response.status_code
                    logger.error(
                        f"Remote material download failed (HTTP {status}) "
                        f"after {_MAX_RETRIES} retries: {file_url}"
                    )
                    _abort(
                        DraftDownloadFailureKind.NETWORK_RETRY_EXHAUSTED,
                        detail=f"HTTP {status} after {_MAX_RETRIES} retries",
                        url=file_url,
                        http_status=status,
                    )
                retry_no = attempt + 1
                logger.warning(
                    f"Remote material download transient HTTP {response.status_code}, "
                    f"retry ({retry_no}/{_MAX_RETRIES}): {file_url}"
                )
                _sleep_transient_http_backoff(retry_no, response)
                response.close()
                continue

            append = response.status_code == 206 and resume_from > 0
            if resume_from > 0 and response.status_code == 200:
                logger.info(
                    "Server ignored Range, re-downloading from start: %s",
                    file_url,
                )
            expected_total_size = _expected_total_size(response, resume_from)
            _write_http_body_to_file(
                response,
                local_path,
                append=append,
                abort_event=abort_event,
                expected_total_size=expected_total_size,
                url=file_url,
            )
            _validate_downloaded_size(local_path, expected_total_size, file_url)
            return
        except DraftDownloadAbort:
            raise
        except requests.exceptions.RequestException as e:
            if _is_dns_resolution_failure(e):
                dns_retry_count += 1
                _handle_dns_retry(dns_retry_count, e, file_url)
                _sleep_dns_retry_backoff()
                continue
            if not _is_retryable_request_exception(e):
                logger.error(
                    f"Remote material download failed, not retryable: {file_url}, error: {e}"
                )
                _abort(
                    DraftDownloadFailureKind.RESOURCE_UNAVAILABLE,
                    detail=str(e),
                    url=file_url,
                )
            if attempt >= _MAX_RETRIES:
                logger.error(
                    f"Remote material download failed after {_MAX_RETRIES} retries: {file_url}, error: {e}"
                )
                _abort(
                    DraftDownloadFailureKind.NETWORK_RETRY_EXHAUSTED,
                    detail=str(e),
                    url=file_url,
                )
            retry_no = attempt + 1
            downloaded_bytes = _local_file_size(local_path) if local_path else 0
            logger.warning(
                "Remote material download network error, retry (%s/%s): "
                "%s, downloaded=%s bytes, error=%s",
                retry_no,
                _MAX_RETRIES,
                file_url,
                downloaded_bytes,
                e,
            )
            _sleep_network_retry_backoff()
        except OSError as e:
            logger.error(f"Failed to write remote material to disk: {local_path}, {e}")
            _abort(
                DraftDownloadFailureKind.LOCAL_IO,
                detail=str(e),
                url=file_url,
            )
        finally:
            # stream=True 下不关闭就不会归还连接池；成功与各失败分支都要关。
            if response is not None:
                response.close()
    _abort(
        DraftDownloadFailureKind.NETWORK_RETRY_EXHAUSTED,
        detail="Remote file download exhausted retries",
        url=file_url,
    )


def localize_remote_material_paths(data: Dict[str, Any], target_dir: str) -> bool:
    """
    将 materials 里仍为 URL 的 path 下载到本地并回写。
    同一 URL 只拉取一次；任一 URL 重试仍失败则立即返回 False（快速失败），
    且不写 JSON（由上层中止下载与导出）。
    """
    try:
        _localize_remote_material_paths(data, target_dir)
        return True
    except DraftDownloadAbort:
        return False


def _localize_remote_material_paths(
    data: Dict[str, Any], target_dir: str, *, deadline: Optional[float] = None
) -> None:
    """本地化远程素材路径；同一 URL 只下一次，不同 URL 最多 6 路并发（快速失败）。"""
    materials = data.get("materials", {}) if isinstance(data, dict) else {}
    if not isinstance(materials, dict):
        return

    target_lists: Dict[str, List[Dict[str, Any]]] = {
        "audios": materials.get("audios", []),
        "videos": materials.get("videos", []),
    }

    # url -> 引用该 URL 的所有 item；url -> (sub_dir, base_name, fallback_ext)
    url_items: Dict[str, List[Dict[str, Any]]] = {}
    url_meta: Dict[str, Tuple[str, str, str]] = {}
    # (sub_dir, base_name) -> 首个占用它的 URL。不同 URL 撞名时给后来者加 URL 哈希后缀，
    # 否则并发写同一个本地路径会互相覆盖/交错。
    used_base_names: Dict[Tuple[str, str], str] = {}

    for material_type, items in target_lists.items():
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_path = item.get("path")
            remote_path = _normalize_http_url(raw_path)
            if remote_path != raw_path:
                logger.warning(
                    "Normalized remote material URL (removed outer/invisible whitespace): "
                    "%r -> %r",
                    raw_path,
                    remote_path,
                )
            if not _is_http_url(remote_path):
                continue

            if remote_path in url_items:
                url_items[remote_path].append(item)
                continue

            sub_dir = _infer_local_subdir(material_type, item)
            fallback_ext = ".mp3" if material_type == "audios" else ".mp4"
            base_name = _safe_name(
                str(item.get("material_name") or item.get("name") or item.get("id") or "material")
            )
            name_key = (sub_dir, base_name)
            if name_key in used_base_names and used_base_names[name_key] != remote_path:
                digest = hashlib.sha1(remote_path.encode("utf-8")).hexdigest()[:8]
                base_name = f"{base_name}_{digest}"
                name_key = (sub_dir, base_name)
            used_base_names[name_key] = remote_path

            url_items[remote_path] = [item]
            url_meta[remote_path] = (sub_dir, base_name, fallback_ext)

    if not url_items:
        return

    abort_event = threading.Event()
    tasks: List[Tuple[str, Callable[[], Any]]] = []
    for remote_path in url_items:
        _check_download_deadline(deadline, url=remote_path)
        sub_dir, base_name, fallback_ext = url_meta[remote_path]
        tasks.append(
            (
                remote_path,
                lambda url=remote_path, sd=sub_dir, bn=base_name, fe=fallback_ext: (
                    _download_remote_material_raising(
                        url,
                        target_dir,
                        sd,
                        bn,
                        fe,
                        deadline=deadline,
                        abort_event=abort_event,
                    )
                ),
            )
        )

    logger.info(
        "Localizing %s remote material URL(s) with up to %s concurrent workers",
        len(tasks),
        DRAFT_FILE_DOWNLOAD_MAX_CONCURRENT,
    )
    local_paths = _run_parallel_downloads(
        tasks,
        max_workers=DRAFT_FILE_DOWNLOAD_MAX_CONCURRENT,
        abort_event=abort_event,
        thread_name_prefix="draft_material",
    )

    for remote_path, items in url_items.items():
        local_path = local_paths[remote_path]
        logger.info(
            f"Remote material saved and path updated: {remote_path} -> {local_path}"
        )
        for item in items:
            item["path"] = local_path

def trigger_directory_scan_with_robocopy(target_dir: str):
    """
    使用robocopy触发目录扫描，专门用于激活剪映的目录发现机制
    
    Args:
        target_dir: 目录路径
    """
    if target_dir and os.path.exists(target_dir):
        # 使用robocopy复制目录以触发剪映的目录扫描机制
        copy_with_robocopy(target_dir, target_dir + ".tmp")
        # 清理临时目录
        tmp_dir = target_dir + ".tmp"
        if os.path.exists(tmp_dir):
            try:
                import shutil
                shutil.rmtree(tmp_dir)
            except Exception as e:
                logger.warning(f"Failed to remove temp directory {tmp_dir}: {e}")

def copy_with_robocopy(src: str, dst: str, verbose: bool = False) -> bool:
    """
    使用robocopy复制目录，参数已验证可用
    
    参数:
        src: 源目录路径
        dst: 目标目录路径
        verbose: 是否显示详细输出，默认为False
    
    返回:
        成功返回True，失败返回False
    
    robocopy参数说明:
        /E: 复制所有子目录，包括空目录（递归复制）
        /COPY:DAT: 复制数据、属性和时间戳（无需管理员权限）
        /R:1: 失败重试1次
        /W:1: 重试等待1秒
        /NP: 不显示进度百分比（静默模式）
        /NJH: 不显示作业头（静默模式）
        /NJS: 不显示作业摘要（静默模式）
    """
    
    # 确保路径是字符串类型
    src = str(src)
    dst = str(dst)
    
    # 检查源目录是否存在
    if not os.path.exists(src):
        logger.error(f"Source directory does not exist - {src}")
        return False
    
    # 构建robocopy命令 - 使用已验证的参数组合
    cmd = [
        "robocopy",
        src,
        dst,
        "/E",          # 递归复制所有子目录
        "/COPY:DAT",   # 复制数据、属性和时间戳（无需管理员权限）
        "/R:1",        # 失败重试1次
        "/W:1",        # 重试等待1秒
        "/NP",         # 不显示进度百分比
        "/NJH",        # 不显示作业头
        "/NJS",        # 不显示作业摘要
    ]
    
    if verbose:
        logger.info(f"Executing command: {' '.join(cmd)}")
        # 在verbose模式下，不添加静默参数，以便看到输出
        cmd = cmd[:-3]  # 移除/NP, /NJH, /NJS参数
    
    try:
        if verbose:
            # 详细模式下，实时输出结果
            logger.info(f"Starting copy: {src} → {dst}")
            logger.info("-" * 50)
            
            result = subprocess.run(
                cmd,
                capture_output=False,  # 实时显示输出
                text=True,
                check=False,
                encoding='gbk',  # Windows命令行通常使用GBK编码
                timeout=_ROBOCOPY_TIMEOUT_SECONDS
            )
            
            # 获取返回码
            return_code = result.returncode
            
            logger.info("-" * 50)
        else:
            # 静默模式下，捕获输出但不显示
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                encoding='gbk',
                timeout=_ROBOCOPY_TIMEOUT_SECONDS
            )
            return_code = result.returncode
            
            # 即使静默模式，如果出错也要显示错误
            if return_code >= 8:
                logger.error(f"Copy failed! Return code: {return_code}")
                if result.stderr:
                    logger.error(f"Error message: {result.stderr}")
                elif result.stdout:
                    logger.error(f"Output message: {result.stdout}")
        
        # robocopy返回码处理:
        # 0-7: 成功或部分成功（0=无变化，1-7=有文件操作）
        # 8+: 严重错误
        if return_code <= 7:
            if verbose:
                logger.info(f"Copy completed! Return code: {return_code}")
                if return_code == 0:
                    logger.info("Return code 0 means no files need to be copied (source and target are the same)")
                elif return_code == 1:
                    logger.info("Return code 1 means some files were successfully copied")
                elif return_code == 2:
                    logger.info("Return code 2 means some files were skipped (may be temporary files or inaccessible)")
                elif return_code == 3:
                    logger.info("Return code 3 means some files were copied and some were skipped")
            return True
        else:
            # 返回码8+表示有严重错误
            error_messages = {
                8: "Files/directories copy failed",
                9: "Parameter error",
                10: "Source directory does not exist or no access permission",
                11: "Target directory creation failed",
                12: "File is in use and cannot be copied",
                13: "Insufficient disk space",
                14: "Source is a file instead of a directory",
                15: "Target is a file instead of a directory",
                16: "General error"
            }
            
            error_msg = error_messages.get(return_code, f"Unknown error (return code: {return_code})")
            logger.error(f"Copy failed! {error_msg}")
            
            # 显示更多信息（如果有）
            if not verbose and result.stderr:
                logger.error(f"Detailed error: {result.stderr}")
                
            return False
            
    except FileNotFoundError:
        logger.error("Error: robocopy command not found. Please ensure running on Windows system.")
        logger.info("Hint: robocopy is a built-in tool for Windows Vista and later versions.")
        return False
    except Exception as e:
        logger.error(f"An unknown error occurred during execution: {e}")
        return False



def prepare_target_directory(save_path: str, draft_id: str) -> str:
    """
    准备目标下载目录
    
    Args:
        save_path: 基础保存路径
        draft_id: 草稿ID
        
    Returns:
        str: 目标目录路径
    """
    target_dir = os.path.join(save_path, draft_id)
    if not is_within_directory(save_path, target_dir):
        raise ValueError(f"draft_id escapes save path: {draft_id!r}")
    os.makedirs(target_dir, exist_ok=True)
    return target_dir


def execute_download(draft_url: str, target_dir: str, draft_id: str) -> bool:
    """
    执行下载操作
    
    Args:
        draft_url: 草稿URL
        target_dir: 目标目录
        draft_id: 草稿ID
        
    Returns:
        bool: 下载是否成功
    """
    try:
        response = _http_get(
            draft_url,
            timeout=(_REQUEST_CONNECT_TIMEOUT, _REQUEST_READ_TIMEOUT),
            stream=True,
        )
        try:
            if response.status_code != 200:
                logger.error(f"Draft download failed: {draft_id}, HTTP status: {response.status_code}")
                return False

            file_path = get_file_path(response, target_dir, draft_id)

            parent_dir = os.path.dirname(file_path)
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)
            with open(file_path, "wb") as out:
                for chunk in response.iter_content(chunk_size=_READ_CHUNK_SIZE):
                    if chunk:
                        out.write(chunk)

            logger.info(f"Draft downloaded: {file_path}")
            return True
        finally:
            response.close()

    except requests.exceptions.RequestException as e:
        logger.error(f"Network error, draft download failed: {draft_id}, error: {e}")
        return False
    except IOError as e:
        logger.error(f"File write error, draft download failed: {draft_id}, error: {e}")
        return False
    except Exception as e:
        logger.error(f"Unexpected error, draft download failed: {draft_id}, error: {e}")
        return False


def get_file_path(response: requests.Response, target_dir: str, draft_id: str) -> str:
    """
    根据响应头或默认规则确定文件路径
    
    Args:
        response: HTTP响应对象
        target_dir: 目标目录
        draft_id: 草稿ID
        
    Returns:
        str: 完整的文件路径
    """
    filename = extract_filename_from_response(response, draft_id)
    filename = sanitize_filename(filename) or f"{sanitize_filename(str(draft_id)) or 'draft'}.draft"
    file_path = os.path.join(target_dir, filename)
    if not is_within_directory(target_dir, file_path):
        raise ValueError(f"unsafe draft file name: {filename!r}")
    return file_path


def extract_filename_from_response(response: requests.Response, draft_id: str) -> str:
    """
    从HTTP响应头中提取文件名
    
    Args:
        response: HTTP响应对象
        draft_id: 草稿ID
        
    Returns:
        str: 文件名
    """
    content_disposition = response.headers.get('content-disposition', '')
    
    if content_disposition:
        import re
        fname_match = re.search(r'filename[^;=\n]*=(([\'\"]).*?\2|[^;\n]*)', content_disposition)
        if fname_match:
            return fname_match.group(1).strip('\'"')
    
    # 如果没有从响应头获取到文件名，使用默认名称
    return f"{draft_id}.draft"


def sanitize_filename(filename: str) -> str:
    """
    清理文件名，移除不安全的字符
    
    Args:
        filename: 原始文件名
        
    Returns:
        str: 清理后的文件名
    """
    # 替换不安全的字符；路径分隔符也必须替换，避免 Content-Disposition 注入 ../ 穿越
    unsafe_chars = ['<', '>', ':', '"', '|', '?', '*', '/', '\\']
    safe_filename = filename
    for char in unsafe_chars:
        safe_filename = safe_filename.replace(char, '_')

    # 移除开头和结尾的空格和点号（同时消解 ".."）
    safe_filename = safe_filename.strip(' .')

    return safe_filename


def batch_download_drafts(draft_urls: list, save_path: Optional[str] = None) -> dict:
    """
    批量下载草稿
    
    Args:
        draft_urls: 草稿URL列表
        save_path: 保存路径
        
    Returns:
        dict: 包含成功和失败统计的字典
    """
    results = initialize_batch_results()
    
    for url in draft_urls:
        process_single_draft(url, save_path, results)
    
    finalize_batch_results(results, draft_urls)
    return results


def initialize_batch_results() -> dict:
    """
    初始化批量下载结果字典
    
    Returns:
        dict: 初始化的结果字典
    """
    return {
        'success': [],
        'failure': [],
        'summary': {}
    }


def process_single_draft(url: str, save_path: Optional[str], results: dict) -> None:
    """
    处理单个草稿下载
    
    Args:
        url: 草稿URL
        save_path: 保存路径
        results: 结果统计字典
    """
    draft_id = extract_draft_id_from_url(url)
    if draft_id and download_draft(url, save_path):
        results['success'].append(draft_id)
        logger.info(f"Batch download succeeded: {draft_id}")
    else:
        results['failure'].append({'url': url, 'draft_id': draft_id})
        logger.error(f"Batch download failed: {draft_id or url}")


def finalize_batch_results(results: dict, draft_urls: list) -> None:
    """
    完成批量下载结果统计
    
    Args:
        results: 结果统计字典
        draft_urls: 草稿URL列表
    """
    total = len(draft_urls)
    success_count = len(results['success'])
    failure_count = len(results['failure'])
    
    results['summary'] = {
        'total': total,
        'success': success_count,
        'failure': failure_count
    }
    
    logger.info(
        f"Batch download finished: total={total}, ok={success_count}, failed={failure_count}"
    )


