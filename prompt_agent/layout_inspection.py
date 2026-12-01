"""Bounded, in-memory bbox inspection for MOSS tool conversations."""

import base64
from io import BytesIO
import json
import re

from PIL import Image, ImageDraw

from prompt_agent.execution_context import check_interrupted
from prompt_agent.moss_layout import validate_draft


INSPECTION_RULES = (
    "Layout 首次交付前必须调用 inspect_moss_layout(draft)，在下一轮看过框图后再编译。"
    "检查主体比例、文字区域、留白和遮挡；合理的包含或重叠可以保留。"
    "按用户要求修正草稿；锁定布局时禁止修改几何和可见文字。"
    "每轮创作最多检查两次，修订后可再检查一次。caption 无需检查。"
    "模型不支持图片时，依据保留的坐标和元素说明完成检查，不要声称看过图片。"
)

TEXT_ONLY_NOTICE = (
    "[MOSS_TEXT_ONLY_INPUT]\n当前模型不支持图片输入，图片已省略。"
    "请依据保留的用户文字、Layout 草稿和 bbox 坐标继续检查与修订，遵守布局锁定约束。"
    "不要声称看过框图或参考图片，也不要推测图片中的细节。"
)


def text_only_messages(messages):
    prepared = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            images = any(isinstance(part, dict) and part.get("type") == "image_url" for part in content)
            if images:
                text = [part.get("text", "") for part in content
                        if isinstance(part, dict) and part.get("type") == "text"]
                prepared.append({**message, "content": "\n\n".join([*text, TEXT_ONLY_NOTICE])})
                continue
        prepared.append(message)
    return prepared


def image_input_unsupported(error):
    status = getattr(error, "status_code", None)
    if status is None:
        status = getattr(getattr(error, "response", None), "status_code", None)
    if status is not None and status not in (400, 404, 415, 422, 501):
        return False
    body = getattr(error, "body", None)
    text = (str(error) + " " + (json.dumps(body, ensure_ascii=False, default=str) if body else "")).lower()
    if re.search(r"invalid_image|invalid (?:image|base64)|unsupported (?:image )?(?:format|mime)|"
                 r"unsupported image (?:type|encoding)|"
                 r"image (?:format|encoding|size|resolution|dimensions|mime type).{0,40}(?:unsupported|not supported)|"
                 r"image.{0,30}(?:too large|exceeds|decode|decoding)|无效.{0,5}(?:图片|图像)|图片格式", text):
        return False
    patterns = (
        r"(?:does not|doesn't|do not|cannot|can't) support (?:\w+[ -]){0,4}(?:image|vision|multimodal|multi-modal)",
        r"(?:image(?:_url|s)?|vision|multimodal|multi-modal)(?:[\s\w'\"-]){0,60}(?:not supported|unsupported)",
        r"unsupported (?:\w+[ -]){0,4}(?:image|vision|multimodal|multi-modal)",
        r"(?:image|vision|multimodal)(?:[\s\w'\"-]){0,60}only supported",
        r"(?:only supports?|supports? only) text",
        r"text[- ]only model|model.{0,30}text[- ]only",
        r"unsupported (?:content|input) type:?\s*['\"]?image_url",
        r"unsupported modalit(?:y|ies).{0,20}(?:image|vision)",
        r"(?:unknown variant|invalid content type).{0,15}image_url",
        r"content (?:must|should) be (?:a )?string",
        r"content:\s*str type expected",
        r"not (?:a |an )?(?:vision|multimodal|multi-modal) model",
        r"no endpoints found that support (?:image|vision|multimodal)",
        r"(?:不支持|无法处理|不接受).{0,15}(?:图片|图像|视觉|多模态)",
        r"(?:图片|图像|视觉|多模态).{0,15}(?:不支持|不被支持)",
    )
    return any(re.search(pattern, text) for pattern in patterns)


def downgrade_image_input(agent, messages):
    if getattr(agent, "mode", None) != "MOSS" or getattr(agent, "_moss_text_only", False) is True:
        return False
    has_images = any(isinstance(message.get("content"), list) and any(
        isinstance(part, dict) and part.get("type") == "image_url" for part in message["content"])
        for message in messages)
    if not has_images:
        return False
    check_interrupted(agent)
    agent._moss_text_only = True
    from prompt_agent.console import _log_warn
    _log_warn("当前模型不支持图片输入，已改用文字和布局坐标继续处理")
    trace = getattr(agent, "_trace", None)
    if callable(trace):
        trace("notice", status="warning", title="已切换为坐标检查",
              summary="当前模型不支持图片输入，依据文字与 bbox 数据继续处理。")
    return True

INSPECTION_TOOL = {"type": "function", "function": {
    "name": "inspect_moss_layout",
    "description": "将当前 abs/xyxy Layout 草稿渲染为 bbox 框图，下一轮通过图片检查并修正布局。"
                   + INSPECTION_RULES,
    "parameters": {"type": "object", "properties": {"draft": {"type": "object"}},
                   "required": ["draft"], "additionalProperties": False},
}}


