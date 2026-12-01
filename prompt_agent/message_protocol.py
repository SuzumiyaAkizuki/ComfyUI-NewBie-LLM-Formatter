"""Provider-compatible message normalization and reasoning replay helpers."""

import json
import re
from types import SimpleNamespace
from urllib.parse import urlsplit


_GEMINI_MODEL_PATTERN = re.compile(
    r"(?:^|[/.:])gemini(?:[-_.:]|\d|$)",
    flags=re.IGNORECASE,
)


def _is_gemini_model(model_name):
    """仅对明确的 Gemini 模型标识返回 True。"""
    return bool(_GEMINI_MODEL_PATTERN.search(str(model_name or "").strip()))


def is_google_ai_studio(api_url):
    url = urlsplit(api_url or "")
    return (url.hostname == "generativelanguage.googleapis.com"
            and re.fullmatch(r"/v\d+(?:alpha|beta)?/openai/?", url.path) is not None)


def google_thinking_settings(model_name, thinking):
    """Build the JSON extensions passed to the OpenAI SDK's extra_body."""
    model = model_name.strip().lower().removeprefix("models/")
    config = {"include_thoughts": thinking}
    settings = {"extra_body": {"google": {"thinking_config": config}}}
    if model.startswith(("gemini-2.5-pro", "gemini-2.5-flash")) and "image" not in model:
        lowest_budget = 128 if model.startswith("gemini-2.5-pro") else 0
        config["thinking_budget"] = 24576 if thinking else lowest_budget
    elif model.startswith(("gemini-3", "gemini-4", "gemini-robotics-er-2")) and "image" not in model:
        supports_minimal = model.startswith((
            "gemini-3-flash", "gemini-3.1-flash-lite", "gemini-3.5-flash-lite",
            "gemini-3.6-flash", "gemini-robotics-er-2",
        ))
        lowest_level = "minimal" if supports_minimal else "low"
        config["thinking_level"] = "high" if thinking else lowest_level
    elif model in ("gemini-flash-latest", "gemini-flash-lite-latest", "gemini-pro-latest"):
        settings["reasoning_effort"] = "high" if thinking else "minimal"
    else:
        return {}
    return settings


