# Copyright 2026 Hommy <taohongmin@sina.cn>.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
import json
from typing import List, Dict, Any, Tuple, Optional, Literal
import asyncio

from src.utils.logger import logger
from src.pyJianYingDraft import ScriptFile, TrackType, TextSegment, TextStyle, ClipSettings, Timerange, FontType, TextBorder, TextBackground, TextShadow
from src.pyJianYingDraft.metadata import TextIntro, TextOutro, TextLoopAnim
from src.utils.draft_cache import DRAFT_CACHE
from exceptions import CustomException, CustomError
from src.utils import helper
from src.schemas.add_captions import ShadowInfo, TextBackgroundInfo
from src.service.get_text_effects import resolve_text_effect
from src.service.get_text_templates import resolve_text_template
from src.service.get_text_bubbles import resolve_text_bubble
from src.service.get_text_glows import resolve_text_glow
from src.utils.draft_lock_manager import DraftLockManager


FONT_ALIAS_MAP = {
    "志向黑": "励字志向黑简_特粗",
    "励字志向黑": "励字志向黑简_特粗",
    "励字志向黑简": "励字志向黑简_特粗",
}


def resolve_font_type(font_name: str) -> Optional[FontType]:
    """
    解析用户传入的字体名称，支持：
    1. FontType 枚举字段名
    2. 预定义别名（例如“志向黑”）
    3. 字体展示名（EffectMeta.name）
    4. 唯一的模糊包含匹配
    """
    if not font_name:
        return None

    raw_name = font_name.strip()
    if not raw_name:
        return None

    # 1) 直接按枚举字段名匹配
    direct_match = getattr(FontType, raw_name, None)
    if isinstance(direct_match, FontType):
        return direct_match

    # 2) 优先走别名映射
    normalized_name = raw_name.strip()
    alias_key = FONT_ALIAS_MAP.get(raw_name)
    if alias_key is None:
        for key, value in FONT_ALIAS_MAP.items():
            if key.strip() == normalized_name:
                alias_key = value
                break
    if alias_key:
        alias_match = getattr(FontType, alias_key, None)
        if isinstance(alias_match, FontType):
            return alias_match

    # 3) 枚举自带名称匹配（忽略空格/下划线）
    try:
        return FontType.from_name(raw_name)
    except ValueError:
        pass

    # 4) 按展示名/枚举名做容错匹配
    exact_candidates: List[FontType] = []
    fuzzy_candidates: List[FontType] = []
    for font_type in FontType:
        normalized_enum_name = font_type.name.strip()
        normalized_display_name = font_type.value.name.strip()

        if normalized_name in (normalized_enum_name, normalized_display_name):
            exact_candidates.append(font_type)
            continue

        if normalized_name and (
            normalized_name in normalized_enum_name or normalized_name in normalized_display_name
        ):
            fuzzy_candidates.append(font_type)

    if len(exact_candidates) == 1:
        return exact_candidates[0]
    if len(exact_candidates) > 1:
        logger.warning(f"Font '{font_name}' matched multiple exact candidates, using default font")
        return None

    if len(fuzzy_candidates) == 1:
        logger.info(f"Font '{font_name}' resolved to '{fuzzy_candidates[0].name}' via fuzzy match")
        return fuzzy_candidates[0]
    if len(fuzzy_candidates) > 1:
        logger.warning(f"Font '{font_name}' matched multiple fuzzy candidates, using default font")
        return None

    return None


# alignment → (草稿 alignment 0/1/2, 是否竖排)
# 0/1/2 为横排左/中/右；3/4/5 为竖排居中/左/右（对齐值分别对应 1/0/2）
CAPTION_ALIGNMENT_MAP: Dict[int, Tuple[Literal[0, 1, 2], bool]] = {
    0: (0, False),
    1: (1, False),
    2: (2, False),
    3: (1, True),
    4: (0, True),
    5: (2, True),
}


def resolve_caption_alignment(alignment: int) -> Tuple[Literal[0, 1, 2], bool]:
    """将接口 alignment 映射为草稿字段 (align, vertical)。

    0 左对齐、1 居中、2 右对齐（横排）；
    3 垂直居中、4 垂直左对齐、5 垂直右对齐（竖排）。
    未识别的值回退为横排左对齐，与历史实现一致。
    """
    return CAPTION_ALIGNMENT_MAP.get(alignment, (0, False))


