"""Shared final JSON contract and OpenAI-compatible response format selection."""
import json
from urllib.parse import urlparse

MARKER = "[FINAL_OUTPUT_JSON]"

def output_instruction(mode):
    if mode == "MOSS":
        return (MARKER + "\n最终 xml_out/text_out JSON 由后端组装。"
                "完成必要检索与设计后，调用 compile_moss_prompt，参数同时包含 draft 和非空 text_out。"
                "\n\n## 中文说明与翻译（由本节点规定）\n"
                "draft 为 caption 或 Layout 草稿对象。首次生成时，text_out 解释实际采用的标签、构图、空间关系和光照设计，"
                "并完整翻译草稿中的英文自然语言。修订时，text_out 重点说明本轮相对上一轮的变动，"
                "补充本轮涉及英文内容的中文翻译，无需重复未变化的内容，也不要求沿用上一轮的结构或标题。"
                "说明使用中立、简洁的中文，不写思考过程。"
                "text_out 是工具参数，不得放入 draft 或图像描述字段。"
                "编译成功后后端直接交付：xml_out 使用编译结果原文，text_out 使用该次提交的说明；"
                "Layout 的画布宽高及工作流尺寸提醒由后端补充。不要另外输出最终 JSON 或复述提示词。"
                "编译失败时根据工具错误修正后重试。此契约优先于格式工具、缓存规范和配置示例中的外层包装要求。")
    value = ("可直接使用的 MOSS 提示词字符串（支持 Danbooru 标签与自然语言；Layout 时为已完成的模型输入）"
             if mode == "MOSS" else "完整 <img> XML 字符串" if mode == "NewBie" else "可直接使用的完整 Anima 提示词字符串（标签与英文自然语言）")
    return (MARKER + "\n最终结果必须通过 submit_final_output 工具提交，参数恰好包含 xml_out 和 text_out 两个字符串字段。"
            "xml_out 为" + value + "；text_out 为中文解释及所需翻译。"
            '工具参数示例：{"xml_out":"...","text_out":"中文说明"}。'
            "工具参数中的换行、双引号和反斜杠必须按 JSON 标准转义；不要在消息正文输出最终 JSON、Markdown 标题或代码围栏。"
            "此契约优先于配置示例、缓存规范和格式工具中对外层输出包装的要求；其中的提示词内容结构仍须遵守。"
            "先完成必要检索，再调用 submit_final_output。校验成功后后端直接输出工作流结果，不再请求模型复述；校验失败时修正参数后重试。"
            "\n\n## 中文说明与翻译（由本节点规定）\n"
            + ("首次生成时，text_out 必须包含最终 XML 中 caption 的完整中文翻译。" if mode == "NewBie" else
               "首次生成时，text_out 解释实际采用的标签、构图、空间关系和光照设计，并完整翻译最终提示词中的英文自然语言。")
            + ("Layout 还必须说明本次草稿的画布宽高，提醒生成工作流使用相同尺寸。" if mode == "MOSS" else "")
            + "修订时，text_out 重点说明本轮相对上一轮的变动，补充本轮涉及英文内容的中文翻译；"
            "无需重复未变化的内容，不要求沿用上一轮的结构或标题。使用中立、简洁的中文，不输出思考过程或无关背景。"
            "上述说明全部放入 text_out，不向 xml_out 加入翻译、接口字段、解释文字或展示用代码围栏。")

SCHEMA = {"type": "object", "properties": {
    "xml_out": {"type": "string"}, "text_out": {"type": "string"}},
    "required": ["xml_out", "text_out"], "additionalProperties": False}

def response_format_settings(api_url, model_name="", *, has_tools=False):
    host = (urlparse(api_url).hostname or "").lower()
    def domain(name):
        return host == name or host.endswith("." + name)
    if has_tools:
        # Tool selection and final-answer schemas are separate request phases.
        return {}
    if "deepseek" in model_name.lower() and any(domain(d) for d in ("openrouter.ai", "vercel.com", "vercel.sh")):
        # A gateway accepting JSON Schema does not establish model-level support.
        return {"response_format": {"type": "json_object"}}
    if any(domain(d) for d in ("openrouter.ai", "googleapis.com", "vercel.com", "vercel.sh", "openai.com")):
        return {"response_format": {"type": "json_schema", "json_schema": {
            "name": "prompt_output", "strict": True, "schema": SCHEMA}}}
    if any(domain(d) for d in ("deepseek.com", "moonshot.cn", "moonshot.ai", "xiaomimimo.com")):
        return {"response_format": {"type": "json_object"}}
    # Anthropic's OpenAI compatibility ignores response_format; unknown proxies use prompts.
    return {}

def format_rejected(error):
    status = getattr(error, "status_code", None)
    if status is None:
        status = getattr(getattr(error, "response", None), "status_code", None)
    msg = str(error).lower()
    return status in (400, 422) and any(k in msg for k in (
        "response_format", "json_schema", "structured output")) and any(k in msg for k in (
        "unsupported", "not support", "not available", "unknown", "unrecognized", "not allowed", "invalid parameter"))

def parse_envelope(content):
    def unique_object(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("输出 JSON 存在重复字段: " + key)
            obj[key] = value
        return obj
    try:
        payload = json.loads(content, object_pairs_hook=unique_object)
    except (TypeError, json.JSONDecodeError) as error:
        raise ValueError("最终输出不是有效 JSON（可能被截断）；要求 xml_out/text_out 两个字符串字段") from error
    if not isinstance(payload, dict) or set(payload) != {"xml_out", "text_out"}:
        raise ValueError("最终 JSON 必须恰好包含 xml_out 和 text_out")
    if not all(isinstance(payload[k], str) for k in payload):
        raise ValueError("xml_out 和 text_out 必须都是字符串")
    if not payload["xml_out"].strip():
        raise ValueError("xml_out 不能为空")
    return payload["xml_out"], payload["text_out"]


def normalize_fewshot(content, mode):
    """Migrate old user examples at the configuration boundary, never parse replies as Markdown."""
    if not content:
        return content
    try:
        parse_envelope(content)
        return content
    except ValueError:
        from prompt_agent import utils
        if mode in ("Anima", "MOSS"):
            import re
            match = re.search(r"(?m)^#{2,}\s*中文解释\s*$", content)
            prompt, explanation = (content[:match.start()], content[match.end():]) if match else (content, "")
            prompt = re.sub(r"^\s*#{2,}\s*Prompt\s*\n", "", prompt)
            prompt = utils.strip_code_fences(prompt)
        else:
            prompt, explanation = utils.parse_newbie_content(content)
        return json.dumps({"xml_out": prompt.strip(), "text_out": explanation.strip()}, ensure_ascii=False)