def _sanitize_messages_for_gemini(messages, model_name, api_url=""):
    """规范化通过 Vercel / OpenRouter 等第三方网关发送的 Gemini 历史。

    处理三类 Gemini/Vertex 严格约束（OpenAI 容忍但 Gemini 会报 400）：

    1. assistant 消息携带 tool_calls 时不能同时携带 content。

    2. **单轮内的并行 tool_calls 必须拆分为顺序的「单调用→单响应」回合**（关键）。
       Gemini/Vertex 经网关转换时按 function 名匹配 functionCall / functionResponse，
       一个 model 回合里出现多个（尤其同名，如 3 个 search_tags）functionCall 时，
       会与 functionResponse 数量错配，报：
       "Please ensure that the number of function response parts is equal to the
       number of function call parts of the function call turn."（HTTP 400）。
       这里把 `assistant[call1,call2,call3] + tool(r1)+tool(r2)+tool(r3)` 重写为
       `assistant[call1]+tool(r1) / assistant[call2]+tool(r2) / assistant[call3]+tool(r3)`，
       每个回合只含 1 个 functionCall + 1 个 functionResponse。工具仍是并行执行的，
       这里只调整发送给 API 的历史结构，不影响执行性能与模型语义。

    3. function call turn 之后紧跟的独立 user 文本（如轮次进度提醒）会破坏配对，
       折叠进上一条 tool 消息的 content，保持响应回合纯净。

    返回的是消息的浅拷贝，不会修改调用方持有的原始 messages 列表。
    只有 model_name 明确匹配 Gemini 时才做协议重写；模型名缺失、未知或
    属于其他模型时均原样传递。
    """
    if is_google_ai_studio(api_url):
        return _google_tool_history(messages)
    if not _is_gemini_model(model_name):
        return list(messages)

    # Pass 1：移除 assistant+tool_calls 的 content；折叠 tool 后的 user 文本
    sanitized = []
    for m in messages:
        mc = dict(m)
        if mc.get("role") == "assistant" and mc.get("tool_calls"):
            mc.pop("content", None)
        if (mc.get("role") == "user"
                and isinstance(mc.get("content"), str)
                and sanitized and sanitized[-1].get("role") == "tool"):
            prev = sanitized[-1]
            prev_content = prev.get("content") or ""
            prev["content"] = (prev_content + "\n\n" + mc["content"]) if prev_content else mc["content"]
            continue
        sanitized.append(mc)

    # Pass 2：将并行 tool_calls 拆分为顺序的单调用回合
    result = []
    i = 0
    n = len(sanitized)
    while i < n:
        m = sanitized[i]
        tool_calls = m.get("tool_calls") if m.get("role") == "assistant" else None
        if tool_calls and len(tool_calls) > 1:
            # 收集紧随其后的 tool 响应，按 tool_call_id 建立映射
            j = i + 1
            resp_by_id = {}
            while j < n and sanitized[j].get("role") == "tool":
                resp_by_id[sanitized[j].get("tool_call_id")] = sanitized[j]
                j += 1
            # 为每个 call 生成「单调用 assistant + 其响应」一对
            for call_index, tc in enumerate(tool_calls):
                single = dict(m)
                single["tool_calls"] = [tc]
                single.pop("content", None)
                # 原 assistant 只有一次思考。拆分为多个合成回合时，
                # 不能让浅拷贝把同一份 reasoning 重复写入历史。
                if call_index > 0:
                    for field in ("reasoning_details", "reasoning_content", "reasoning"):
                        single.pop(field, None)
                result.append(single)
                resp = resp_by_id.get(tc.get("id"))
                if resp is not None:
                    result.append(resp)
                else:
                    # 理论上不会发生：缺失响应时补占位，确保 1:1 配对
                    result.append({"role": "tool", "tool_call_id": tc.get("id"),
                                   "content": "{}"})
            i = j  # 跳过已消费的 tool 响应
        else:
            result.append(m)
            i += 1
    return result


def _google_tool_history(messages):
    history = list(messages)
    for index, message in enumerate(messages):
        calls = message.get("tool_calls") if message.get("role") == "assistant" else None
        if not calls:
            continue
        assistant = {key: value for key, value in message.items()
                     if key not in ("reasoning_details", "reasoning_content", "reasoning")}
        if not assistant.get("content"):
            assistant.pop("content", None)
        history[index] = assistant
        end = index + 1
        while end < len(messages) and messages[end].get("role") == "tool":
            end += 1
        replies = {reply["tool_call_id"]: reply for reply in messages[index + 1:end]}
        ids = [call["id"] for call in calls]
        # Agent 可能把跳过的结果附在批次末尾。按调用顺序回传完整批次。
        if len(ids) == len(replies) == end - index - 1 and replies.keys() == set(ids):
            history[index + 1:end] = [replies[call_id] for call_id in ids]
    return history


def google_tool_delta_key(index, call_id, keys_by_index, keys_by_id):
    indexed_key = keys_by_index.get(index)
    id_key = keys_by_id.get(call_id)
    if indexed_key is not None and id_key is not None and indexed_key != id_key:
        raise ValueError("Gemini 工具调用的 index 与 ID 不匹配")
    key = indexed_key if indexed_key is not None else id_key
    if key is None:
        key = index if index is not None else call_id
    if key is None or key == "":
        raise ValueError("Gemini 工具调用分片缺少 index 和 ID")
    if index is not None:
        keys_by_index[index] = key
    if call_id:
        keys_by_id[call_id] = key
    return key


def normalize_google_tool_finish(message, finish_reason):
    calls = getattr(message, "tool_calls", None)
    if not calls:
        return finish_reason
    if finish_reason not in ("stop", "tool_calls"):
        raise ValueError("Gemini 工具调用未正常结束")
    seen = set()
    for call in calls:
        if not call.id or not call.function.name or call.id in seen:
            raise ValueError("Gemini 工具调用需要函数名和唯一 ID")
        seen.add(call.id)
        try:
            args = json.loads(call.function.arguments)
        except (TypeError, ValueError) as error:
            raise ValueError("Gemini 工具调用参数不是完整的 JSON") from error
        if not isinstance(args, dict):
            raise ValueError("Gemini 工具调用参数必须是 JSON 对象")
    return "tool_calls"