def add_captions(
    draft_url: str,
    captions: str,
    text_color: str = "#ffffff",
    border_color: Optional[str] = None,
    border_alpha: float = 1.0,
    border_width: float = 40.0,
    alignment: int = 1,
    alpha: float = 1.0,
    font: Optional[str] = None,
    font_size: int = 15,
    letter_spacing: Optional[float] = None,
    line_spacing: Optional[float] = None,
    line_max_width: float = 0.82,
    fixed_width: Optional[float] = None,
    auto_wrapping: Optional[bool] = None,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    transform_x: float = 0.0,
    transform_y: float = 0.0,
    style_text: bool = False,
    underline: bool = False,
    italic: bool = False,
    bold: bool = False,
    has_shadow: bool = False,
    shadow_info: Optional[ShadowInfo] = None,
    has_background: bool = False,
    background_info: Optional[TextBackgroundInfo] = None,
    text_effect: Optional[str] = None,
    text_template: Optional[str] = None,
    text_bubble: Optional[str] = None,
    text_glow: Optional[str] = None,
) -> Tuple[str, str, List[str], List[str], List[dict]]:
    """
    批量添加字幕到剪映草稿的业务逻辑
    
    Args:
        draft_url: 草稿 URL
        captions: 字幕信息列表的 JSON 字符串，格式如下：
            [
                {
                    "start": 0,  # 字幕开始时间（微秒）
                    "end": 10000000,  # 字幕结束时间（微秒）
                    "text": "你好，剪映",  # 字幕文本内容
                    "keyword": "好",  # 关键词（用 | 分隔多个关键词），可选参数
                    "keyword_color": "#457616",  # 关键词颜色，可选参数
                    "keyword_border_color": "#000000",  # 关键词边框颜色，可选参数
                    "keyword_font": None,  # 关键词字体，可选参数；未指定则与整段 font 一致
                    "keyword_font_size": None,  # 关键词字体大小，可选参数；未指定则与正文 size 一致
                    "keyword_has_shadow": False,  # 是否启用关键词阴影，可选参数
                    "keyword_shadow_info": None,  # 关键词阴影参数，可选参数
                    "font_size": 15,  # 文本字体大小，可选参数
                    "in_animation": None,  # 入场动画，可选参数
                    "out_animation": None,  # 出场动画，可选参数
                    "loop_animation": None,  # 循环动画，可选参数
                    "in_animation_duration": None,  # 入场动画时长，可选参数
                    "out_animation_duration": None,  # 出场动画时长，可选参数
                    "loop_animation_duration": None,  # 循环动画时长，可选参数
                }
            ]
        text_color: 文本颜色（十六进制），默认"#ffffff"
        border_color: 边框颜色（十六进制），默认 None
        border_alpha: 描边不透明度（0.0-1.0），默认 1.0
        border_width: 描边宽度，与剪映中一致，取值范围[0, 100]，默认 40.0
        alignment: 文本对齐方式，0左/1中/2右（横排），3垂直居中/4垂直左/5垂直右（竖排），默认 1
        alpha: 文本透明度（0.0-1.0），默认 1.0
        font: 字体名称，默认 None
        font_size: 字体大小，默认 15
        letter_spacing: 字间距，默认 None
        line_spacing: 行间距，默认 None
        line_max_width: 每行最大行宽占屏幕宽度比例，取值范围为[0, 1]，默认 0.82
        scale_x: 水平缩放，默认 1.0
        scale_y: 垂直缩放，默认 1.0
        transform_x: 水平位移，默认 0.0
        transform_y: 垂直位移，默认 0.0
        style_text: 是否使用样式文本，默认 False
        underline: 文字下划线开关，默认 False
        italic: 文本斜体开关，默认 False
        bold: 文本加粗开关，默认 False
        has_shadow: 是否启用文本阴影，默认 False
        shadow_info: 文本阴影参数，默认 None
        has_background: 是否启用字幕背景（文字底下的一层纯色底板），默认 False。
            为 False 时 background_info 被忽略
        background_info: 字幕背景参数，默认 None。has_background 为 True 且本参数为 None
            时使用剪映默认背景（黑色 #000000，不透明度 1.0）
        text_effect: 花字效果名称或 effect_id，默认 None
        text_template: 文字模板名称或 effect_id，默认 None。逐条 caption 中的
            text_template 优先于本参数；与 text_effect 互斥，同时传入时文字模板优先
        text_bubble: 气泡名称、resource_id/effect_id，或 "effect_id:resource_id"
            显式 ID 对，默认 None。逐条 caption 中的 text_bubble 优先于本参数；
            优先级为 文字模板 > 气泡 > 花字，同时传入时低优先级者被忽略并告警
        text_glow: 发光预设名称（如 "外发光"）、resource_id/effect_id，或
            "effect_id:resource_id" 显式 ID 对，默认 None。发光只叠加一层辉光，
            与花字/文字模板/气泡都不互斥，可同时使用

    Returns:
        draft_url: 草稿 URL
        track_id: 字幕轨道 ID
        text_ids: 字幕 ID 列表
        segment_ids: 字幕片段 ID 列表
        segment_infos: 片段信息列表
    
    Raises:
        CustomException: 字幕添加失败
    """
    # 记录函数入口参数，便于调试
    logger.info(f"add_captions started, draft_url: {draft_url}")
    logger.debug(f"Function parameters - text_color: {text_color}, border_color: {border_color}, "
                 f"border_alpha: {border_alpha}, border_width: {border_width}, "
                 f"alignment: {alignment}, alpha: {alpha}, font: {font}, font_size: {font_size}, "
                 f"line_max_width: {line_max_width}, "
                 f"scale_x: {scale_x}, scale_y: {scale_y}, transform_x: {transform_x}, transform_y: {transform_y}, "
                 f"style_text: {style_text}, underline: {underline}, italic: {italic}, bold: {bold}, has_shadow: {has_shadow}, shadow_info: {shadow_info}, "
                 f"has_background: {has_background}, background_info: {background_info}")
    
    try:
        # 1. 提取草稿ID
        draft_id = helper.get_url_param(draft_url, "draft_id")
        if (not draft_id) or (draft_id not in DRAFT_CACHE):
            logger.error(f"Invalid draft_url or draft not found in cache: {draft_url}")
            raise CustomException(CustomError.INVALID_DRAFT_URL)

        # 2. 解析字幕信息
        caption_items = parse_captions_data(json_str=captions)
        if len(caption_items) == 0:
            logger.info(f"No caption info provided, draft_id: {draft_id}")
            raise CustomException(CustomError.INVALID_CAPTION_INFO)

        logger.info(f"Parsed {len(caption_items)} caption items")

        # 3. 从缓存中获取草稿
        script: ScriptFile = DRAFT_CACHE[draft_id]

        # 4. 添加字幕轨道（与其它素材接口一致：按全局接口调用顺序叠层，后调用者在上）
        track_name = f"caption_track_{helper.gen_unique_id()}"
        script.add_track_ordered(track_type=TrackType.text, track_name=track_name)
        logger.info(f"Added caption track: {track_name}")

        # 5. 遍历字幕信息，添加字幕到草稿中的指定轨道，收集片段ID
        segment_ids = []
        text_ids = []
        segment_infos = []
        for i, caption in enumerate(caption_items):
            try:
                logger.info(f"Processing caption {i+1}/{len(caption_items)}, text: {caption['text'][:20]}...")
                
                segment_id, text_id, segment_info = add_caption_to_draft(
                    script, track_name,
                    caption=caption,
                    text_color=text_color,
                    border_color=border_color,
                    border_alpha=border_alpha,
                    border_width=border_width,
                    alignment=alignment,
                    alpha=alpha,
                    font=font,
                    font_size=font_size,
                    letter_spacing=letter_spacing,
                    line_spacing=line_spacing,
                    line_max_width=line_max_width,
                    fixed_width=fixed_width,
                    auto_wrapping=auto_wrapping,
                    scale_x=scale_x,
                    scale_y=scale_y,
                    transform_x=transform_x,
                    transform_y=transform_y,
                    style_text=style_text,
                    underline=underline,
                    italic=italic,
                    bold=bold,
                    has_shadow=has_shadow,
                    shadow_info=shadow_info,
                    has_background=has_background,
                    background_info=background_info,
                    text_effect=text_effect,
                    text_template=text_template,
                    text_bubble=text_bubble,
                    text_glow=text_glow,
                )
                segment_ids.append(segment_id)
                text_ids.append(text_id)
                segment_infos.append(segment_info)
                logger.info(f"Added caption {i+1}/{len(caption_items)}, segment_id: {segment_id}")
            except Exception as e:
                logger.error(f"Failed to add caption {i+1}/{len(caption_items)}, error: {str(e)}")
                raise

        # 6. 保存草稿
        script.save()
        logger.info(f"Draft saved successfully")

        # 7. 获取当前字幕轨道ID
        track_id = ""
        for key in script.tracks.keys():
            if script.tracks[key].name == track_name:
                track_id = script.tracks[key].track_id
                break
        logger.info(f"Caption track created, draft_id: {draft_id}, track_id: {track_id}")

        logger.info(f"add_captions completed successfully - draft_id: {draft_id}, track_id: {track_id}, captions_added: {len(caption_items)}")
        
        return draft_url, track_id, text_ids, segment_ids, segment_infos
        
    except CustomException:
        # 重新抛出自定义异常
        raise
    except Exception as e:
        # 捕获其他未预期的异常并转换为自定义异常
        logger.error(f"Unexpected error in add_captions: {str(e)}")
        raise CustomException(CustomError.CAPTION_ADD_FAILED, f"Unexpected error: {str(e)}")


