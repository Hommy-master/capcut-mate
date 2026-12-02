from exceptions import CustomException, CustomError
from src.utils.logger import logger
from src.utils import helper
from src.utils.draft_id import is_valid_draft_id
from src.utils.path_safety import is_within_directory
from typing import List
import config
import os

def gen_download_url(file_path: str) -> str:
    """
    生成下载URL，将文件路径中的/app/替换成DOWNLOAD_URL
    
    Args:
        file_path: 文件路径
    
    Returns:
        download_url: 下载URL
    """
    try:
        relative_path = os.path.relpath(file_path, config.PROJECT_ROOT)
    except ValueError:
        # 如果路径不在同一驱动器等情况
        relative_path = file_path

    # 将系统路径分隔符转换为URL的正斜杠
    relative_path = relative_path.replace(os.sep, "/")
    
    # 拼接URL
    base_url = config.DOWNLOAD_URL.rstrip("/")
    download_url = f"{base_url}/{relative_path}"
    return download_url

def batch_gen_download_url(file_paths: List[str]) -> List[str]:
    """
    批量生成下载URL
    
    Args:
        file_paths: 文件路径列表
    
    Returns:
        download_urls: 下载URL列表
    """
    download_urls = []
    for file_path in file_paths:
        download_url = gen_download_url(file_path)
        download_urls.append(download_url)
    return download_urls

def get_draft(draft_id: str) -> List[str]:
    """
    获取剪映草稿的业务逻辑
    
    Args:
        draft_url: 草稿URL
    
    Returns:
        files: 文件列表

    Raises:
        CustomException: 自定义异常
    """

    # 1. 从URL中提取草稿ID
    if not draft_id:
        logger.info("draft_id is empty")
        raise CustomException(CustomError.INVALID_DRAFT_URL)

    # 只允许服务端生成的草稿 ID 格式，避免 ../、绝对路径等穿越到其它目录
    if not is_valid_draft_id(draft_id):
        logger.warning(f"invalid draft_id format: {draft_id!r}")
        raise CustomException(CustomError.INVALID_DRAFT_URL)

    draft_dir = os.path.join(config.DRAFT_DIR, draft_id)
    if not is_within_directory(config.DRAFT_DIR, draft_dir):
        logger.warning(f"draft_dir escapes DRAFT_DIR: {draft_dir!r}")
        raise CustomException(CustomError.INVALID_DRAFT_URL)

    if not os.path.exists(draft_dir):
        logger.info(f"draft_dir not exists: {draft_dir}")
        raise CustomException(CustomError.INVALID_DRAFT_URL)
    
    # 2. 从草稿目录中获取文件列表
    files = helper.get_all_files(draft_dir)

    # 3. 批量生成下载URL
    download_urls = batch_gen_download_url(files)

    logger.info(f"get draft success: {draft_id}, download urls: {download_urls}")
    return download_urls

