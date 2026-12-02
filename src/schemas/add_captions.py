from pydantic import BaseModel, Field
from typing import List, Optional


class ShadowInfo(BaseModel):
    """文本阴影参数"""
    shadow_alpha: float = Field(default=1.0, ge=0.0, le=1.0, description="阴影不透明度, 取值范围为[0, 1]")
    shadow_color: str = Field(default="#000000", description="阴影颜色（十六进制）")
    shadow_diffuse: float = Field(default=15.0, ge=0.0, le=100.0, description="阴影扩散程度, 取值范围为[0, 100]")
    shadow_distance: float = Field(default=5.0, ge=0.0, le=100.0, description="阴影距离, 取值范围为[0, 100]")
    shadow_angle: float = Field(default=-45.0, ge=-180.0, le=180.0, description="阴影角度, 取值范围为[-180, 180]")


class TextBackgroundInfo(BaseModel):
    """文本背景参数

    字段名与剪映草稿 `materials.texts[*]` 的 `background_*` 字段一一对应，
    取值也按草稿语义给出（故可把草稿字段直接搬过来）。
    """
    background_color: str = Field(default="#000000", description="背景颜色（十六进制，如 #000000）")
    background_style: int = Field(
        default=1, ge=1, le=2, description="背景样式, 1/2 分别对应剪映中的两种样式（0 表示无背景，不可传入）"
    )
    background_alpha: float = Field(default=1.0, ge=0.0, le=1.0, description="背景不透明度, 取值范围为[0, 1]")
    background_round_radius: float = Field(
        default=0.0, ge=0.0, le=1.0, description="背景圆角半径, 与剪映中一致, 取值范围为[0, 1]"
    )
    background_height: float = Field(
        default=0.14, ge=0.0, le=1.0, description="背景高度, 与剪映中一致, 取值范围为[0, 1]"
    )
    background_width: float = Field(
        default=0.14, ge=0.0, le=1.0, description="背景宽度, 与剪映中一致, 取值范围为[0, 1]"
    )
    background_horizontal_offset: float = Field(
        default=0.0, ge=-1.0, le=1.0, description="背景水平偏移（草稿坐标）, 0 为居中, 负值向左"
    )
    background_vertical_offset: float = Field(
        default=0.0, ge=-1.0, le=1.0, description="背景竖直偏移（草稿坐标）, 0 为居中, 负值向上"
    )


class AddCaptionsRequest(BaseModel):
    """批量添加字幕请求参数"""
    draft_url: str = Field(default="", description="草稿URL")
    captions: str = Field(default="", description="字幕信息列表, 用JSON字符串表示")
    text_color: str = Field(default="#ffffff", description="文本颜色（十六进制）")
    border_color: Optional[str] = Field(default=None, description="边框颜色（十六进制）")
    border_alpha: float = Field(
        default=1.0, ge=0.0, le=1.0, description="描边不透明度（0.0-1.0），仅在传入描边颜色时生效"
    )
    border_width: float = Field(
        default=40.0, ge=0.0, le=100.0, description="描边宽度，与剪映中一致，取值范围为[0, 100]，仅在传入描边颜色时生效"
    )
    alignment: int = Field(
        default=1,
        ge=0,
        le=5,
        description="文本对齐方式：0左/1中/2右（横排），3垂直居中/4垂直左对齐/5垂直右对齐（竖排）",
    )
    alpha: float = Field(default=1.0, ge=0.0, le=1.0, description="文本透明度（0.0-1.0）")
    font: Optional[str] = Field(default=None, description="字体名称")
    font_size: int = Field(default=15, ge=1, description="字体大小")
    letter_spacing: Optional[float] = Field(default=None, description="字间距")
    line_spacing: Optional[float] = Field(default=None, description="行间距")
    line_max_width: float = Field(
        default=0.82,
        ge=0.0,
        le=1.0,
        description="每行最大行宽占屏幕宽度比例，取值范围为[0, 1]，默认 0.82",
    )
    fixed_width: Optional[float] = Field(
        default=None,
        description="文本固定宽度（像素）；不传保持剪映自动宽度 -1",
    )
    auto_wrapping: Optional[bool] = Field(
        default=None,
        description="是否自动换行；不传保持默认开启",
    )
    scale_x: float = Field(default=1.0, description="水平缩放")
    scale_y: float = Field(default=1.0, description="垂直缩放")
    transform_x: float = Field(default=0.0, description="水平位移")
    transform_y: float = Field(default=0.0, description="垂直位移")
    style_text: bool = Field(default=False, description="是否使用样式文本")
    underline: bool = Field(default=False, description="文字下划线开关")
    italic: bool = Field(default=False, description="文本斜体开关")
    bold: bool = Field(default=False, description="文本加粗开关")
    has_shadow: bool = Field(default=False, description="是否启用文本阴影")
    shadow_info: Optional[ShadowInfo] = Field(default=None, description="文本阴影参数")
    has_background: bool = Field(
        default=False, description="是否启用字幕背景（文字底下的一层纯色底板）；未提供 background_info 时使用剪映默认黑色背景"
    )
    background_info: Optional[TextBackgroundInfo] = Field(
        default=None, description="字幕背景参数；has_background=false 时本字段被忽略"
    )
    text_effect: Optional[str] = Field(default=None, description="花字效果名称或 effect_id，例如：'白字橘色发光花字'")
    text_template: Optional[str] = Field(
        default=None,
        description="文字模板名称或 effect_id（数字 resource_id 可直接透传）；与 text_effect 互斥，同时传入时文字模板优先",
    )
    text_bubble: Optional[str] = Field(
        default=None,
        description=(
            "气泡名称或 resource_id/effect_id；清单外的气泡传 \"effect_id:resource_id\" 显式 ID 对。"
            "优先级为 文字模板 > 气泡 > 花字"
        ),
    )
    text_glow: Optional[str] = Field(
        default=None,
        description=(
            "发光预设名称（如 '外发光'）或 resource_id/effect_id；"
            "清单外的发光传 \"effect_id:resource_id\" 显式 ID 对。与花字/文字模板/气泡都不互斥，可叠加"
        ),
    )