async def add_captions_async(
    draft_url: str,
    captions: str,
    text_color: str = "#ffffff",
    border_color: Optional[str] = None,
    border_alpha: float = 1.0,
    border_width: float = 40.0,
    alignment: int = 1,
    alpha: float = 1.0,
    font: Optional[str] = None,
    font_size: int = 15,
    letter_spacing: Optional[float] = None,
    line_spacing: Optional[float] = None,
    line_max_width: float = 0.82,
    fixed_width: Optional[float] = None,
    auto_wrapping: Optional[bool] = None,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    transform_x: float = 0.0,
    transform_y: float = 0.0,
    style_text: bool = False,
    underline: bool = False,
    italic: bool = False,
    bold: bool = False,
    has_shadow: bool = False,
    shadow_info: Optional[ShadowInfo] = None,
    has_background: bool = False,
    background_info: Optional[TextBackgroundInfo] = None,
    text_effect: Optional[str] = None,
    text_template: Optional[str] = None,
    text_bubble: Optional[str] = None,
    text_glow: Optional[str] = None,
    lock_timeout: float = 30.0
) -> Tuple[str, str, List[str], List[str], List[dict]]:
    """
    批量添加字幕到剪映草稿的异步版本（带并发锁保护）
    
    功能：
    1. 使用 DraftLockManager 防止同一草稿的并发写操作
    2. 支持超时控制，避免无限等待
    3. 自动释放锁，即使发生异常
    
    Args:
        draft_url: 草稿 URL，格式：".../get_draft?draft_id=xxx"
        captions: JSON 字符串，包含字幕信息列表，详见 add_captions 函数
        text_color: 文本颜色（十六进制），默认"#ffffff"
        border_color: 边框颜色（十六进制），默认 None
        border_alpha: 描边不透明度（0.0-1.0），默认 1.0
        border_width: 描边宽度，与剪映中一致，取值范围[0, 100]，默认 40.0
        alignment: 文本对齐方式，0左/1中/2右（横排），3垂直居中/4垂直左/5垂直右（竖排），默认 1
        alpha: 文本透明度（0.0-1.0），默认 1.0
        font: 字体名称，默认 None
        font_size: 字体大小，默认 15
        letter_spacing: 字间距，默认 None
        line_spacing: 行间距，默认 None
        line_max_width: 每行最大行宽占屏幕宽度比例，取值范围为[0, 1]，默认 0.82
        scale_x: 水平缩放，默认 1.0
        scale_y: 垂直缩放，默认 1.0
        transform_x: 水平位移，默认 0.0
        transform_y: 垂直位移，默认 0.0
        style_text: 是否使用样式文本，默认 False
        underline: 文字下划线开关，默认 False
        italic: 文本斜体开关，默认 False
        bold: 文本加粗开关，默认 False
        has_shadow: 是否启用文本阴影，默认 False
        shadow_info: 文本阴影参数，默认 None
        has_background: 是否启用字幕背景，默认 False；为 False 时 background_info 被忽略
        background_info: 字幕背景参数，默认 None；为 None 时使用剪映默认黑色背景
        text_effect: 花字效果名称或 effect_id，默认 None
        text_template: 文字模板名称或 effect_id，默认 None；与 text_effect 互斥，文字模板优先
        text_bubble: 气泡名称、resource_id/effect_id，或 "effect_id:resource_id"
            显式 ID 对，默认 None；优先级为 文字模板 > 气泡 > 花字
        text_glow: 发光预设名称、resource_id/effect_id，或 "effect_id:resource_id"
            显式 ID 对，默认 None；与花字/文字模板/气泡都不互斥
        lock_timeout: 获取锁的超时时间（秒），默认 30 秒
    
    Returns:
        tuple: (draft_url, track_id, text_ids, segment_ids, segment_infos)
    
    Raises:
        CustomException: 字幕添加失败或获取锁超时
        asyncio.TimeoutError: 等待锁超时时抛出
    
    Example:
        >>> result = await add_captions_async(
        ...     draft_url="http://.../draft_id=123",
        ...     captions='[{"start":0, "end":5000000, "text":"你好"}]'
        ... )
    """
    # 提取草稿 ID
    draft_id = helper.get_url_param(draft_url, "draft_id")
    if not draft_id:
        raise CustomException(CustomError.INVALID_DRAFT_URL)
    
    # 获取锁管理器
    lock_manager = DraftLockManager()
    
    # 尝试获取锁
    try:
        await lock_manager.acquire_lock(draft_id, timeout=lock_timeout)
        logger.info(f"Lock acquired for draft_id: {draft_id}")
    except asyncio.TimeoutError:
        logger.error(f"Timeout waiting for lock on draft_id: {draft_id}")
        raise CustomException(
            CustomError.DRAFT_LOCK_TIMEOUT,
            f"Failed to acquire lock for draft {draft_id} within {lock_timeout}s"
        )
    
    try:
        # 调用内部处理函数（不获取锁，由外层控制）
        return add_captions(
            draft_url=draft_url,
            captions=captions,
            text_color=text_color,
            border_color=border_color,
            border_alpha=border_alpha,
            border_width=border_width,
            alignment=alignment,
            alpha=alpha,
            font=font,
            font_size=font_size,
            letter_spacing=letter_spacing,
            line_spacing=line_spacing,
            line_max_width=line_max_width,
            fixed_width=fixed_width,
            auto_wrapping=auto_wrapping,
            scale_x=scale_x,
            scale_y=scale_y,
            transform_x=transform_x,
            transform_y=transform_y,
            style_text=style_text,
            underline=underline,
            italic=italic,
            bold=bold,
            has_shadow=has_shadow,
            shadow_info=shadow_info,
            has_background=has_background,
            background_info=background_info,
            text_effect=text_effect,
            text_template=text_template,
            text_bubble=text_bubble,
            text_glow=text_glow,
        )
    finally:
        # 释放锁
        await lock_manager.release_lock(draft_id)
        logger.info(f"Lock released for draft_id: {draft_id}")


