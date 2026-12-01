"""Local model-input specifications, separate from downstream presentation rules.

prompt_formats.json is a checked-in snapshot of the upstream MCP shared source.
Runtime never imports the upstream checkout or requires YAML/network access.
"""

import json
from functools import lru_cache
from pathlib import Path


MOSS_INTEGRATION_RULES = """
## MOSS 输出格式要求

### 提示词规则

1. 遵循用户对 caption 或 Layout 的明确要求。否则，对于普通场景、照片和插画，使用 caption。当特定文本放置、海报、多个面板或受控的物体关系会受益于边界框时，使用 Layout。详细的图像并不自动需要 Layout。
2. 艺术规范与输出结构分别选择：海报、封面、品牌视觉、包装、卡片和排版设计使用 art_profile="graphic_design"；普通场景、照片和插画使用 "illustration"。平面设计可用 caption，插画也可用 Layout；不要用是否存在边界框判断艺术规范。
   有工具时调用 get_moss_image_format 并传入所选 art_profile；无工具时使用下方对应的本地规范。只应用所选艺术规范，共用 MOSS 字段与编译规则。
3. 保留用户的主体、数量、关系、媒介、风格、排除项和预期可见文字。自行解决普通的创意空白；
4. **summary.caption（Layout格式）或 caption 格式构造方式**：`summary.caption` 字段支持 Danbooru 标签串、自然语言或两者混合。建议你采用两者混合，先列出标签列表，再写自然语言。
    在 summary.caption 自然语言描述部分，应尽可能使用已确认的 Danbooru 标签词汇；标签无法涵盖的细节再用其他自然语言补充。
5. **items[i]（Layout格式） ** 构造方式：请在`items[i].tags`字段填写经确认的 Danbooru 标签列表，在 `items[i].caption` 字段用自然语言描述。
    在 items[i].caption 自然语言描述部分，应尽可能使用已确认的 Danbooru 标签词汇；标签无法涵盖的细节再用其他自然语言补充。
6. **标签排序建议**：构造标签列表时，推荐按以下顺序排列以获得最佳生成性能：
   `Quality -> Score -> Meta -> Year -> Character -> Series -> Artist -> General`
   > 示例：`best quality, highres, hatsune miku, vocaloid, @foo bar, 1girl, blue hair`

### 工具调用规则

有工具可用时先调用 get_moss_image_format 获取规范；
平面设计沿用 Danbooru 检索规则：存在尚未被用户或缓存确认标签覆盖的视觉维度时，先用 search_tags 检索主体、图形、配色、媒介或风格。不要因采用 graphic_design 而跳过检索，也不要为检索添加无关人物或场景。无匹配标签的排印、网格和工艺细节用自然语言表达，不编造标签。
Low 模式使用预搜索标签，Close 模式沿用普通生成流程；最终编译阶段不重新搜索。
缓存规范只在艺术规范仍适用时复用；用户将插画改为平面设计或反向切换时，应重新调用 get_moss_image_format，传入新的 art_profile，并以新规范替代旧规范。相同艺术规范不重复获取。
平面设计默认满画幅二维设计稿；有明确样机要求时再描述展示环境。用户指定的可见文字须逐字保留，包括长文、标点和换行，不得因精简字数或装饰性排印建议改写、删减或转为纹理。没有文字的设计不强加标题或文案。
Layout 使用原始像素 abs/xyxy 草稿坐标，禁止自行换算。
按 get_moss_image_format 返回的 MOSS 规范组织 caption 或 Layout 草稿。
所有最终提示词（包括普通 caption）都必须在现有工具循环中调用 compile_moss_prompt 编译。
调用时同时提供 draft 和非空 text_out；text_out 放在 draft 外层，按本轮说明要求填写中文说明与翻译。首次生成时说明完整设计，修订时重点说明本轮变动。
提交编译即表示设计已完成；先完成必要检索，再提交最终草稿。编译成功后后端直接结束循环，不再请求模型复述结果。
编译失败时修正草稿并重试；禁止跳过编译或交付错误信息。

### 输出格式规则

最终 JSON 由后端组装：xml_out 使用 compile_moss_prompt 的成功返回值，text_out 使用该次调用提交的中文说明。
模型无需另外生成最终 JSON，也不要复制编译结果。
最终 xml_out 必须是可直接用于 MOSS 的提示词字符串，不是等待编排器编译的草稿包装。
首次生成时，text_out 说明实际采用的标签与设计，并完整翻译英文自然语言；修订时重点说明本轮变动及涉及英文内容的中文翻译，不要求沿用上一轮结构。Layout 的画布尺寸及工作流提醒由后端补充。

"""

@lru_cache(maxsize=1)
def _load_formats():
    path = Path(__file__).with_name("prompt_formats.json")
    formats = json.loads(path.read_text(encoding="utf-8"))
    for mode in ("NewBie", "Anima"):
        if not isinstance(formats.get(mode), str) or not formats[mode].strip():
            raise ValueError(f"本地格式规范缺少非空文本: {mode}")
    moss = formats.get("MOSS")
    for key in ("illustration", "graphic_design", "shared"):
        if not isinstance(moss, dict) or not isinstance(moss.get(key), str) or not moss[key].strip():
            raise ValueError(f"本地 MOSS 格式规范缺少非空文本: {key}")
    return formats


def get_format_spec(mode, art_profile=None):
    """Return only the model-input specification; presentation is added separately."""
    if art_profile is not None and (mode != "MOSS" or art_profile not in ("illustration", "graphic_design")):
        raise ValueError("art_profile 仅支持 MOSS 的 illustration 或 graphic_design")
    value = _load_formats()[mode]
    if mode == "MOSS":
        return value[art_profile or "illustration"] + "\n\n" + value["shared"]
    return value


def get_format_context(mode):
    """Provide both conditional art profiles and one shared MOSS schema."""
    if mode != "MOSS":
        return get_format_spec(mode)
    value = _load_formats()[mode]
    return ("## MOSS 艺术规范选择\n按用户用途选择 illustration 或 graphic_design。"
            "以下两个条件章节只应用一个，共用末尾的 MOSS 结构规范。\n\n"
            "## 仅当 art_profile=illustration 时应用\n" + value["illustration"]
            + "\n\n## 仅当 art_profile=graphic_design 时应用\n" + value["graphic_design"]
            + "\n\n## 两种艺术规范共用的 MOSS 结构\n" + value["shared"])


def get_system_additions(mode, config):
    """Legacy system_prompt* fields are intentionally never merged into the spec."""
    key = {"NewBie": "system_prompt_extra", "Anima": "system_prompt_extra_anima",
           "MOSS": "system_prompt_extra_moss"}[mode]
    sections = [MOSS_INTEGRATION_RULES] if mode == "MOSS" else []
    extra = config.get(key, "")
    if isinstance(extra, str) and extra.strip():
        sections.append("## 用户补充要求\n" + extra.strip())
    return "\n\n".join(sections)