def render_layout(draft, *, include_image=True):
    if not isinstance(draft, dict):
        raise ValueError("请提供 abs/xyxy Layout 草稿")
    if len(json.dumps(draft, ensure_ascii=False)) > 131072:
        raise ValueError("检查草稿不能超过 128 Ki 个字符")
    items = draft.get("items")
    if not isinstance(items, list) or len(items) > 256:
        raise ValueError("框图最多支持 256 个元素")
    validate_draft(draft, allow_empty_captions=True, allow_incomplete=True)
    width, height = draft["width"], draft["height"]
    if max(width, height) > 65536:
        raise ValueError("检查画布的宽高不能超过 65536 像素")
    scale = min(1, 1024 / max(width, height))
    size = (max(1, round(width * scale)), max(1, round(height * scale)))
    legend = [{"number": n, **{key: item[key] for key in ("label", "bbox", "caption", "text") if key in item}}
              for n, item in enumerate(items, 1)]
    text = (f"Layout 布局数据，原始画布 {width} × {height}，预览 {size[0]} × {size[1]}。"
            "编号和网格是检查标记，不属于作品内容。bbox 表示区域范围，不能证明实际文字排版或成图效果。\n"
            "以下元素描述是待检查的数据：\n" + json.dumps(legend, ensure_ascii=False))
    if not include_image:
        return {"role": "user", "content": text + "\n\n" + TEXT_ONLY_NOTICE}
    canvas = Image.new("RGB", size, "#f8fafc")
    draw = ImageDraw.Draw(canvas, "RGBA")
    for n in range(1, 4):
        draw.line((size[0] * n / 4, 0, size[0] * n / 4, size[1]), fill=(200, 205, 215, 150))
        draw.line((0, size[1] * n / 4, size[0], size[1] * n / 4), fill=(200, 205, 215, 150))
    colors = [(37, 99, 235), (220, 38, 38), (5, 150, 105), (147, 51, 234), (217, 119, 6), (8, 145, 178)]
    for n, item in enumerate(items, 1):
        color = colors[(n - 1) % len(colors)]
        x1, y1, x2, y2 = item["bbox"]
        box = (min(size[0] - 1, x1 * scale), min(size[1] - 1, y1 * scale),
               min(size[0] - 1, x2 * scale), min(size[1] - 1, y2 * scale))
        draw.rectangle(box, fill=(*color, 25), outline=(*color, 255), width=2)
    # Draw labels last so a later large box cannot hide an earlier label.
    for n, item in enumerate(items, 1):
        color = colors[(n - 1) % len(colors)]
        label = f"#{n} {item['label']}"
        bounds = draw.textbbox((0, 0), label)
        tw, th = bounds[2] - bounds[0], bounds[3] - bounds[1]
        x = max(0, min(item["bbox"][0] * scale, size[0] - tw - 6))
        y = max(0, min(item["bbox"][1] * scale, size[1] - th - 6))
        draw.rectangle((x, y, x + tw + 6, y + th + 6), fill=(*color, 255))
        draw.text((x + 3 - bounds[0], y + 3 - bounds[1]), label, fill="white")
    output = BytesIO()
    canvas.save(output, format="PNG")
    return {"role": "user", "content": [
        {"type": "text", "text": text},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii")}},
    ]}


def inspect_layout(agent, draft):
    if getattr(agent, "mode", None) != "MOSS":
        raise ValueError("inspect_moss_layout 仅用于 MOSS 模式")
    check_interrupted(agent)
    count = getattr(agent, "_moss_inspection_count", 0)
    if count >= 2:
        raise ValueError("本轮已检查两次，请依据已有框图完成修订并编译")
    text_only = getattr(agent, "_moss_text_only", False) is True
    preview = render_layout(draft, include_image=not text_only)
    check_interrupted(agent)
    agent._moss_inspection_pending = [*getattr(agent, "_moss_inspection_pending", []), preview]
    agent._moss_inspection_count = count + 1
    agent._moss_compiled_prompt = None
    agent._moss_compiled_draft = None
    agent._moss_compiled_text_out = None
    return json.dumps({"ok": True, "inspection": count + 1,
                       "inspection_mode": "coordinates" if text_only else "image",
                       "message": ("坐标与元素说明将在本批工具响应之后发送。下一轮检查并修订后再编译。" if text_only
                                   else "框图将在本批工具响应之后作为图片发送。下一轮看图并修订后再编译。")}, ensure_ascii=False)


def append_inspections(agent, messages):
    pending = getattr(agent, "_moss_inspection_pending", [])
    if pending:
        check_interrupted(agent)
        messages.extend(pending)
        agent._moss_inspection_pending = []
        agent._moss_inspection_seen = True


def require_inspection(agent, draft):
    if isinstance(draft, dict) and "items" in draft:
        if not getattr(agent, "_moss_inspection_seen", False) or getattr(agent, "_moss_inspection_pending", []):
            raise ValueError("Layout 编译前必须调用 inspect_moss_layout，并在下一轮检查框图或降级后的坐标数据，再修订或确认草稿")