def add_caption_to_draft(
    script: ScriptFile,
    track_name: str,
    caption: dict,
    text_color: str = "#ffffff",
    border_color: Optional[str] = None,
    border_alpha: float = 1.0,
    border_width: float = 40.0,
    alignment: int = 1,
    alpha: float = 1.0,
    font: Optional[str] = None,
    font_size: int = 15,
    letter_spacing: Optional[float] = None,
    line_spacing: Optional[float] = None,
    line_max_width: float = 0.82,
    fixed_width: Optional[float] = None,
    auto_wrapping: Optional[bool] = None,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    transform_x: float = 0.0,
    transform_y: float = 0.0,
    style_text: bool = False,
    underline: bool = False,
    italic: bool = False,
    bold: bool = False,
    has_shadow: bool = False,
    shadow_info: Optional[ShadowInfo] = None,
    has_background: bool = False,
    background_info: Optional[TextBackgroundInfo] = None,
    text_effect: Optional[str] = None,
    text_template: Optional[str] = None,
    text_bubble: Optional[str] = None,
    text_glow: Optional[str] = None,
) -> Tuple[str, str, dict]:
    """
    向剪映草稿中添加单个字幕
    
    Args:
        script: 草稿文件对象
        track_name: 字幕轨道名称
        caption: 字幕信息字典，包含以下字段：
            start: 字幕开始时间（微秒）
            end: 字幕结束时间（微秒）
            text: 字幕文本内容
            keyword: 关键词（用 | 分隔多个关键词），可选
            keyword_color: 关键词颜色，可选
            keyword_border_color: 关键词边框颜色，可选
            keyword_font: 关键词字体名称，可选（未指定则与整段 font 一致）
            keyword_font_size: 关键词字体大小，可选（未指定则与本条普通文本字号一致）
            keyword_has_shadow: 是否启用关键词阴影，可选
            keyword_shadow_info: 关键词阴影参数，可选
            font_size: 文本字体大小，可选
            in_animation: 入场动画，可选
            out_animation: 出场动画，可选
            loop_animation: 循环动画，可选
            in_animation_duration: 入场动画时长，可选
            out_animation_duration: 出场动画时长，可选
            loop_animation_duration: 循环动画时长，可选
        text_color: 文本颜色（十六进制），默认"#ffffff"
        border_color: 边框颜色（十六进制），默认 None
        border_alpha: 描边不透明度（0.0-1.0），默认 1.0
        border_width: 描边宽度，与剪映中一致，取值范围[0, 100]，默认 40.0
        alignment: 文本对齐方式，0左/1中/2右（横排），3垂直居中/4垂直左/5垂直右（竖排），默认 1
        alpha: 文本透明度（0.0-1.0），默认 1.0
        font: 字体名称，默认 None
        font_size: 字体大小，默认 15
        letter_spacing: 字间距，默认 None
        line_spacing: 行间距，默认 None
        line_max_width: 每行最大行宽占屏幕宽度比例，取值范围为[0, 1]，默认 0.82
        scale_x: 水平缩放，默认 1.0
        scale_y: 垂直缩放，默认 1.0
        transform_x: 水平位移，默认 0.0
        transform_y: 垂直位移，默认 0.0
        style_text: 是否使用样式文本，默认 False
        underline: 文字下划线开关，默认 False
        italic: 文本斜体开关，默认 False
        bold: 文本加粗开关，默认 False
        has_shadow: 是否启用文本阴影，默认 False
        shadow_info: 文本阴影参数，默认 None
        has_background: 是否启用字幕背景（文字底下的一层纯色底板），默认 False。
            为 False 时 background_info 被忽略
        background_info: 字幕背景参数，默认 None。has_background 为 True 且本参数为 None
            时使用剪映默认背景（黑色 #000000，不透明度 1.0）
        text_effect: 花字效果名称或 effect_id，默认 None
        text_template: 文字模板名称或 effect_id，默认 None。与 text_effect 互斥，同时传入时文字模板优先
        text_bubble: 气泡名称、resource_id/effect_id，或 "effect_id:resource_id"
            显式 ID 对，默认 None。与 text_effect 互斥，同时传入时气泡优先；
            与 text_template 同时传入时文字模板优先
        text_glow: 发光预设名称、resource_id/effect_id，或 "effect_id:resource_id"
            显式 ID 对，默认 None。发光只叠加一层辉光，不重置颜色/描边/阴影，
            与花字/文字模板/气泡都不互斥

    Returns:
        segment_id: 片段 ID
        text_id: 文本 ID（material_id）
        segment_info: 片段信息字典，包含 id、start、end
    
    Raises:
        CustomException: 添加字幕失败
    """
    try:
        # 记录函数入口参数，便于调试
        logger.debug(f"add_caption_to_draft called with caption: {caption}")

        # 0. 解析文字模板（逐条优先，其次接口级默认值）
        # 文字模板与花字互斥：模板掌管片段的素材身份，花字掌管 styles[0].effectStyle，
        # 两者同时生效的渲染结果未定义，故以文字模板为准。
        template_identifier = caption.get('text_template') or text_template
        resolved_template = None
        if template_identifier:
            try:
                resolved_template = resolve_text_template(template_identifier)
            except Exception as e:
                logger.error(f"Failed to resolve text template '{template_identifier}': {str(e)}")

            if resolved_template:
                if text_effect:
                    logger.warning(
                        f"Both text_effect '{text_effect}' and text_template '{template_identifier}' "
                        f"provided, text_template takes precedence"
                    )
                    text_effect = None
            else:
                logger.warning(f"Text template not found: {template_identifier}")

        # 0.1 解析气泡（逐条优先，其次接口级默认值）
        # 气泡与花字同属文字效果（分别对应 text_shape / text_effect 素材）且互斥，
        # 气泡优先；文字模板掌管片段素材身份，优先级更高，模板生效时不处理气泡。
        bubble_identifier = caption.get('text_bubble') or text_bubble
        resolved_bubble = None
        if resolved_template:
            if bubble_identifier:
                logger.warning(
                    f"Both text_template '{template_identifier}' and text_bubble "
                    f"'{bubble_identifier}' provided, text_template takes precedence"
                )
        elif bubble_identifier:
            try:
                resolved_bubble = resolve_text_bubble(bubble_identifier)
            except Exception as e:
                logger.error(f"Failed to resolve text bubble '{bubble_identifier}': {str(e)}")

            if resolved_bubble:
                if text_effect:
                    logger.warning(
                        f"Both text_effect '{text_effect}' and text_bubble '{bubble_identifier}' "
                        f"provided, text_bubble takes precedence"
                    )
                    text_effect = None
            else:
                logger.warning(f"Text bubble not found: {bubble_identifier}")

        # 0.3 解析发光
        # 发光与花字/文字模板/气泡都**不互斥**：它既不掌管片段的素材身份（那是模板的事），
        # 也不改动文字自身的 fill/stroke/shadow（那是花字的事），只是再往
        # extra_material_refs 上挂一条 bloom 素材，故这里没有优先级告警。
        resolved_glow = None
        if text_glow:
            try:
                resolved_glow = resolve_text_glow(text_glow)
            except Exception as e:
                logger.error(f"Failed to resolve text glow '{text_glow}': {str(e)}")

            if not resolved_glow:
                logger.warning(f"Text glow not found: {text_glow}")

        # 0.2 在函数开头统一处理参数约束：
        # 当花字有效时，直接将 text_color / border_color / has_shadow 重置为默认值
        # （须在上一步之后：气泡生效时 text_effect 已被置空，不应再做花字的颜色重置）
        disable_keyword_shadow = False
        if text_effect:
            try:
                if resolve_text_effect(text_effect):
                    logger.info(
                        f"Valid text effect detected: {text_effect}, "
                        f"resetting text_color/border_color/has_shadow to defaults"
                    )
                    text_color = "#ffffff"
                    border_color = None
                    has_shadow = False
                    disable_keyword_shadow = True
                    # 花字不重置背景/发光（与气泡一样，二者都不在 effectStyle 管辖范围内），
                    # 但会视觉叠加，提醒调用方确认效果符合预期
                    if has_background:
                        logger.warning(
                            f"Both text effect '{text_effect}' and background enabled, "
                            f"they will stack visually (background is not reset by text effect)"
                        )
                    if text_glow:
                        logger.warning(
                            f"Both text effect '{text_effect}' and glow '{text_glow}' enabled, "
                            f"they will stack visually (glow is not reset by text effect)"
                        )
                else:
                    logger.warning(f"Text effect not found: {text_effect}")
            except Exception as e:
                logger.error(f"Failed to resolve text effect '{text_effect}': {str(e)}")
        
        # 1. 创建时间范围
        caption_duration = caption['end'] - caption['start']
        timerange = Timerange(start=caption['start'], duration=caption_duration)
        
        # 2. 解析颜色
        rgb_color = hex_to_rgb(text_color)
        
        # 3. 创建文本样式
        align_value, is_vertical = resolve_caption_alignment(alignment)
        
        # 根据需求修改：只有当caption中明确指定了font_size时才使用，否则不设置默认值
        font_size_value = font_size
        if 'font_size' in caption and caption['font_size'] is not None:
            font_size_value = float(caption['font_size'])
        
        # 创建TextStyle对象
        auto_wrapping_value = caption.get("auto_wrapping", auto_wrapping)
        if auto_wrapping_value is None:
            auto_wrapping_value = True  # 字幕默认开启自动换行
        fixed_width_value = caption.get("fixed_width", fixed_width)
        force_apply_value = caption.get("force_apply_line_max_width", None)
        text_style = TextStyle(
            size=font_size_value,
            color=rgb_color,
            alpha=alpha,
            align=align_value,
            vertical=is_vertical,
            letter_spacing=int(letter_spacing) if letter_spacing is not None else 0,
            line_spacing=int(line_spacing) if line_spacing is not None else 0,
            auto_wrapping=bool(auto_wrapping_value),
            max_line_width=line_max_width,
            underline=underline,
            italic=italic,
            bold=bold
        )
        logger.info(
            f"Created text style, text_style.size: {text_style.size}, "
            f"align: {text_style.align}, vertical: {text_style.vertical}, "
            f"max_line_width: {text_style.max_line_width}, "
            f"font_size from caption: {font_size}"
        )
        
        # 4. 创建文本描边（如果提供了border_color）
        text_border = None
        if border_color:
            border_rgb_color = hex_to_rgb(border_color)
            text_border = TextBorder(
                alpha=border_alpha,
                color=border_rgb_color,
                width=border_width,
            )
        
        # 5. 创建字体（如果提供了font）
        font_type = None
        if font:
            font_type = resolve_font_type(font)
            if font_type is None:
                logger.warning(f"Font '{font}' not found, using default font")
        
        # 6. 创建图像调节设置
        clip_settings = ClipSettings(
            scale_x=scale_x,
            scale_y=scale_y,
            transform_x=transform_x / script.width,  # 转换为画布宽度单位
            transform_y=transform_y / script.height  # 转换为画布高度单位
        )
        
        # 7. 创建文本阴影（如果启用了阴影）
        text_shadow = None
        if has_shadow:
            # 如果启用了阴影但没有提供shadow_info，则使用默认值
            if shadow_info is None:
                # 创建默认的阴影配置
                shadow_rgb_color = hex_to_rgb("#000000")
                text_shadow = TextShadow(
                    alpha=0.9,
                    color=shadow_rgb_color,
                    diffuse=15.0,
                    distance=5.0,
                    angle=-45.0
                )
            else:
                # 使用提供的shadow_info配置
                shadow_rgb_color = hex_to_rgb(shadow_info.shadow_color)
                text_shadow = TextShadow(
                    alpha=shadow_info.shadow_alpha,
                    color=shadow_rgb_color,
                    diffuse=shadow_info.shadow_diffuse,
                    distance=shadow_info.shadow_distance,
                    angle=shadow_info.shadow_angle
                )
        
        # 7.1 创建文本背景（has_background 为开关，未给 background_info 时用剪映默认黑色背景）
        text_background = None
        if has_background:
            bg_info = background_info or TextBackgroundInfo()
            text_background = TextBackground(
                color=_normalize_hex_color(bg_info.background_color),
                style=bg_info.background_style,
                alpha=bg_info.background_alpha,
                round_radius=bg_info.background_round_radius,
                height=bg_info.background_height,
                width=bg_info.background_width,
                # 构造器的偏移参数按剪映 UI 坐标（0.5 居中）再换算成草稿坐标，
                # 这里先给居中值占位，下面直接写草稿坐标，避免 *2-1 往返引入浮点噪声
                horizontal_offset=0.5,
                vertical_offset=0.5,
            )
            text_background.horizontal_offset = bg_info.background_horizontal_offset
            text_background.vertical_offset = bg_info.background_vertical_offset
            logger.info(
                f"Created text background, color: {text_background.color}, "
                f"style: {text_background.style}, alpha: {text_background.alpha}, "
                f"round_radius: {text_background.round_radius}, "
                f"size: {text_background.width}x{text_background.height}, "
                f"offset: ({text_background.horizontal_offset}, {text_background.vertical_offset})"
            )

        # 8. 创建文本片段
        text_segment = TextSegment(
            text=caption['text'],
            timerange=timerange,
            style=text_style,
            border=text_border,            # 添加边框
            background=text_background,    # 添加背景
            font=font_type,                # 添加字体
            shadow=text_shadow,            # 添加阴影
            clip_settings=clip_settings
        )
        
        if fixed_width_value is not None:
            try:
                text_segment.fixed_width = float(fixed_width_value)
            except (TypeError, ValueError):
                logger.warning(
                    f"Invalid fixed_width value: {fixed_width_value!r}, keeping auto width"
                )
        if force_apply_value is not None:
            text_segment.force_apply_line_max_width = bool(force_apply_value)
        logger.info(
            f"Created text segment, material_id: {text_segment.material_id}, "
            f"fixed_width: {text_segment.fixed_width}, "
            f"auto_wrapping: {text_style.auto_wrapping}, "
            f"force_apply_line_max_width: {text_segment.force_apply_line_max_width}"
        )
        logger.info(f"Text segment details - start: {caption['start']}, duration: {caption_duration}, text: {caption['text'][:50]}")

        # 10. 处理花字效果
        if text_effect:
            try:
                resolved_effect = resolve_text_effect(text_effect)
                if resolved_effect:
                    text_segment.add_effect(resolved_effect['effect_id'])
                    logger.info(f"Added text effect: {text_effect} (effect_id: {resolved_effect['effect_id']})")
            except Exception as e:
                logger.error(f"Failed to add text effect '{text_effect}': {str(e)}")

        # 10.1 处理文字模板（须在片段加入轨道前绑定，届时才会导出模板素材）
        if resolved_template:
            try:
                text_segment.add_text_template(
                    resolved_template['effect_id'],
                    name=resolved_template.get('name', ''),
                    category_id=resolved_template.get('category_id', ''),
                    category_name=resolved_template.get('category_name', ''),
                    resources=resolved_template.get('resources'),
                    animation=resolved_template.get('animation'),
                    extra_material=resolved_template.get('extra_material'),
                )
                logger.info(
                    f"Added text template: {template_identifier} "
                    f"(effect_id: {resolved_template['effect_id']}, "
                    f"material_id: {text_segment.text_template.material_id})"
                )
            except Exception as e:
                logger.error(f"Failed to add text template '{template_identifier}': {str(e)}")

        # 10.2 处理气泡（挂到 extra_material_refs 上，须在片段加入轨道前绑定）
        # 气泡只负责文字底下的装饰底板，不动文字自身的 fill/stroke/shadow，
        # 故不像花字那样重置 text_color / border_color / has_shadow。
        if resolved_bubble:
            try:
                text_segment.add_bubble(
                    resolved_bubble['effect_id'],
                    resolved_bubble['resource_id'],
                    name=resolved_bubble.get('name', ''),
                    category_id=resolved_bubble.get('category_id', ''),
                    category_name=resolved_bubble.get('category_name', ''),
                    extra_material=resolved_bubble.get('extra_material'),
                )
                logger.info(
                    f"Added text bubble: {bubble_identifier} "
                    f"(effect_id: {resolved_bubble['effect_id']}, "
                    f"resource_id: {resolved_bubble['resource_id']})"
                )
            except Exception as e:
                logger.error(f"Failed to add text bubble '{bubble_identifier}': {str(e)}")

        # 10.3 处理发光（同样挂到 extra_material_refs 上，须在片段加入轨道前绑定）
        # 发光只负责文字边缘的一层辉光，不动文字自身的 fill/stroke/shadow，
        # 与气泡一样不重置 text_color / border_color / has_shadow。
        if resolved_glow:
            try:
                text_segment.add_glow(
                    resolved_glow['effect_id'],
                    resolved_glow['resource_id'],
                    name=resolved_glow.get('name', ''),
                    panel_id=resolved_glow.get('panel_id', 'text_glow'),
                    bloom_params=resolved_glow.get('bloom_params'),
                    extra_material=resolved_glow.get('extra_material'),
                )
                logger.info(
                    f"Added text glow: {text_glow} "
                    f"(effect_id: {resolved_glow['effect_id']}, "
                    f"resource_id: {resolved_glow['resource_id']})"
                )
            except Exception as e:
                logger.error(f"Failed to add text glow '{text_glow}': {str(e)}")

        # 11. 处理关键词高亮（颜色/描边/字号/阴影均在同一字幕的 styles 分区内完成，不另建片段）
        if caption.get('keyword'):
            keyword_color = caption.get('keyword_color', '#ff7100')  # 默认橙色
            keyword_rgb_color = hex_to_rgb(keyword_color)
            keyword_font_size = caption.get('keyword_font_size')  # 获取关键词字体大小
            keyword_border_color = caption.get('keyword_border_color')  # 获取关键词边框颜色
            # 优先使用keyword_border_color，如果没有指定则使用border_color
            if keyword_border_color:
                keyword_border_rgb_color = hex_to_rgb(keyword_border_color)
            elif border_color:
                keyword_border_rgb_color = hex_to_rgb(border_color)
            else:
                keyword_border_rgb_color = None

            keyword_font_meta = None
            keyword_font_name = caption.get('keyword_font')
            if keyword_font_name:
                keyword_font_type = resolve_font_type(keyword_font_name)
                if keyword_font_type is None:
                    logger.warning(
                        f"Keyword font '{keyword_font_name}' not found, "
                        f"falling back to caption font"
                    )
                else:
                    keyword_font_meta = keyword_font_type.value

            keyword_has_shadow = bool(caption.get('keyword_has_shadow', False))
            if disable_keyword_shadow:
                keyword_has_shadow = False
            keyword_shadow_info = caption.get('keyword_shadow_info')

            if keyword_has_shadow:
                # 与 keyword_color / keyword_border_color 一样：在同一段字幕内用互不重叠的 styles 分区表达。
                # 有关键词阴影时改用完整分区，避免「全量 base + 局部 shadows」被剪映当成整段阴影。
                normal_shadows = None
                if has_shadow and text_shadow is not None:
                    normal_shadows = [text_shadow.export_json()]
                    # 阴影已写入各 style 分区，清除素材级 shadow，避免再强制写到 styles[0]
                    text_segment.shadow = None
                apply_keyword_partitioned_styles(
                    text_segment,
                    caption['keyword'],
                    keyword_rgb_color,
                    keyword_font_size,
                    keyword_border_rgb_color,
                    keyword_shadows=_shadow_info_to_export_list(keyword_shadow_info),
                    normal_shadows=normal_shadows,
                    normal_border_rgb=(
                        hex_to_rgb(border_color) if border_color else None
                    ),
                    keyword_font_meta=keyword_font_meta,
                    border_alpha=border_alpha,
                    border_width=border_width,
                )
            else:
                apply_keyword_highlight(
                    text_segment,
                    caption['keyword'],
                    keyword_rgb_color,
                    keyword_font_size,
                    keyword_border_rgb_color,
                    keyword_font_meta=keyword_font_meta,
                    border_alpha=border_alpha,
                    border_width=border_width,
                )

            logger.info(
                f"Applied keyword highlighting: {caption['keyword']} with color {keyword_color}, "
                f"font {keyword_font_name}, font size {keyword_font_size}, "
                f"border color {keyword_border_color or border_color}, "
                f"has_shadow {keyword_has_shadow}"
            )
        
        # 12. 处理动画效果
        if caption.get('in_animation'):
            in_animation_name = caption['in_animation']
            in_animation_enum = map_animation_name_to_enum(in_animation_name, "in")
            if in_animation_enum:
                # 获取动画时长，优先使用指定时长，否则使用默认时长
                in_duration = caption.get('in_animation_duration')
                try:
                    text_segment.add_animation(in_animation_enum, duration=in_duration)
                    logger.info(f"Added in animation: {in_animation_name}")
                except Exception as e:
                    logger.error(f"Failed to add in animation '{in_animation_name}': {str(e)}")
            else:
                logger.warning(f"In animation not found: {in_animation_name}")
        
        if caption.get('out_animation'):
            out_animation_name = caption['out_animation']
            out_animation_enum = map_animation_name_to_enum(out_animation_name, "out")
            if out_animation_enum:
                # 获取动画时长，优先使用指定时长，否则使用默认时长
                out_duration = caption.get('out_animation_duration')
                try:
                    text_segment.add_animation(out_animation_enum, duration=out_duration)
                    logger.info(f"Added out animation: {out_animation_name}")
                except Exception as e:
                    logger.error(f"Failed to add out animation '{out_animation_name}': {str(e)}")
            else:
                logger.warning(f"Out animation not found: {out_animation_name}")
        
        if caption.get('loop_animation'):
            loop_animation_name = caption['loop_animation']
            loop_animation_enum = map_animation_name_to_enum(loop_animation_name, "loop")
            if loop_animation_enum:
                # 获取动画时长，优先使用指定时长，否则使用默认时长
                loop_duration = caption.get('loop_animation_duration')
                try:
                    text_segment.add_animation(loop_animation_enum, duration=loop_duration)
                    logger.info(f"Added loop animation: {loop_animation_name}")
                except Exception as e:
                    logger.error(f"Failed to add loop animation '{loop_animation_name}': {str(e)}")
            else:
                logger.warning(f"Loop animation not found: {loop_animation_name}")

        # 13. 向指定轨道添加片段
        script.add_segment(text_segment, track_name)

        # 14. 构造片段信息
        segment_info = {
            "id": text_segment.segment_id,
            "start": caption['start'],
            "end": caption['end']
        }

        return text_segment.segment_id, text_segment.material_id, segment_info
        
    except CustomException:
        # 重新抛出自定义异常
        raise
    except Exception as e:
        # 捕获其他未预期的异常并转换为自定义异常
        logger.error(f"Unexpected error in add_caption_to_draft: {str(e)}")
        raise CustomException(CustomError.CAPTION_ADD_FAILED)