def _serialize_tool_calls(tool_calls):
    """序列化 tool_calls，并保留网关附加的 thought signature 等字段。"""
    if not tool_calls:
        return []
    result = []
    for tc in tool_calls:
        if hasattr(tc, "model_dump"):
            item = tc.model_dump(exclude_none=True)
        else:
            item = {
                "id": tc.id,
                "type": tc.type,
                "function": {
                    "name": tc.function.name,
                    "arguments": tc.function.arguments,
                },
            }
            for key, value in vars(tc).items():
                if key not in ("index", "id", "type", "function") and value is not None:
                    item[key] = _plain_data(value)
            for key, value in vars(tc.function).items():
                if key not in ("name", "arguments") and value is not None:
                    item["function"][key] = _plain_data(value)
        item.pop("index", None)
        result.append(_plain_data(item))
    return result


def _plain_data(value):
    """Convert SDK response models into request-safe plain Python data."""
    if hasattr(value, "model_dump"):
        return value.model_dump(exclude_none=True)
    if isinstance(value, dict):
        return {key: _plain_data(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain_data(item) for item in value]
    if hasattr(value, "__dict__"):
        return {
            key: _plain_data(item)
            for key, item in vars(value).items()
            if item is not None
        }
    return value


def _reasoning_text_from_details(details):
    """Extract displayable text without changing reasoning_details replay data."""
    parts = []
    for item in _plain_data(details) or []:
        if not isinstance(item, dict):
            continue
        text = item.get("text") or item.get("summary")
        if text:
            parts.append(str(text))
    return "".join(parts)


def _message_text_from_content_or_reasoning(message, *, allow_reasoning=True):
    """Return visible content, falling back to provider reasoning fields.

    Some OpenAI-compatible gateways return HTTP 200 with empty ``content`` while
    placing the short final payload in ``reasoning``/``reasoning_content``.
    Query rewrite expects machine-readable JSON, so it is safe to try these
    provider fields before treating the response as empty.
    """
    content = getattr(message, "content", None)
    if content and str(content).strip():
        return str(content), "content"
    if not allow_reasoning:
        return "", "empty"
    for attr in ("reasoning", "reasoning_content"):
        value = getattr(message, attr, None)
        if value and str(value).strip():
            return str(value), attr
    return "", "empty"


def _assistant_tool_message(content, tool_calls, source_message=None):
    """Build assistant history with one canonical provider reasoning field.

    DeepSeek requires ``reasoning_content`` on tool-call turns. OpenRouter and
    other compatible gateways may instead return ``reasoning`` or structured
    ``reasoning_details`` (including encrypted/signature-bearing blocks).

    Some gateways expose the same reasoning through two or three aliases at
    once. Replaying all aliases duplicates the same chain in the next request,
    so prefer the lossless structured representation and send exactly one.
    """
    message = {"role": "assistant", "content": content, "tool_calls": tool_calls}
    for field in ("reasoning_details", "reasoning_content", "reasoning"):
        value = getattr(source_message, field, None)
        if value is not None and (not isinstance(value, str) or value.strip()):
            message[field] = _plain_data(value)
            break
    return message


def _usage_summary(usage):
    if not usage:
        return "usage=n/a"
    prompt_tokens = getattr(usage, "prompt_tokens", "?")
    completion_tokens = getattr(usage, "completion_tokens", "?")
    total_tokens = getattr(usage, "total_tokens", "?")
    return f"usage={prompt_tokens}+{completion_tokens}={total_tokens}"


def build_stream_message(content, tool_calls, reasoning_content, reasoning,
                         reasoning_details):
    """Construct the lightweight message namespace used by stream aggregation."""
    return SimpleNamespace(
        content=content,
        tool_calls=tool_calls or None,
        reasoning_content=reasoning_content or None,
        reasoning=reasoning or None,
        reasoning_details=reasoning_details or None,
    )
