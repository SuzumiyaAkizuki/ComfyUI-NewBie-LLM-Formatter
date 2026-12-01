"""Local final-result submission for NewBie and Anima Formatter calls."""

import json
from copy import deepcopy

from prompt_agent.execution_context import check_interrupted
from prompt_agent.message_protocol import _assistant_tool_message, _sanitize_messages_for_gemini, _serialize_tool_calls
from prompt_agent.output_contract import SCHEMA, parse_envelope


FINAL_TOOL_NAME = "submit_final_output"
FINAL_OUTPUT_TOOL = {"type": "function", "function": {
    "name": FINAL_TOOL_NAME,
    "description": "提交最终提示词 xml_out 与中文说明及翻译 text_out。修订时重点说明本轮变化；首次生成的说明要求见系统契约。后端校验成功即输出工作流结果，无需复述。",
    "parameters": deepcopy(SCHEMA),
}}


def validate_final_output(mode, arguments):
    if mode not in ("NewBie", "Anima"):
        raise ValueError("当前模式不使用 submit_final_output")
    raw = json.dumps(arguments, ensure_ascii=False, allow_nan=False)
    prompt, _ = parse_envelope(raw)
    if mode == "NewBie" and "<img" not in prompt.lower():
        raise ValueError("xml_out 中未检测到 <img> XML")
    return raw


def submitted_output(agent):
    check_interrupted(agent)
    return getattr(agent, "_formatter_final_output", None)


def complete_formatter_output(agent, messages, *, purpose="最终结果提交", content=None):
    messages = list(messages)
    if content:
        messages.append({"role": "assistant", "content": content})
    agent._formatter_final_output = None
    messages.append({"role": "user", "content":
        "请调用 submit_final_output 提交最终 xml_out 和 text_out，不要直接输出 JSON 或 Markdown。"
        "xml_out 保留本模式要求的完整提示词；text_out 按系统要求填写中文说明与翻译，修订时重点说明本轮变动，不要求沿用上一轮结构。"})
    for _ in range(3):
        check_interrupted(agent)
        response = agent._create_completion(
            purpose=purpose, model=agent.model_name,
            messages=_sanitize_messages_for_gemini(messages, getattr(agent, "model_name", None)),
            tools=[FINAL_OUTPUT_TOOL], tool_choice={"type": "function", "function": {"name": FINAL_TOOL_NAME}},
            temperature=0.7, extra_body=agent._extra_body)
        if response.usage:
            agent._formatter_final_tokens = getattr(agent, "_formatter_final_tokens", 0) + response.usage.total_tokens
            agent._log_token_usage(response.usage)
        message = response.choices[0].message
        calls = _serialize_tool_calls(getattr(message, "tool_calls", None))
        if not calls:
            messages.append({"role": "assistant", "content": message.content or ""})
            messages.append({"role": "user", "content": "尚未提交结果，必须调用 submit_final_output。"})
            continue
        messages.append(_assistant_tool_message(message.content or "", calls, message))
        for call in calls:
            name = call["function"]["name"]
            if name == FINAL_TOOL_NAME:
                agent._formatter_final_output = None
            try:
                if name != FINAL_TOOL_NAME:
                    raise ValueError("最终提交阶段只允许 submit_final_output")
                raw = call["function"]["arguments"]
                # parse_envelope rejects duplicate keys before json.loads loses them.
                parse_envelope(raw)
                agent._log_tool_call(name, json.loads(raw))
                result = agent._execute_tool(name, json.loads(raw))
                agent._log_tool_result(name, result)
            except Exception as error:
                agent._raise_if_interrupted(error)
                result = json.dumps({"error": str(error)}, ensure_ascii=False)
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
        ready = submitted_output(agent)
        if ready is not None:
            return ready
    raise ValueError("模型未通过 submit_final_output 提交有效的 xml_out/text_out，已停止结果提交")