def _shadow_info_to_export_list(shadow_info: Optional[dict] = None) -> List[dict]:
    """将 keyword_shadow_info / 默认阴影转为 styles[].shadows 数组。"""
    return [_build_text_shadow(shadow_info).export_json()]


def _find_keyword_ranges(text: str, keywords: str) -> List[Tuple[int, int]]:
    """按关键词长度优先匹配，返回不重叠的 [start, end) 字符下标区间。"""
    keyword_list = sorted(
        (kw.strip() for kw in keywords.split('|') if kw.strip()),
        key=len,
        reverse=True,
    )
    used = set()
    ranges: List[Tuple[int, int]] = []
    for keyword in keyword_list:
        start_pos = 0
        while start_pos < len(text):
            start_pos = text.find(keyword, start_pos)
            if start_pos == -1:
                break
            end_pos = start_pos + len(keyword)
            if any(i in used for i in range(start_pos, end_pos)):
                start_pos = end_pos
                continue
            ranges.append((start_pos, end_pos))
            used.update(range(start_pos, end_pos))
            start_pos = end_pos
    ranges.sort(key=lambda item: item[0])
    return ranges


def _font_style_json(font_meta) -> Optional[dict]:
    """将 EffectMeta 转为 styles[].font 结构。
    path 必须为 \"D:\"，剪映打开后会自动搜索并改写为真实字体路径。
    """
    if font_meta is None:
        return None
    return {
        "id": font_meta.resource_id,
        "path": "D:",
    }


