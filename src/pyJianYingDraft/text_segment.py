"""定义文本片段及其相关类"""

import json
import math
import uuid
from copy import deepcopy

from typing import Dict, Tuple, Any, List
from typing import Union, Optional, Literal

from .time_util import Timerange, tim
from .segment import ClipSettings, VisualSegment
from .animation import SegmentAnimations, TemplateAnimation, Text_animation

from .metadata import FontType, EffectMeta
from .metadata import TextIntro, TextOutro, TextLoopAnim


def _rgb_to_hex(color: Tuple[float, float, float]) -> str:
    r, g, b = [max(0, min(255, int(round(c * 255)))) for c in color]
    return f"#{r:02X}{g:02X}{b:02X}"


# 发光的 bloom_params 兜底值: 取自剪映草稿里「外发光」预设的实证取值。
# 各预设的 range/strength 不同, 由调用方按预设传入; 这里只保证字段齐全可用。
DEFAULT_BLOOM_PARAMS: Dict[str, Any] = {
    "color": "#FFFFFF",
    "dir_x": 0.5,
    "dir_y": 0.5,
    "range": 0.2,
    "strength": 0.3,
}


def _style_range_end(text: str) -> int:
    """剪映 content.styles[].range 使用字符下标（非 UTF-16 字节长度）。"""
    return len(text)


def _font_content_json(font: Optional[EffectMeta]) -> Dict[str, str]:
    """styles[].font：系统字体 id 为空；自定义字体用 resource_id。
    path 必须为 \"D:\"，剪映打开后会自动搜索并改写为真实字体路径。
    """
    if font is None:
        return {"id": "", "path": "D:"}
    return {"id": font.resource_id, "path": "D:"}


def _build_fonts_material_entry(font: EffectMeta) -> Dict[str, Any]:
    """materials.texts[].fonts[] 单项，对齐剪映官方草稿结构。"""
    return {
        "category_id": "",
        "category_name": "",
        "effect_id": font.resource_id,
        "file_uri": "",
        "id": str(uuid.uuid4()).upper(),
        "path": "D:",
        "request_id": "",
        "resource_id": font.resource_id,
        "source_platform": 0,
        "team_id": "",
        "title": font.name,
    }


def _shadow_point(angle: float, distance: float) -> Dict[str, float]:
    """按角度/距离估算 shadow_point；默认 -45°/5 与官方草稿一致。"""
    rad = math.radians(angle)
    factor = 0.9 * (distance / 5.0)
    return {"x": math.cos(rad) * factor, "y": math.sin(rad) * factor}

class TextStyle:
    """字体样式类"""

    size: float
    """字体大小"""

    bold: bool
    """是否加粗"""
    italic: bool
    """是否斜体"""
    underline: bool
    """是否加下划线"""

    color: Tuple[float, float, float]
    """字体颜色, RGB三元组, 取值范围为[0, 1]"""
    alpha: float
    """字体不透明度"""

    align: Literal[0, 1, 2]
    """对齐方式"""
    vertical: bool
    """是否为竖排文本"""

    letter_spacing: int
    """字符间距"""
    line_spacing: int
    """行间距"""

    auto_wrapping: bool
    """是否自动换行"""
    max_line_width: float
    """最大行宽, 取值范围为[0, 1]"""

    def __init__(self, *, size: float = 8.0, bold: bool = False, italic: bool = False, underline: bool = False,
                 color: Tuple[float, float, float] = (1.0, 1.0, 1.0), alpha: float = 1.0,
                 align: Literal[0, 1, 2] = 0, vertical: bool = False,
                 letter_spacing: int = 0, line_spacing: int = 0,
                 auto_wrapping: bool = False, max_line_width: float = 0.82):
        """
        Args:
            size (`float`, optional): 字体大小, 默认为8.0
            bold (`bool`, optional): 是否加粗, 默认为否
            italic (`bool`, optional): 是否斜体, 默认为否
            underline (`bool`, optional): 是否加下划线, 默认为否
            color (`Tuple[float, float, float]`, optional): 字体颜色, RGB三元组, 取值范围为[0, 1], 默认为白色
            alpha (`float`, optional): 字体不透明度, 取值范围[0, 1], 默认不透明
            align (`int`, optional): 对齐方式, 0: 左对齐, 1: 居中, 2: 右对齐, 默认为左对齐
            vertical (`bool`, optional): 是否为竖排文本, 默认为否
            letter_spacing (`int`, optional): 字符间距, 定义与剪映中一致, 默认为0
            line_spacing (`int`, optional): 行间距, 定义与剪映中一致, 默认为0
            auto_wrapping (`bool`, optional): 是否自动换行, 默认关闭
            max_line_width (`float`, optional): 每行最大行宽占屏幕宽度比例, 取值范围为[0, 1], 默认为0.82
        """
        self.size = size
        self.bold = bold
        self.italic = italic
        self.underline = underline

        self.color = color
        self.alpha = alpha

        self.align = align
        self.vertical = vertical

        self.letter_spacing = letter_spacing
        self.line_spacing = line_spacing

        self.auto_wrapping = auto_wrapping
        self.max_line_width = max_line_width