class CaptionItem(BaseModel):
    """单个字幕信息"""
    start: int = Field(..., description="字幕开始时间（微秒）")
    end: int = Field(..., description="字幕结束时间（微秒）")
    text: str = Field(..., description="字幕文本内容")
    keyword: Optional[str] = Field(default=None, description="关键词（用|分隔多个关键词）")
    keyword_color: str = Field(default="#ff7100", description="关键词颜色")
    keyword_border_color: Optional[str] = Field(default=None, description="关键词边框颜色")
    keyword_font: Optional[str] = Field(default=None, description="关键词字体名称（展示名/枚举名/别名）；未指定则与整段字幕 font 一致")
    keyword_font_size: Optional[int] = Field(default=None, ge=1, description="关键词字体大小；未指定则与本条普通文本字号一致")
    keyword_has_shadow: bool = Field(default=False, description="是否启用关键词阴影")
    keyword_shadow_info: Optional[ShadowInfo] = Field(default=None, description="关键词阴影参数")
    font_size: int = Field(default=15, ge=1, description="文本字体大小")
    fixed_width: Optional[float] = Field(
        default=None,
        description="本条字幕的固定宽度（像素）；不传则用接口级 fixed_width",
    )
    auto_wrapping: Optional[bool] = Field(
        default=None,
        description="本条字幕是否自动换行；不传则用接口级 auto_wrapping",
    )
    force_apply_line_max_width: Optional[bool] = Field(
        default=None,
        description="本条字幕是否强制应用 line_max_width；不传则跟随 auto_wrapping",
    )
    in_animation: Optional[str] = Field(default=None, description="入场动画")
    out_animation: Optional[str] = Field(default=None, description="出场动画")
    loop_animation: Optional[str] = Field(default=None, description="循环动画")
    in_animation_duration: Optional[int] = Field(default=None, description="入场动画时长")
    out_animation_duration: Optional[int] = Field(default=None, description="出场动画时长")
    loop_animation_duration: Optional[int] = Field(
        default=None,
        description="循环动画单次循环时长（微秒），与 get_text_animations 中 loop 的 duration 一致；不填则用该动画默认值",
    )
    text_effect: Optional[str] = Field(default=None, description="花字效果名称或 effect_id，例如：'白字橘色发光花字'")
    text_template: Optional[str] = Field(
        default=None,
        description="文字模板名称或 effect_id；未指定则使用接口级 text_template；与 text_effect 互斥，文字模板优先",
    )
    text_bubble: Optional[str] = Field(
        default=None,
        description=(
            "本条字幕的气泡名称或 resource_id/effect_id，或 \"effect_id:resource_id\" 显式 ID 对；"
            "未指定则使用接口级 text_bubble"
        ),
    )


class SegmentInfo(BaseModel):
    """片段信息"""
    id: str = Field(..., description="片段ID")
    start: int = Field(..., description="片段开始时间（微秒）")
    end: int = Field(..., description="片段结束时间（微秒）")


class AddCaptionsResponse(BaseModel):
    """添加字幕响应参数"""
    draft_url: str = Field(default="", description="草稿URL")
    track_id: str = Field(default="", description="字幕轨道ID")
    text_ids: List[str] = Field(default=[], description="字幕ID列表")
    segment_ids: List[str] = Field(default=[], description="字幕片段ID列表")
    segment_infos: List[SegmentInfo] = Field(default=[], description="片段信息列表")