def _border_width_to_draft(width: float) -> float:
    """剪映 UI 描边宽度（0-100）→ 草稿 strokes[].width（0-0.2），与 TextBorder 内部换算保持一致。"""
    return width / 100.0 * 0.2


def _build_style_partition(
    start: int,
    end: int,
    *,
    color: tuple,
    font_size: float,
    bold: bool,
    italic: bool,
    underline: bool,
    border_rgb: Optional[tuple] = None,
    border_alpha: float = 1.0,
    border_width: float = 40.0,
    shadows: Optional[List[dict]] = None,
    include_shadow_field: bool = False,
    font_meta=None,
) -> dict:
    """构造单个互不重叠的 style 分区（range 使用字符下标，与 keyword_color 历史行为一致）。"""
    style = {
        "fill": {
            "content": {
                "solid": {
                    "color": list(color),
                },
            },
        },
        "range": [start, end],
        "size": font_size,
    }
    if bold:
        style["bold"] = True
    if italic:
        style["italic"] = True
    if underline:
        style["underline"] = True
    if border_rgb is not None:
        style["strokes"] = [{
            "content": {
                "solid": {
                    "alpha": border_alpha,
                    "color": list(border_rgb),
                }
            },
            "width": _border_width_to_draft(border_width),
        }]
    if include_shadow_field:
        style["shadows"] = list(shadows) if shadows else []
    font_json = _font_style_json(font_meta)
    if font_json is not None:
        style["font"] = font_json
    return style


def apply_keyword_partitioned_styles(
    text_segment: TextSegment,
    keywords: str,
    keyword_color: tuple,
    keyword_font_size: float = None,
    keyword_border_color: tuple = None,
    keyword_shadows: Optional[List[dict]] = None,
    normal_shadows: Optional[List[dict]] = None,
    normal_border_rgb: Optional[tuple] = None,
    keyword_font_meta=None,
    border_alpha: float = 1.0,
    border_width: float = 40.0,
):
    """
    用互不重叠的 styles 分区表达关键词样式（含可选局部阴影）。

    与 add_text_style / keyword_color 相同：仍是同一条字幕，不新建片段。
    当需要关键词阴影时，必须用完整分区，而不能「全量 base + 局部 shadows 叠加」，
    否则剪映容易把阴影作用到整段文字。
    """
    text = text_segment.text
    font_size = keyword_font_size if keyword_font_size is not None else text_segment.style.size
    keyword_ranges = _find_keyword_ranges(text, keywords)
    include_shadow_field = bool(keyword_shadows or normal_shadows)
    # 关键词字体优先；未指定则与整段字幕字体一致
    keyword_font = keyword_font_meta if keyword_font_meta is not None else text_segment.font
    normal_font = text_segment.font

    styles: List[dict] = []
    cursor = 0
    for start, end in keyword_ranges:
        if cursor < start:
            styles.append(_build_style_partition(
                cursor,
                start,
                color=text_segment.style.color,
                font_size=text_segment.style.size,
                bold=text_segment.style.bold,
                italic=text_segment.style.italic,
                underline=text_segment.style.underline,
                border_rgb=normal_border_rgb,
                border_alpha=border_alpha,
                border_width=border_width,
                shadows=normal_shadows,
                include_shadow_field=include_shadow_field,
                font_meta=normal_font,
            ))
        styles.append(_build_style_partition(
            start,
            end,
            color=keyword_color,
            font_size=font_size,
            bold=text_segment.style.bold,
            italic=text_segment.style.italic,
            underline=text_segment.style.underline,
            border_rgb=keyword_border_color,
            border_alpha=border_alpha,
            border_width=border_width,
            shadows=keyword_shadows,
            include_shadow_field=include_shadow_field,
            font_meta=keyword_font,
        ))
        cursor = end

    if cursor < len(text):
        styles.append(_build_style_partition(
            cursor,
            len(text),
            color=text_segment.style.color,
            font_size=text_segment.style.size,
            bold=text_segment.style.bold,
            italic=text_segment.style.italic,
            underline=text_segment.style.underline,
            border_rgb=normal_border_rgb,
            border_alpha=border_alpha,
            border_width=border_width,
            shadows=normal_shadows,
            include_shadow_field=include_shadow_field,
            font_meta=normal_font,
        ))

    if not styles:
        styles.append(_build_style_partition(
            0,
            len(text),
            color=text_segment.style.color,
            font_size=text_segment.style.size,
            bold=text_segment.style.bold,
            italic=text_segment.style.italic,
            underline=text_segment.style.underline,
            border_rgb=normal_border_rgb,
            border_alpha=border_alpha,
            border_width=border_width,
            shadows=normal_shadows,
            include_shadow_field=include_shadow_field,
            font_meta=normal_font,
        ))

    text_segment.extra_styles = styles
    text_segment.use_extra_styles_only = True


