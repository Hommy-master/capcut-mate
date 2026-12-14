from src.utils.logger import logger
from src.utils.video_task_manager import task_manager
from src.utils.points import get_user_points
from src.utils.draft_id import is_valid_draft_id
from exceptions import CustomException, CustomError
from urllib.parse import urlparse
import config


def gen_video(draft_url: str, apiKey: str = None) -> str:
    """
    提交视频生成任务（异步处理）。

    多任务可并行下载；剪映导出全局串行；上传在后台进行且不阻塞其它任务的下载与导出；
    每个 draft_url 对应独立的 VideoGenTask，保证草稿地址与成片一一对应。

    Args:
        draft_url: 草稿URL
        apiKey: 可选的API密钥，必须是合法的UUID格式，可以为空

    Returns:
        message: 响应消息
    """
    logger.info(f"gen_video called with draft_url: {draft_url}, apiKey provided: {apiKey is not None}")

    # 容忍复制粘贴带上的首尾空白，避免后续下载使用畸形 URL
    if isinstance(draft_url, str):
        draft_url = draft_url.strip()

    try:
        if config.ENABLE_APIKEY:
            if not apiKey:  # 未传或空字符串
                raise CustomException(CustomError.INVALID_APIKEY)

            # 查询用户余额（单位：元）
            user_points = get_user_points(apiKey)
        
            # 检查余额是否足够（需要大于 0）
            if user_points <= 0:
                logger.error(f"Insufficient account balance: {user_points} for API key: {apiKey[:8]}***")
                raise CustomException(CustomError.INSUFFICIENT_ACCOUNT_BALANCE)
        
        # 验证草稿URL格式
        validate_draft_url(draft_url)
        
        # 提交任务到队列，传递API密钥用于计费
        task_manager.submit_task(draft_url, apiKey)
        
        logger.info(f"Video generation task submitted for draft_url: {draft_url}")
        return "视频生成任务已提交，请使用draft_url查询进度"
        
    except CustomException as e:
        # 如果是自定义异常，直接抛出
        raise e
    except ValueError as e:
        logger.error(f"Invalid draft_url: {draft_url}, error: {e}")
        raise CustomException(CustomError.INVALID_DRAFT_URL)
    except Exception as e:
        logger.error(f"Submit video generation task failed: {e}")
        # 如果get_user_points失败，也抛出系统内部错误
        raise CustomException(CustomError.INTERNAL_SERVER_ERROR)


def validate_draft_url(draft_url: str) -> None:
    """
    验证草稿URL格式是否有效。

    除草稿 ID 格式外，还要求 URL 指向当前服务自身（与 config.DRAFT_URL 同源），
    防止把任意地址传给服务端去下载（SSRF）。

    Args:
        draft_url: 草稿URL

    Raises:
        ValueError: 当URL格式无效、draft_id 非法或域名不属于当前服务时
    """
    if not draft_url or not isinstance(draft_url, str):
        raise ValueError("草稿URL不能为空")

    parsed = urlparse(draft_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("草稿URL必须是 http(s) 地址")

    draft_id = extract_draft_id_from_url(draft_url)
    if not is_valid_draft_id(draft_id):
        raise ValueError("无法从URL中提取合法的draft_id")

    expected_origin = _url_origin(urlparse(config.DRAFT_URL))
    if expected_origin is None or _url_origin(parsed) != expected_origin:
        raise ValueError("草稿URL与当前服务的DRAFT_URL不一致")


def _url_origin(parsed) -> tuple | None:
    """返回 (scheme, host, port)，用于比较 URL 是否同源。"""
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, host, port


def extract_draft_id_from_url(draft_url: str) -> str:
    """
    从草稿URL中提取draft_id
    
    Args:
        draft_url: 草稿URL
        
    Returns:
        draft_id: 草稿ID
    """
    from src.utils import helper
    return helper.get_url_param(draft_url, "draft_id")


def gen_video_status(draft_url: str) -> dict:
    """
    查询视频生成任务状态
    
    Args:
        draft_url: 草稿URL
    
    Returns:
        任务状态信息
    """
    logger.debug(f"gen_video_status called with draft_url: {draft_url}")
    
    try:
        # 查询任务状态
        status_info = get_task_status_info(draft_url)
        
        logger.debug(f"Task status retrieved for draft_url: {draft_url}, status={status_info['status']}")
        return status_info
        
    except CustomException:
        raise
    except Exception as e:
        logger.error(f"Get video generation status failed: {e}")
        raise CustomException(CustomError.VIDEO_STATUS_QUERY_FAILED)


def get_task_status_info(draft_url: str) -> dict:
    """
    获取任务状态信息
    
    Args:
        draft_url: 草稿URL
        
    Returns:
        任务状态信息
        
    Raises:
        CustomException: 当任务不存在时
    """
    status_info = task_manager.get_task_status(draft_url)
    
    if status_info is None:
        logger.warning(f"No task found for draft_url: {draft_url}")
        raise CustomException(CustomError.VIDEO_TASK_NOT_FOUND)
    
    return status_info


def get_gen_video_active_count() -> int:
    """返回当前排队中 + 渲染中的云渲染草稿数量（不含已完成/失败）。"""
    return task_manager.get_active_render_count()