class TextBorder:
    """文本描边的参数"""

    alpha: float
    """描边不透明度"""
    color: Tuple[float, float, float]
    """描边颜色, RGB三元组, 取值范围为[0, 1]"""
    width: float
    """描边宽度"""

    def __init__(self, *, alpha: float = 1.0, color: Tuple[float, float, float] = (0.0, 0.0, 0.0), width: float = 40.0):
        """
        Args:
            alpha (`float`, optional): 描边不透明度, 取值范围[0, 1], 默认为1.0
            color (`Tuple[float, float, float]`, optional): 描边颜色, RGB三元组, 取值范围为[0, 1], 默认为黑色
            width (`float`, optional): 描边宽度, 与剪映中一致, 取值范围为[0, 100], 默认为40.0
        """
        self.alpha = alpha
        self.color = color
        self.width = width / 100.0 * 0.2  # 此映射可能不完全正确

    def export_json(self) -> Dict[str, Any]:
        """导出JSON数据, 放置在素材content的styles中"""
        return {
            "content": {
                "solid": {
                    "alpha": self.alpha,
                    "color": list(self.color),
                }
            },
            "width": self.width
        }

class TextBackground:
    """文本背景参数"""

    style: Literal[1, 2]
    """背景样式"""

    alpha: float
    """背景不透明度"""
    color: str
    """背景颜色, 格式为'#RRGGBB'"""
    round_radius: float
    """背景圆角半径"""
    height: float
    """背景高度"""
    width: float
    """背景宽度"""
    horizontal_offset: float
    """背景水平偏移"""
    vertical_offset: float
    """背景竖直偏移"""

    def __init__(self, *, color: str, style: Literal[1, 2] = 1, alpha: float = 1.0, round_radius: float = 0.0,
                 height: float = 0.14, width: float = 0.14,
                 horizontal_offset: float = 0.5, vertical_offset: float = 0.5):
        """
        Args:
            color (`str`): 背景颜色, 格式为'#RRGGBB'
            style (`int`, optional): 背景样式, 1和2分别对应剪映中的两种样式, 默认为1
            alpha (`float`, optional): 背景不透明度, 与剪映中一致, 取值范围[0, 1], 默认为1.0
            round_radius (`float`, optional): 背景圆角半径, 与剪映中一致, 取值范围[0, 1], 默认为0.0
            height (`float`, optional): 背景高度, 与剪映中一致, 取值范围为[0, 1], 默认为0.14
            width (`float`, optional): 背景宽度, 与剪映中一致, 取值范围为[0, 1], 默认为0.14
            horizontal_offset (`float`, optional): 背景水平偏移, 与剪映中一致, 取值范围为[0, 1], 默认为0.5
            vertical_offset (`float`, optional): 背景竖直偏移, 与剪映中一致, 取值范围为[0, 1], 默认为0.5
        """
        self.style = style

        self.alpha = alpha
        self.color = color
        self.round_radius = round_radius
        self.height = height
        self.width = width
        self.horizontal_offset = horizontal_offset * 2 - 1
        self.vertical_offset = vertical_offset * 2 - 1

    def export_json(self) -> Dict[str, Any]:
        """生成子JSON数据, 在TextSegment导出时合并到其中"""
        return {
            "background_style": self.style,
            "background_color": self.color,
            "background_alpha": self.alpha,
            "background_round_radius": self.round_radius,
            "background_height": self.height,
            "background_width": self.width,
            "background_horizontal_offset": self.horizontal_offset,
            "background_vertical_offset": self.vertical_offset,
        }

class TextBubble:
    """文本气泡素材, 与滤镜素材本质上一致

    与花字/文字模板不同, 气泡的`effect_id`与`resource_id`**不是同一个值**
    (剪映草稿中形如``effect_id="716434"``、``resource_id="6821385652727190024"``),
    两者都需给出。
    """

    global_id: str
    """气泡全局id, 由程序自动生成"""

    effect_id: str
    resource_id: str
    name: str
    """气泡名称, 未知时为空"""
    category_id: str
    """气泡分类id, 未知时为空"""
    category_name: str
    """气泡分类名称, 未知时为空"""
    extra_material: Dict[str, Any]
    """需要原样写入气泡素材的额外字段, 由配置提供"""

    def __init__(self, effect_id: str, resource_id: str, *, name: str = "",
                 category_id: str = "", category_name: str = "",
                 extra_material: Optional[Dict[str, Any]] = None):
        self.global_id = uuid.uuid4().hex
        self.effect_id = effect_id
        self.resource_id = resource_id
        self.name = name
        self.category_id = category_id
        self.category_name = category_name
        self.extra_material = dict(extra_material) if extra_material else {}

    def export_json(self) -> Dict[str, Any]:
        ret = {
            "apply_target_type": 0,
            "effect_id": self.effect_id,
            "id": self.global_id,
            "resource_id": self.resource_id,
            "type": "text_shape",
            "value": 1.0,
            # 不导出path和request_id
        }
        # 已知的名称/分类原样写入, 便于剪映气泡面板回显; 未知时保持最小结构
        if self.name:
            ret["name"] = self.name
        if self.category_id:
            ret["category_id"] = self.category_id
        if self.category_name:
            ret["category_name"] = self.category_name
        ret.update(self.extra_material)
        return ret