def _build_text_shadow(shadow_info: Optional[dict] = None) -> TextShadow:
    """根据 shadow_info（或默认值）构造 TextShadow。"""
    if shadow_info is None:
        return TextShadow(
            alpha=0.9,
            color=hex_to_rgb("#000000"),
            diffuse=15.0,
            distance=5.0,
            angle=-45.0,
        )
    return TextShadow(
        alpha=float(shadow_info.get("shadow_alpha", 1.0)),
        color=hex_to_rgb(str(shadow_info.get("shadow_color", "#000000"))),
        diffuse=float(shadow_info.get("shadow_diffuse", 15.0)),
        distance=float(shadow_info.get("shadow_distance", 5.0)),
        angle=float(shadow_info.get("shadow_angle", -45.0)),
    )


def apply_keyword_highlight(
    text_segment: TextSegment,
    keywords: str,
    keyword_color: tuple,
    keyword_font_size: float = None,
    keyword_border_color: tuple = None,
    keyword_has_shadow: bool = False,
    keyword_shadow_info: Optional[dict] = None,
    keyword_font_meta=None,
    border_alpha: float = 1.0,
    border_width: float = 40.0,
):
    """
    应用关键词高亮到文本片段（颜色 / 字号 / 描边 / 字体）。

    与历史行为一致：在同一字幕上追加 extra_styles，range 使用字符下标。
    关键词阴影请走 apply_keyword_partitioned_styles。
    """
    del keyword_has_shadow, keyword_shadow_info

    keyword_list = keywords.split('|')
    text = text_segment.text
    font_size = keyword_font_size if keyword_font_size is not None else text_segment.style.size
    keyword_font_json = _font_style_json(keyword_font_meta)

    for keyword in keyword_list:
        keyword = keyword.strip()
        if not keyword:
            continue

        start_pos = 0
        while start_pos < len(text):
            start_pos = text.find(keyword, start_pos)
            if start_pos == -1:
                break

            end_pos = start_pos + len(keyword)
            highlight_style = {
                "fill": {
                    "content": {
                        "solid": {
                            "color": list(keyword_color)
                        }
                    }
                },
                "range": [start_pos, end_pos],
                "size": font_size,
            }
            if text_segment.style.bold:
                highlight_style["bold"] = True
            if text_segment.style.italic:
                highlight_style["italic"] = True
            if text_segment.style.underline:
                highlight_style["underline"] = True

            if keyword_border_color is not None:
                highlight_style["strokes"] = [{
                    "content": {
                        "solid": {
                            "alpha": border_alpha,
                            "color": list(keyword_border_color)
                        }
                    },
                    "width": _border_width_to_draft(border_width)
                }]

            if keyword_font_json is not None:
                highlight_style["font"] = dict(keyword_font_json)
            else:
                # 未指定 keyword_font 时显式沿用主体字幕字体，避免仅改字号时丢字体
                body_font_json = _font_style_json(text_segment.font)
                if body_font_json is not None:
                    highlight_style["font"] = dict(body_font_json)
                elif text_segment.font is None:
                    highlight_style["font"] = {"id": "", "path": "D:"}

            text_segment.extra_styles.append(highlight_style)
            start_pos = end_pos


def _normalize_caption_identifier(value: Any) -> Optional[str]:
    """将逐条字幕的 text_template / text_bubble 归一化：非字符串或空白视为未指定"""
    if isinstance(value, str) and value.strip():
        return value
    return None