class TextEffect(TextBubble):
    """文本花字素材, 与滤镜素材本质上也一致"""

    def export_json(self) -> Dict[str, Any]:
        ret = super().export_json()
        ret["type"] = "text_effect"
        ret["source_platform"] = 1
        return ret

class TextGlow:
    """文本发光素材

    与气泡同属挂在文本片段``extra_material_refs``上的装饰素材, 但素材类型不同:
    发光的``type``为``"bloom"``(剪映发光面板``panel_id="text_glow"``),
    额外携带``bloom_params``(发光颜色/强度/范围/方向), ``value``为``0.0``而非``1.0``。

    与气泡一样, ``effect_id``与``resource_id``**不是同一个值**, 两者都需给出,
    否则剪映无法定位到该发光资源。
    """

    global_id: str
    """发光全局id, 由程序自动生成"""

    effect_id: str
    resource_id: str
    name: str
    """发光名称, 未知时为空"""
    panel_id: str
    """所属剪映面板, 默认为``text_glow``"""
    bloom_params: Dict[str, Any]
    """发光参数, 如颜色/强度/范围/方向"""
    extra_material: Dict[str, Any]
    """需要原样写入发光素材的额外字段, 由配置提供"""

    def __init__(self, effect_id: str, resource_id: str, *, name: str = "",
                 panel_id: str = "text_glow",
                 bloom_params: Optional[Dict[str, Any]] = None,
                 extra_material: Optional[Dict[str, Any]] = None):
        """
        Args:
            effect_id (`str`): 发光效果的effect_id
            resource_id (`str`): 发光效果的resource_id
            name (`str`, optional): 发光名称, 默认为空
            panel_id (`str`, optional): 所属剪映面板, 默认为``text_glow``
            bloom_params (`Dict[str, Any]`, optional): 发光参数(颜色/强度/范围/方向),
                各预设的取值不同, 默认用外发光的实证值
            extra_material (`Dict[str, Any]`, optional): 原样写入发光素材的额外字段
                (如剪映本机缓存path), 默认不写
        """
        self.global_id = uuid.uuid4().hex
        self.effect_id = effect_id
        self.resource_id = resource_id
        self.name = name
        self.panel_id = panel_id
        self.bloom_params = dict(bloom_params) if bloom_params else dict(DEFAULT_BLOOM_PARAMS)
        self.extra_material = dict(extra_material) if extra_material else {}

    def export_json(self) -> Dict[str, Any]:
        ret = {
            "adjust_params": [],
            "algorithm_artifact_path": "",
            "apply_target_type": 0,
            "bloom_params": dict(self.bloom_params),
            "category_id": "",
            "category_name": "",
            "color_match_info": None,
            "effect_id": self.effect_id,
            "enable_skin_tone_correction": False,
            "exclusion_group": [],
            "face_adjust_params": [],
            "formula_id": "",
            "id": self.global_id,
            "intensity_key": "",
            "multi_language_current": "",
            "panel_id": self.panel_id,
            "platform": "all",
            "request_id": "",
            "resource_id": self.resource_id,
            "source_platform": 0,
            "sub_type": "none",
            "time_range": None,
            "type": "bloom",
            "value": 0.0,
            "version": "",
            # 不导出path: 依赖创建者本机剪映缓存, 由剪映按resource_id自行拉取
        }
        # 已知的名称原样写入, 便于剪映发光面板回显; 未知时保持最小结构
        if self.name:
            ret["name"] = self.name
        ret.update(self.extra_material)
        return ret

class TextTemplateRef:
    """剪映「文字模板」素材的标识信息, 与文本素材通过 material_id 关联

    模板素材的其余字段(本机缓存 path、resources、装饰贴纸等)取决于创建者本机的
    剪映缓存, 本服务侧无从得知, 由剪映按 effect_id/resource_id 自行拉取。
    """

    effect_id: str
    """文字模板的effect_id, 也同时是其resource_id"""
    material_id: str
    """模板素材id, 文本片段的material_id指向它"""
    name: str
    """模板名称"""
    category_id: str
    """模板分类id"""
    category_name: str
    """模板分类名称"""
    resources: List[Dict[str, Any]]
    """模板资源清单(面板/path/resource_id), 剪映据此按resource_id拉取资源"""
    animation: Optional[Dict[str, Any]]
    """模板自带的入场动画参数, 写入片段的sticker_animation素材"""
    extra_material: Dict[str, Any]
    """需要原样写入模板素材的额外字段, 由配置提供"""

    def __init__(self, effect_id: str, *, name: str = "", category_id: str = "",
                 category_name: str = "", resources: Optional[List[Dict[str, Any]]] = None,
                 animation: Optional[Dict[str, Any]] = None,
                 extra_material: Optional[Dict[str, Any]] = None):
        """
        Args:
            effect_id (`str`): 文字模板的effect_id, 也同时是其resource_id
            name (`str`, optional): 模板名称, 默认为空
            category_id (`str`, optional): 模板分类id, 默认为空
            category_name (`str`, optional): 模板分类名称, 默认为空
            resources (`List[Dict[str, Any]]`, optional): 模板资源清单, 默认不写
            animation (`Dict[str, Any]`, optional): 模板自带的入场动画参数, 默认无
            extra_material (`Dict[str, Any]`, optional): 原样写入模板素材的额外字段
        """
        self.effect_id = effect_id
        self.material_id = str(uuid.uuid4()).upper()
        self.name = name
        self.category_id = category_id
        self.category_name = category_name
        self.resources = [dict(item) for item in resources] if resources else []
        self.animation = dict(animation) if animation else None
        self.extra_material = dict(extra_material) if extra_material else {}

class TextShadow:
    """文本阴影参数"""

    alpha: float
    """阴影不透明度, 取值范围为[0, 1]"""
    color: Tuple[float, float, float]
    """阴影颜色, RGB三元组, 取值范围为[0, 1]"""
    diffuse: float
    """阴影扩散程度, 此处定义与剪映中一致, 取值范围为[0, 100]"""
    distance: float
    """阴影距离, 取值范围为[0, 100]"""
    angle: float
    """阴影角度, 取值范围为[-180, 180]"""

    def __init__(self, *, alpha: float = 1.0, color: Tuple[float, float, float] = (0.0, 0.0, 0.0),
                 diffuse: float = 15.0, distance: float = 5.0, angle: float = -45.0):
        """
        Args:
            alpha (`float`, optional): 阴影不透明度, 取值范围为[0, 1], 默认为1.0
            color (`Tuple[float, float, float]`, optional): 阴影颜色, RGB三元组, 取值范围为[0, 1], 默认为黑色
            diffuse (`float`, optional): 阴影扩散程度, 此处定义与剪映中一致, 取值范围为[0, 100], 默认为15.0
            distance (`float`, optional): 阴影距离, 取值范围为[0, 100], 默认为5.0
            angle (`float`, optional): 阴影角度, 取值范围为[-180, 180], 默认为-45.0
        """
        self.alpha = alpha
        self.color = color
        self.diffuse = diffuse
        self.distance = distance
        self.angle = angle

    def export_json(self) -> Dict[str, Any]:
        return {
            "diffuse": self.diffuse / 100.0 / 6,  # /6是剪映自带的映射
            "alpha": self.alpha,
            "distance": self.distance,
            "content": {
                "solid": {
                    "color": list(self.color),
                }
            },
            "angle": self.angle
        }