def parse_captions_data(json_str: str) -> List[Dict[str, Any]]:
    """
    解析字幕数据的JSON字符串，处理可选字段的默认值
    
    Args:
        json_str: 包含字幕数据的JSON字符串，格式如下：
        [
            {
                "start": 0,  # [必选] 字幕开始时间（微秒）
                "end": 10000000,  # [必选] 字幕结束时间（微秒）
                "text": "你好，剪映",  # [必选] 字幕文本内容
                "keyword": "好",  # [可选] 关键词（用|分隔多个关键词）
                "keyword_color": "#457616",  # [可选] 关键词颜色，默认"#ff7100"
                "keyword_border_color": "#000000",  # [可选] 关键词边框颜色，默认None
                "keyword_font": None,  # [可选] 关键词字体，默认与整段 font 一致
                "keyword_font_size": None,  # [可选] 关键词字体大小，默认与正文 size 一致
                "keyword_has_shadow": False,  # [可选] 是否启用关键词阴影，默认False
                "keyword_shadow_info": None,  # [可选] 关键词阴影参数，默认None
                "font_size": 15,  # [可选] 文本字体大小，默认15
                "in_animation": None,  # [可选] 入场动画，默认None
                "out_animation": None,  # [可选] 出场动画，默认None
                "loop_animation": None,  # [可选] 循环动画，默认None
                "in_animation_duration": None,  # [可选] 入场动画时长，默认None
                "out_animation_duration": None,  # [可选] 出场动画时长，默认None
                "loop_animation_duration": None,  # [可选] 循环动画时长，默认None
                "text_template": None,  # [可选] 文字模板名称或effect_id，默认None
                "text_bubble": None  # [可选] 气泡名称/resource_id/effect_id，或"effect_id:resource_id"显式ID对，默认None
            }
        ]
        
    Returns:
        包含字幕对象的数组，每个对象都处理了默认值
        
    Raises:
        CustomException: 当JSON格式错误或缺少必选字段时抛出
    """
    try:
        # 解析JSON字符串
        data = json.loads(json_str)
        logger.debug(f"Parsed JSON data: {data}")
    except json.JSONDecodeError as e:
        logger.error(f"JSON parse error: {e.msg}")
        raise CustomException(CustomError.INVALID_CAPTION_INFO, f"JSON parse error: {e.msg}")
    
    # 确保输入是列表
    if not isinstance(data, list):
        logger.error("captions should be a list")
        raise CustomException(CustomError.INVALID_CAPTION_INFO, "captions should be a list")
    
    result = []
    
    for i, item in enumerate(data):
        if not isinstance(item, dict):
            logger.error(f"the {i}th item should be a dict")
            raise CustomException(CustomError.INVALID_CAPTION_INFO, f"the {i}th item should be a dict")
        
        # 检查必选字段
        required_fields = ["start", "end", "text"]
        missing_fields = [field for field in required_fields if field not in item]
        
        if missing_fields:
            logger.error(f"the {i}th item is missing required fields: {', '.join(missing_fields)}")
            raise CustomException(CustomError.INVALID_CAPTION_INFO, f"the {i}th item is missing required fields: {', '.join(missing_fields)}")
        
        # 创建处理后的对象，设置默认值
        processed_item = {
            "start": item["start"],
            "end": item["end"],
            "text": item["text"],
            "keyword": item.get("keyword", None),
            "keyword_color": item.get("keyword_color", "#ff7100"),
            "keyword_border_color": item.get("keyword_border_color", None),
            "keyword_font": item.get("keyword_font", None),
            "keyword_font_size": item.get("keyword_font_size", None),
            "keyword_has_shadow": bool(item.get("keyword_has_shadow", False)),
            "keyword_shadow_info": _normalize_keyword_shadow_info(item.get("keyword_shadow_info")),
            "font_size": item.get("font_size", None),
            "fixed_width": item.get("fixed_width", None),
            "auto_wrapping": item.get("auto_wrapping", None),
            "force_apply_line_max_width": item.get("force_apply_line_max_width", None),
            "in_animation": item.get("in_animation", None),
            "out_animation": item.get("out_animation", None),
            "loop_animation": item.get("loop_animation", None),
            "in_animation_duration": item.get("in_animation_duration", None),
            "out_animation_duration": item.get("out_animation_duration", None),
            "loop_animation_duration": item.get("loop_animation_duration", None),
            "text_template": _normalize_caption_identifier(item.get("text_template", None)),
            "text_bubble": _normalize_caption_identifier(item.get("text_bubble", None))
        }
        
        # 验证数值类型和范围
        if not isinstance(processed_item["start"], (int, float)) or processed_item["start"] < 0:
            logger.error(f"the {i}th item has invalid start time: {processed_item['start']}")
            raise CustomException(CustomError.INVALID_CAPTION_INFO, f"the {i}th item has invalid start time")
        
        if not isinstance(processed_item["end"], (int, float)) or processed_item["end"] <= processed_item["start"]:
            logger.error(f"the {i}th item has invalid end time: {processed_item['end']}")
            raise CustomException(CustomError.INVALID_CAPTION_INFO, f"the {i}th item has invalid end time")

        # 将时间转换为整数（微秒），兼容 start/end 为小数的情况
        processed_item["start"] = int(processed_item["start"])
        processed_item["end"] = int(processed_item["end"])
        if processed_item["end"] <= processed_item["start"]:
            logger.error(
                f"the {i}th item has invalid end time after int conversion: "
                f"start={processed_item['start']}, end={processed_item['end']}"
            )
            raise CustomException(CustomError.INVALID_CAPTION_INFO, f"the {i}th item has invalid end time")
        
        if not isinstance(processed_item["text"], str) or len(processed_item["text"].strip()) == 0:
            logger.error(f"the {i}th item has invalid text: {processed_item['text']}")
            raise CustomException(CustomError.INVALID_CAPTION_INFO, f"the {i}th item has invalid text")
        
        # 验证keyword_font_size参数；未传或非法时置为 None，应用时回退正文 size
        if processed_item["keyword_font_size"] is not None and (
                not isinstance(processed_item["keyword_font_size"], (int, float)) or
                processed_item["keyword_font_size"] <= 0):
            logger.warning(
                f"the {i}th item has invalid keyword_font_size: {processed_item['keyword_font_size']}, "
                f"falling back to caption font size"
            )
            processed_item["keyword_font_size"] = None

        if processed_item["keyword_font"] is not None:
            if not isinstance(processed_item["keyword_font"], str) or not processed_item["keyword_font"].strip():
                processed_item["keyword_font"] = None
            else:
                processed_item["keyword_font"] = processed_item["keyword_font"].strip()
        
        result.append(processed_item)
    
    logger.info(f"Successfully parsed {len(result)} caption items")
    return result


def _normalize_keyword_shadow_info(shadow_info: Any) -> Optional[Dict[str, Any]]:
    """将关键词阴影参数规范化为与 ShadowInfo 一致的字典。"""
    if shadow_info is None:
        return None

    if isinstance(shadow_info, ShadowInfo):
        return {
            "shadow_alpha": shadow_info.shadow_alpha,
            "shadow_color": shadow_info.shadow_color,
            "shadow_diffuse": shadow_info.shadow_diffuse,
            "shadow_distance": shadow_info.shadow_distance,
            "shadow_angle": shadow_info.shadow_angle,
        }

    if not isinstance(shadow_info, dict):
        logger.warning(f"Invalid keyword_shadow_info type: {type(shadow_info)}, ignoring")
        return None

    return {
        "shadow_alpha": float(shadow_info.get("shadow_alpha", 1.0)),
        "shadow_color": str(shadow_info.get("shadow_color", "#000000")),
        "shadow_diffuse": float(shadow_info.get("shadow_diffuse", 15.0)),
        "shadow_distance": float(shadow_info.get("shadow_distance", 5.0)),
        "shadow_angle": float(shadow_info.get("shadow_angle", -45.0)),
    }


def map_animation_name_to_enum(animation_name: str, animation_type: str):
    """
    将动画名称字符串映射到对应的枚举值
    
    Args:
        animation_name: 动画名称字符串
        animation_type: 动画类型 ("in", "out", "loop")
    
    Returns:
        对应的动画枚举值，如果未找到则返回None
    """
    # 入场动画映射
    in_animation_map = {}
    for attr_name in dir(TextIntro):
        attr = getattr(TextIntro, attr_name)
        if isinstance(attr, TextIntro):
            in_animation_map[attr.value.title] = attr
    
    # 出场动画映射
    out_animation_map = {}
    for attr_name in dir(TextOutro):
        attr = getattr(TextOutro, attr_name)
        if isinstance(attr, TextOutro):
            out_animation_map[attr.value.title] = attr
    
    # 循环动画映射
    loop_animation_map = {}
    for attr_name in dir(TextLoopAnim):
        attr = getattr(TextLoopAnim, attr_name)
        if isinstance(attr, TextLoopAnim):
            loop_animation_map[attr.value.title] = attr
    
    if animation_type == "in":
        return in_animation_map.get(animation_name)
    elif animation_type == "out":
        return out_animation_map.get(animation_name)
    elif animation_type == "loop":
        return loop_animation_map.get(animation_name)
    
    return None


def hex_to_rgb(hex_color: str) -> tuple:
    """
    将十六进制颜色值转换为RGB三元组（0-1范围）
    
    Args:
        hex_color: 十六进制颜色值，如"#ffffff"或"ffffff"
    
    Returns:
        RGB三元组，取值范围为[0, 1]
    """
    # 去掉首尾空白后再处理 #，否则 " #RRGGBB" 会 lstrip 不到 # 导致长度校验失败
    hex_color = hex_color.strip().lstrip('#')
    
    # 确保是6位十六进制
    if len(hex_color) != 6:
        logger.warning(f"Invalid hex color format: {hex_color}, using white as default")
        return (1.0, 1.0, 1.0)
    
    try:
        # 转换为RGB值（0-255）
        r = int(hex_color[0:2], 16)
        g = int(hex_color[2:4], 16)
        b = int(hex_color[4:6], 16)
        
        # 转换为0-1范围
        return (r / 255.0, g / 255.0, b / 255.0)
    except ValueError:
        logger.warning(f"Invalid hex color format: {hex_color}, using white as default")
        return (1.0, 1.0, 1.0)


_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def _normalize_hex_color(hex_color: str, default: str = "#000000") -> str:
    """
    归一化十六进制颜色为草稿使用的 "#RRGGBB" 形式

    与 hex_to_rgb 不同，背景色不做 RGB 转换——剪映草稿的 background_color
    就是原始的 "#RRGGBB" 字符串，非法值会原样落进草稿，故这里先做一次校验。

    Args:
        hex_color: 十六进制颜色值，如 "#ffffff" 或 "ffffff"
        default: 校验失败时的回退颜色，默认黑色

    Returns:
        形如 "#RRGGBB" 的颜色字符串
    """
    raw = (hex_color or "").strip()
    digits = raw.lstrip('#')
    # 逐字符判断，不用 int(digits, 16)：后者会接受 "0x1234" 这类带前缀的写法
    if len(digits) != 6 or any(c not in _HEX_DIGITS for c in digits):
        logger.warning(f"Invalid hex color format: {raw}, using {default} as default")
        return default
    return f"#{digits.upper()}"