class TextSegment(VisualSegment):
    """文本片段类, 目前仅支持设置基本的字体样式"""

    text: str
    """文本内容"""
    font: Optional[EffectMeta]
    """字体类型"""
    style: TextStyle
    """字体样式"""

    border: Optional[TextBorder]
    """文本描边参数, None表示无描边"""
    background: Optional[TextBackground]
    """文本背景参数, None表示无背景"""
    shadow: Optional[TextShadow]
    """文本阴影参数, None表示无阴影"""

    bubble: Optional[TextBubble]
    """文本气泡效果, 在放入轨道时加入素材列表中"""
    glow: Optional[TextGlow]
    """文本发光效果, 在放入轨道时加入素材列表中"""
    effect: Optional[TextEffect]
    """文本花字效果, 在放入轨道时加入素材列表中, 目前仅支持一部分花字效果"""
    text_template: Optional[TextTemplateRef]
    """文字模板, 设置后片段的material_id指向模板素材, 在放入轨道时加入素材列表中"""
    extra_styles: List[Dict[str, Any]]
    """额外的文本样式，用于关键词高亮等特殊样式"""

    def __init__(self, text: str, timerange: Timerange, *,
                 font: Optional[FontType] = None,
                 style: Optional[TextStyle] = None, clip_settings: Optional[ClipSettings] = None,
                 border: Optional[TextBorder] = None, background: Optional[TextBackground] = None,
                 shadow: Optional[TextShadow] = None):
        """创建文本片段, 并指定其时间信息、字体样式及图像调节设置

        片段创建完成后, 可通过`ScriptFile.add_segment`方法将其添加到轨道中

        Args:
            text (`str`): 文本内容
            timerange (`Timerange`): 片段在轨道上的时间范围
            font (`Font_type`, optional): 字体类型, 默认为系统字体
            style (`TextStyle`, optional): 字体样式, 包含大小/颜色/对齐/透明度等.
            clip_settings (`ClipSettings`, optional): 图像调节设置, 默认不做任何变换
            border (`TextBorder`, optional): 文本描边参数, 默认无描边
            background (`TextBackground`, optional): 文本背景参数, 默认无背景
            shadow (`TextShadow`, optional): 文本阴影参数, 默认无阴影
        """
        super().__init__(uuid.uuid4().hex, None, timerange, 1.0, 1.0, False, clip_settings=clip_settings)

        self.text = text
        self.font = font.value if font else None
        self.style = style or TextStyle()
        self.border = border
        self.background = background
        self.shadow = shadow

        self.bubble = None
        self.glow = None
        self.effect = None
        self.text_template = None
        self.extra_styles = []
        # 为 True 时 export 使用 extra_styles 作为完整 styles（互不重叠分区），不再叠加全量 base_style
        self.use_extra_styles_only = False
        # 文本固定宽度（像素）；-1 表示自动宽度。参考草稿用它控制单行/换行。
        self.fixed_width = -1.0
        self.fixed_height = -1.0
        # None：沿用 style.auto_wrapping；True/False：显式覆盖草稿的
        # force_apply_line_max_width。
        self.force_apply_line_max_width = None

        # 剪映文本片段的 extra_material_refs 指向 sticker_animation，而非 speed
        self.animations_instance = SegmentAnimations()
        self.extra_material_refs = [self.animations_instance.animation_id]

    @classmethod
    def create_from_template(cls, text: str, timerange: Timerange, template: "TextSegment") -> "TextSegment":
        """根据模板创建新的文本片段, 并指定其文本内容"""
        new_segment = cls(text, timerange, style=deepcopy(template.style), clip_settings=deepcopy(template.clip_settings),
                          border=deepcopy(template.border), background=deepcopy(template.background),
                          shadow=deepcopy(template.shadow))
        new_segment.font = deepcopy(template.font)
        new_segment.fixed_width = template.fixed_width
        new_segment.fixed_height = template.fixed_height
        new_segment.force_apply_line_max_width = template.force_apply_line_max_width

        # 处理动画等
        if template.animations_instance:
            new_segment.animations_instance = deepcopy(template.animations_instance)
            new_segment.animations_instance.animation_id = uuid.uuid4().hex
            # 替换默认空动画引用，避免重复挂载
            new_segment.extra_material_refs = [new_segment.animations_instance.animation_id]
        if template.bubble:
            new_segment.add_bubble(
                template.bubble.effect_id,
                template.bubble.resource_id,
                name=template.bubble.name,
                category_id=template.bubble.category_id,
                category_name=template.bubble.category_name,
                extra_material=template.bubble.extra_material,
            )
        if template.glow:
            new_segment.add_glow(
                template.glow.effect_id,
                template.glow.resource_id,
                name=template.glow.name,
                panel_id=template.glow.panel_id,
                bloom_params=template.glow.bloom_params,
                extra_material=template.glow.extra_material,
            )
        if template.effect:
            new_segment.add_effect(template.effect.effect_id)
        if template.text_template:
            # 必须重新生成素材id: 一个模板素材只能对应一个文本素材
            new_segment.add_text_template(
                template.text_template.effect_id,
                name=template.text_template.name,
                category_id=template.text_template.category_id,
                category_name=template.text_template.category_name,
                resources=template.text_template.resources,
                animation=template.text_template.animation,
                extra_material=template.text_template.extra_material,
            )

        return new_segment

    def add_animation(self, animation_type: Union[TextIntro, TextOutro, TextLoopAnim],
                      duration: Union[str, float, int, None] = None) -> "TextSegment":
        """将给定的入场/出场/循环动画添加到此片段的动画列表中, 出入场动画的持续时间可以自行设置.

        循环动画为剪映中的「循环」类型: ``duration`` 表示**单次循环**时长（微秒）, 与 ``get_text_animations``
        里 loop 的 ``duration`` 一致; 未指定时使用该动画元数据默认值. 循环从**入场结束之后**开始,
        至出场之前结束, 中间时段由剪映按该时长重复播放.

        注意: 若希望同时使用循环动画和入出场动画, 请**先添加出入场动画再添加循环动画**

        Args:
            animation_type (`TextIntro`, `TextOutro` or `TextLoopAnim`): 文本动画类型.
            duration (`str`, `int`, `float`, optional): 微秒; 字符串则调用 ``tim()`` 解析.
                对入场/出场为各自动画段时长; 对循环动画为单次循环时长.
        """
        if duration is None:
            duration = animation_type.value.duration
        duration = min(tim(duration), self.target_timerange.duration)

        if isinstance(animation_type, TextIntro):
            # 用户显式指定的入场动画优先于模板自带动画
            self.animations_instance.animations = [
                animation for animation in self.animations_instance.animations
                if not (animation.animation_type == "in"
                        and getattr(animation, "is_template_animation", False))
            ]
            start = 0
        elif isinstance(animation_type, TextOutro):
            start = self.target_timerange.duration - duration
        elif isinstance(animation_type, TextLoopAnim):
            intro_trange = self.animations_instance and self.animations_instance.get_animation_trange("in")
            outro_trange = self.animations_instance and self.animations_instance.get_animation_trange("out")
            start = intro_trange.end if intro_trange else 0
            outro_dur = outro_trange.duration if outro_trange else 0
            available = self.target_timerange.duration - start - outro_dur
            cycle = duration
            span_cap = max(1, available)
            duration = max(1, min(cycle, span_cap))
        else:
            raise TypeError("Invalid animation type %s" % type(animation_type))

        if self.animations_instance is None:
            self.animations_instance = SegmentAnimations()
            self.extra_material_refs.append(self.animations_instance.animation_id)

        self.animations_instance.add_animation(Text_animation(animation_type, start, duration))

        return self

    def add_bubble(self, effect_id: str, resource_id: str, *, name: str = "",
                   category_id: str = "", category_name: str = "",
                   extra_material: Optional[Dict[str, Any]] = None) -> "TextSegment":
        """根据素材信息添加气泡效果, 相应素材信息可通过`ScriptFile.inspect_material`从模板中获取

        气泡的`effect_id`与`resource_id`并非同一个值, 两者都需给出, 否则剪映无法
        定位到该气泡资源。

        Args:
            effect_id (`str`): 气泡效果的effect_id
            resource_id (`str`): 气泡效果的resource_id
            name (`str`, optional): 气泡名称, 默认为空
            category_id (`str`, optional): 气泡分类id, 默认为空
            category_name (`str`, optional): 气泡分类名称, 默认为空
            extra_material (`Dict[str, Any]`, optional): 原样写入气泡素材的额外字段
                (如剪映本机缓存path), 默认不写
        """
        self.bubble = TextBubble(effect_id, resource_id, name=name,
                                 category_id=category_id, category_name=category_name,
                                 extra_material=extra_material)
        self.extra_material_refs.append(self.bubble.global_id)
        return self

    def add_glow(self, effect_id: str, resource_id: str, *, name: str = "",
                 panel_id: str = "text_glow",
                 bloom_params: Optional[Dict[str, Any]] = None,
                 extra_material: Optional[Dict[str, Any]] = None) -> "TextSegment":
        """根据素材信息添加发光效果(剪映发光面板的预设, 如「外发光」「轮廓光」)

        相应素材信息可通过`ScriptFile.inspect_material`从模板中获取

        与气泡一样, 发光的`effect_id`与`resource_id`并非同一个值, 两者都需给出,
        否则剪映无法定位到该发光资源。发光只叠加一层辉光, 不改动文字自身的
        填充/描边/阴影。

        Args:
            effect_id (`str`): 发光效果的effect_id
            resource_id (`str`): 发光效果的resource_id
            name (`str`, optional): 发光名称, 默认为空
            panel_id (`str`, optional): 所属剪映面板, 默认为``text_glow``
            bloom_params (`Dict[str, Any]`, optional): 发光参数(颜色/强度/范围/方向),
                各预设的取值不同, 不传则用`DEFAULT_BLOOM_PARAMS`
            extra_material (`Dict[str, Any]`, optional): 原样写入发光素材的额外字段
                (如剪映本机缓存path), 默认不写
        """
        self.glow = TextGlow(effect_id, resource_id, name=name, panel_id=panel_id,
                             bloom_params=bloom_params, extra_material=extra_material)
        self.extra_material_refs.append(self.glow.global_id)
        return self

    def add_effect(self, effect_id: str) -> "TextSegment":
        """根据素材信息添加花字效果, 相应素材信息可通过`ScriptFile.inspect_material`从模板中获取

        Args:
            effect_id (`str`): 花字效果的effect_id, 也同时是其resource_id
        """
        self.effect = TextEffect(effect_id, effect_id)
        self.extra_material_refs.append(self.effect.global_id)
        return self

    def add_text_template(self, effect_id: str, *, name: str = "", category_id: str = "",
                          category_name: str = "",
                          resources: Optional[List[Dict[str, Any]]] = None,
                          animation: Optional[Dict[str, Any]] = None,
                          extra_material: Optional[Dict[str, Any]] = None) -> "TextSegment":
        """为文本片段套用剪映「文字模板」

        与`add_effect`(花字)不同, 文字模板不写入`extra_material_refs`, 而是让片段的
        material_id指向模板素材; 文本素材仍留在materials.texts中, 由模板素材的
        text_info_resources[].text_material_id反向关联。

        Args:
            effect_id (`str`): 文字模板的effect_id, 也同时是其resource_id
            name (`str`, optional): 模板名称, 默认为空
            category_id (`str`, optional): 模板分类id, 默认为空
            category_name (`str`, optional): 模板分类名称, 默认为空
            resources (`List[Dict[str, Any]]`, optional): 模板资源清单(panel/path/
                resource_id), 剪映据此拉取模板资源; 不提供则模板自带的动画等资源
                无法加载
            animation (`Dict[str, Any]`, optional): 模板自带的入场动画参数
                (type/start/duration/resource_id/path), 默认无
            extra_material (`Dict[str, Any]`, optional): 原样写入模板素材的额外字段
                (如装饰贴纸等), 默认不写
        """
        self.text_template = TextTemplateRef(
            effect_id, name=name, category_id=category_id,
            category_name=category_name, resources=resources,
            animation=animation, extra_material=extra_material)
        self._apply_template_animation()
        return self

    def _apply_template_animation(self) -> None:
        """把模板自带的动画追加到片段的sticker_animation素材

        用户显式调用`add_animation`时由后者替换模板动画, 见`add_animation`。
        """
        if self.text_template is None or not self.text_template.animation:
            return
        animation = self.text_template.animation
        resource_id = str(animation.get("resource_id", "") or "")
        animation_type = str(animation.get("type", "in") or "in")
        if not resource_id:
            return
        if self.animations_instance.get_animation_trange(animation_type) is not None:
            return

        start = max(0, int(animation.get("start", 0) or 0))
        duration = min(int(animation.get("duration", 500000) or 0),
                       max(0, self.target_timerange.duration - start))
        if duration <= 0:
            return

        self.animations_instance.add_animation(TemplateAnimation(
            animation_type=animation_type,
            start=start,
            duration=duration,
            resource_id=resource_id,
            path=str(animation.get("path", "") or ""),
        ))

    def export_json(self) -> Dict[str, Any]:
        """导出轨道片段 JSON，对齐剪映官方文本片段字段。"""
        json_dict = super().export_json()
        if self.text_template is not None:
            # 套用文字模板时, 片段指向模板素材而非文本素材
            json_dict["material_id"] = self.text_template.material_id
        json_dict.update({
            "caption_info": None,
            "cartoon": False,
            "enable_adjust": False,
            "enable_lut": False,
            "group_id": "",
            "hdr_settings": None,
            "intensifies_audio": False,
            "is_placeholder": False,
            "responsive_layout": {
                "enable": False,
                "horizontal_pos_layout": 0,
                "size_layout": 0,
                "target_follow": "",
                "vertical_pos_layout": 0,
            },
            "template_id": "",
            "template_scene": "default",
        })
        return json_dict

    def export_material(self) -> Dict[str, Any]:
        """与此文本片段联系的素材，字段对齐剪映官方草稿以便二次编辑。"""
        check_flag: int = 7
        if self.border:
            check_flag |= 8
        if self.background:
            check_flag |= 16
        if self.glow:
            check_flag |= 64

        if self.use_extra_styles_only and self.extra_styles:
            styles = list(self.extra_styles)
        else:
            base_style: Dict[str, Any] = {
                "fill": {
                    "content": {
                        "solid": {
                            "color": list(self.style.color)
                        }
                    }
                },
                "range": [0, _style_range_end(self.text)],
                "size": self.style.size,
            }
            # 仅在启用时写出格式位，贴近官方草稿精简结构
            if self.style.bold:
                base_style["bold"] = True
            if self.style.italic:
                base_style["italic"] = True
            if self.style.underline:
                base_style["underline"] = True
            if self.border:
                base_style["strokes"] = [self.border.export_json()]
            styles = [base_style] + self.extra_styles

        has_style_shadows = any(
            isinstance(style, dict) and bool(style.get("shadows"))
            for style in styles
        )
        if self.shadow or has_style_shadows:
            check_flag |= 32

        content_json = {
            "styles": styles,
            "text": self.text
        }
        if styles:
            font_json = _font_content_json(self.font)
            for style in content_json["styles"]:
                if isinstance(style, dict) and "font" not in style:
                    style["font"] = dict(font_json)
            if self.effect:
                content_json["styles"][0]["effectStyle"] = {
                    "id": self.effect.effect_id,
                    "path": "C:"  # 花字占位路径，剪映会自行解析
                }
            if self.shadow:
                content_json["styles"][0]["shadows"] = [self.shadow.export_json()]

        # 保证 styles 中 font 键顺序贴近官方：fill → font → size → range
        normalized_styles: List[Dict[str, Any]] = []
        for style in content_json["styles"]:
            if not isinstance(style, dict):
                continue
            ordered: Dict[str, Any] = {}
            for key in ("fill", "font", "size", "range"):
                if key in style:
                    ordered[key] = style[key]
            for key, value in style.items():
                if key not in ordered:
                    ordered[key] = value
            normalized_styles.append(ordered)
        content_json["styles"] = normalized_styles

        shadow_alpha = 0.9
        shadow_angle = -45.0
        shadow_color = ""
        shadow_distance = 5.0
        shadow_smoothing = 0.45
        if self.shadow:
            shadow_alpha = self.shadow.alpha
            shadow_angle = self.shadow.angle
            shadow_color = _rgb_to_hex(self.shadow.color)
            shadow_distance = self.shadow.distance
            shadow_smoothing = self.shadow.diffuse / 100.0 * 3.0  # 15 → 0.45

        border_color = ""
        border_alpha = 1.0
        border_width = 0.08
        if self.border:
            border_color = _rgb_to_hex(self.border.color)
            border_alpha = self.border.alpha
            border_width = self.border.width

        fonts_list: List[Dict[str, Any]] = []
        font_path = "D:"
        font_resource_id = ""
        if self.font:
            font_resource_id = self.font.resource_id
            fonts_list.append(_build_fonts_material_entry(self.font))

        ret: Dict[str, Any] = {
            "add_type": 0,
            "alignment": self.style.align,
            "background_alpha": 1.0,
            "background_color": "",
            "background_height": 0.14,
            "background_horizontal_offset": 0.0,
            "background_round_radius": 0.0,
            "background_style": 0,
            "background_vertical_offset": 0.0,
            "background_width": 0.14,
            "base_content": "",
            "bold_width": 0.0,
            "border_alpha": border_alpha,
            "border_color": border_color,
            "border_width": border_width,
            "caption_template_info": {
                "category_id": "",
                "category_name": "",
                "effect_id": "",
                "is_new": False,
                "path": "",
                "request_id": "",
                "resource_id": "",
                "resource_name": "",
                "source_platform": 0,
            },
            "check_flag": check_flag,
            "combo_info": {"text_templates": []},
            "content": json.dumps(content_json, ensure_ascii=False),
            "fixed_height": float(self.fixed_height),
            "fixed_width": float(self.fixed_width),
            "font_category_id": "",
            "font_category_name": "",
            "font_id": "",
            "font_name": "",
            "font_path": font_path,
            "font_resource_id": font_resource_id,
            "font_size": self.style.size,
            "font_source_platform": 0,
            "font_team_id": "",
            "font_title": "none",
            "font_url": "",
            "fonts": fonts_list,
            "force_apply_line_max_width": (bool(self.style.auto_wrapping) if self.force_apply_line_max_width is None else bool(self.force_apply_line_max_width)),
            "global_alpha": self.style.alpha,
            "group_id": "",
            "has_shadow": bool(self.shadow or has_style_shadows),
            "id": self.material_id,
            "initial_scale": 1.0,
            "inner_padding": -1.0,
            "is_rich_text": False,
            "italic_degree": 0,
            "ktv_color": "",
            "language": "",
            "layer_weight": 1,
            "letter_spacing": self.style.letter_spacing * 0.05,
            "line_feed": 1,
            "line_max_width": self.style.max_line_width,
            "line_spacing": 0.02 + self.style.line_spacing * 0.05,
            "multi_language_current": "none",
            "name": "",
            "original_size": [],
            "preset_category": "",
            "preset_category_id": "",
            "preset_has_set_alignment": False,
            "preset_id": "",
            "preset_index": 0,
            "preset_name": "",
            "recognize_task_id": "",
            "recognize_type": 0,
            "relevance_segment": [],
            "shadow_alpha": shadow_alpha,
            "shadow_angle": shadow_angle,
            "shadow_color": shadow_color,
            "shadow_distance": shadow_distance,
            "shadow_point": _shadow_point(shadow_angle, shadow_distance),
            "shadow_smoothing": shadow_smoothing,
            "shape_clip_x": False,
            "shape_clip_y": False,
            "source_from": "",
            "style_name": "",
            "sub_type": 0,
            "subtitle_keywords": None,
            "subtitle_template_original_fontsize": 0,
            "text_alpha": self.style.alpha,
            "text_color": _rgb_to_hex(self.style.color),
            "text_curve": None,
            "text_preset_resource_id": "",
            "text_size": 30,
            "text_to_audio_ids": [],
            "tts_auto_update": False,
            # 官方手动添加字幕使用 type=text（非 subtitle），否则二次编辑兼容性差
            "type": "text",
            "typesetting": int(self.style.vertical),
            "underline": bool(self.style.underline),
            "underline_offset": 0.22,
            "underline_width": 0.05,
            "use_effect_default_color": True,
            "words": {
                "end_time": [],
                "start_time": [],
                "text": [],
            },
        }

        if self.background:
            ret.update(self.background.export_json())

        if self.text_template is not None:
            # 套用文字模板时由模板决定配色, 素材侧不再提供默认颜色(对齐剪映官方草稿)
            ret["use_effect_default_color"] = False
            ret["text_color"] = ""

        return ret

    def build_text_template_material(self) -> Dict[str, Any]:
        """导出materials.text_templates中的模板素材, 字段对齐剪映官方草稿

        模板素材在片段加入轨道时快照一次, 此时`extra_material_refs`已就绪
        (动画素材id在片段构造时即已确定, 后续`add_animation`只往同一实例追加).

        Returns:
            模板素材字典, 其`id`即片段导出时的material_id

        Raises:
            `ValueError`: 当前片段未设置文字模板
        """
        if self.text_template is None:
            raise ValueError("当前文本片段未设置文字模板")

        material: Dict[str, Any] = {
            "aigc_config": {
                "font_item": {
                    "category_id": "",
                    "category_name": "",
                    "effect_id": "",
                    "file_uri": "",
                    "id": str(uuid.uuid4()).upper(),
                    "path": "",
                    "request_id": "",
                    "resource_id": "",
                    "source_platform": 0,
                    "team_id": "",
                    "title": "",
                },
                "model": "",
                "prompt": "",
                "seed": 0,
            },
            "aigc_type": "none",
            "category_id": self.text_template.category_id,
            "category_name": self.text_template.category_name,
            "check_flag": 7,
            "effect_id": self.text_template.effect_id,
            "formula_id": "",
            "id": self.text_template.material_id,
            "is_3d": False,
            "is_pre_rendered": False,
            "name": self.text_template.name,
            # 装饰贴纸、本机缓存路径等依赖创建者本机剪映缓存, 此处留空由剪映自行拉取
            "non_text_info_resources": [],
            "path": "",
            "platform": "all",
            "request_id": "",
            "resource_id": self.text_template.effect_id,
            # 资源清单让剪映按resource_id拉取模板自带的字体/贴纸/动画资源;
            # path可留空, 不依赖创建者本机缓存
            "resources": [dict(resource) for resource in self.text_template.resources],
            "source_platform": 1,
            "text_info_resources": [
                {
                    # 此处为本模板自带的固有布局, 与片段自身的clip(用户位移)无关
                    "attach_info": {
                        "clip": {
                            "alpha": 1.0,
                            "flip": {"horizontal": False, "vertical": False},
                            "rotation": 0.0,
                            "scale": {"x": 1.0, "y": 1.0},
                            "transform": {"x": 0.0, "y": 0.0},
                        },
                        "duration": self.target_timerange.duration,
                        "original_size_height": 0.0,
                        "original_size_width": 0.0,
                        "start_time": 0,
                    },
                    "extra_material_refs": list(self.extra_material_refs),
                    "text_material_id": self.material_id,
                }
            ],
            "text_template_preset_resource_id": "",
            "text_to_audio_ids": [],
            "type": "text_template",
            "version": "1.0.0",
        }

        # 配置提供的字段(如确切的path/resources)原样覆写
        material.update(self.text_template.extra_material)

        return material
