"""
prompt_agent/tools.py
----------------------
search_tags / get_related_tags 工具实现，通过 MCP Streamable HTTP 协议
调用 DanbooruSearch MCP 服务。

MCP 服务地址：https://sakizuki-danboorusearch.hf.space/mcp/mcp
协议：Streamable HTTP（POST JSON-RPC，响应兼容 JSON / SSE）

依赖：
  pip install httpx httpx-sse

工具定义（TOOLS）在模块加载时通过 load_tools_from_mcp() 从 MCP 服务端动态拉取，
与服务端 tools/list 响应保持一致，无需本地维护描述文本。
拉取失败时回退到内置的 FALLBACK_TOOLS，保证服务可用性。

search_tags 使用 search_mode 预设策略（v2 API）：
  "full_scene"       — 完整场景→提示词
  "concept_explore"  — 模糊概念探索，宽召回
  "subject_describe" — 描述主体以匹配标签
  "precise_lookup"   — 精确查找/拼写纠错

HF Space 冷启动约 30~60 秒，_call_mcp 设置 timeout=90。
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
import httpx
from httpx_sse import EventSource
from prompt_agent.tool_retry import retry_tool_timeout, check_tool_interrupted, raise_if_agent_timeout
from prompt_agent.execution_context import AgentCancelled

_MCP_URL_HF = "https://sakizuki-danboorusearch.hf.space/mcp/mcp"
_MCP_URL_MS = "https://sakizuki-danboorusearchonline.ms.show/mcp/mcp"
_TIMEOUT = 90

# 最近一次实际服务的 MCP 端点（仅供 get_active_endpoint / 健康展示）。
# 调用顺序固定 HF 优先、MS 兜底（见 _rpc），不再用它作粘性首选。
_active_url: str = _MCP_URL_HF

# 保护 _active_url 并发写入
_lock = threading.Lock()


def get_active_endpoint() -> str:
    """返回当前活跃的 MCP 端点标识 ('hf' / 'ms')。"""
    return "ms" if _active_url == _MCP_URL_MS else "hf"

# 回退用的工具定义，仅在 tools/list 拉取失败时使用
_FALLBACK_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "search_tags",
            "description": (
                "Search Danbooru tags using natural language and return a ready-to-use prompt. "
                "Chinese recommended. Use search_mode to pick the preset strategy that matches your intent: "
                "'full_scene' for complete scene → prompt (e.g. descriptions of a character in an environment), "
                "'concept_explore' for vague concept exploration with broad recall (e.g. 'cyberpunk clothing', 'bunny ears'), "
                "'subject_describe' for describing a specific subject to find matching tags (e.g. 'blue-haired pilot from EVA'), "
                "'precise_lookup' for precise lookup or spell fix (e.g. 'serafuku', 'thighhigh'). "
                "Use category to filter results by tag type (all/general/copyright/character)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query":       {"type": "string", "description": "Natural language description (Chinese recommended)."},
                    "search_mode": {"type": "string", "description": "Preset strategy: 'full_scene' (scene→prompt), 'concept_explore' (broad recall), 'subject_describe' (subject matching), 'precise_lookup' (spell fix). Default 'full_scene'."},
                    "category":    {"type": "string", "description": "Filter results to a tag category. 'all' (default), 'general' (visual attributes/clothing/pose), 'copyright' (anime/game titles), 'character' (named characters)."},
                    "show_nsfw":   {"type": "boolean", "description": "Include NSFW tags (default True)."},
                    "include_wiki":{"type": "boolean", "description": "Append wiki description per tag (default False). Use for disambiguation or explaining tags."},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_related_tags",
            "description": (
                "Co-occurrence-based tag recommendations via NPMI scoring. Call after search_tags "
                "to discover complementary tags (accessories, character features, scene atmosphere). "
                "Multi-tag input returns intersection recommendations."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tags":         {"type": "array", "items": {"type": "string"}, "description": "Danbooru tag names to base recommendations on."},
                    "limit":        {"type": "integer", "description": "Max recommendations returned."},
                    "show_nsfw":    {"type": "boolean", "description": "Include NSFW tags."},
                    "include_wiki": {"type": "boolean", "description": "Append wiki description per tag (default False). Use for disambiguation or explaining tags."},
                },
                "required": ["tags"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_artist_recommendations",
            "description": (
                "Recommend artists who are skilled at drawing the given tags, based on NPMI co-occurrence data. "
                "Given a list of Danbooru tags (e.g. character names, clothing, styles), this tool returns "
                "artists whose works frequently co-occur with those tags on Danbooru, ranked by aggregated NPMI score."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tags":      {"type": "array", "items": {"type": "string"}, "description": "Danbooru tag names to base artist recommendations on."},
                    "limit":     {"type": "integer", "description": "Max artists returned. Default 30."},
                    "min_cooc":  {"type": "integer", "description": "Minimum co-occurrence count per (tag, artist) pair. Default 3."},
                    "show_nsfw": {"type": "boolean", "description": "Include NSFW artist data. Default True."},
                },
                "required": ["tags"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_artist_profile",
            "description": (
                "Look up one specific Danbooru artist in the artist co-occurrence database and return "
                "the artist's common co-occurring tags as style references. Use when the user names a "
                "specific artist or asks what an artist often draws. This is artist database lookup, "
                "not general visual tag search."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "artist_name": {"type": "string", "description": "Artist name or Danbooru artist tag. Spaces, case differences, and underscores are accepted."},
                    "top_n":      {"type": "integer", "description": "Maximum number of common tags returned. Default 20."},
                    "show_nsfw":  {"type": "boolean", "description": "Include NSFW common tags. Default True."},
                },
                "required": ["artist_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_anima_format",
            "description": "返回 Anima 文生图模型的 Hybrid 混合提示词格式规范。当用户提到 Anima 提示词/Anima 格式/Anima Prompt/Anima 模型等关键词时，应在搜索标签完成、最终输出前调用此工具，以获取完整的提示词组装规范。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_newbie_format",
            "description": "返回 NewBie 文生图模型的 XML 格式提示词规范。当用户提到 NewBie 提示词/NewBie 格式/NewBie Prompt/NewBie 模型等关键词时，应在搜索标签完成、最终输出前调用此工具，以获取完整的 XML 格式组装规范。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
]


_FALLBACK_TOOLS.extend([
    {"type": "function", "function": {
        "name": "get_moss_image_format",
        "description": "获取 MOSS-Image caption / Layout 草稿规范。海报、封面和平面设计传 graphic_design；插画传 illustration。省略参数沿用插画规范。艺术规范不改变 Danbooru 标签检索要求。",
        "parameters": {"type": "object", "properties": {
            "art_profile": {"type": "string", "enum": ["illustration", "graphic_design"],
                            "description": "按作品用途选择艺术规范，独立于 caption / Layout 结构。"},
        }, "required": []},
    }},
    {"type": "function", "function": {
        "name": "compile_moss_prompt",
        "description": "提交最终 MOSS 草稿及中文说明。Layout 使用像素 abs/xyxy 坐标。text_out 按系统要求提供中文说明与翻译，修订时重点说明本轮变动。编译成功即交付，不再请求模型复述结果；失败时修正后重试。",
        "parameters": {"type": "object", "properties": {
            "draft": {"type": "object"},
            "text_out": {"type": "string", "minLength": 1,
                         "description": "按本轮要求提供中文说明与翻译；修订时重点说明本轮变动。"},
        }, "required": ["draft", "text_out"]},
    }},
    {"type": "function", "function": {
        "name": "convert_moss_bbox",
        "description": "单独转换像素 xyxy 框；不要将结果放回待编译草稿以免重复转换。",
        "parameters": {"type": "object", "properties": {
            "bbox": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4},
            "width": {"type": "integer", "minimum": 16, "multipleOf": 16},
            "height": {"type": "integer", "minimum": 16, "multipleOf": 16},
        }, "required": ["bbox", "width", "height"]},
    }},
])


_HEADERS_BASE = {
    "User-Agent":   "Mozilla/5.0",
    "Content-Type": "application/json",
    "Accept":       "application/json, text/event-stream",
}


class _MCPAccessError(RuntimeError):
    """An access rejection that must not trigger retries or endpoint failover."""


def _access_error(url: str, status: int, *, modelscope_gateway: bool = False):
    endpoint = "ModelScope" if url == _MCP_URL_MS else "HF"
    if modelscope_gateway:
        return _MCPAccessError(
            f"{endpoint} MCP HTTP {status}（Code 10010101007）："
            "ModelScope 网关拒绝了请求头。请确认 User-Agent 未被代理改写为 Python/curl 标识或空值，"
            "且未携带 Authorization；公开接入使用 ms.show 地址。"
            "这是访问配置错误，不按网络抖动重试，也不自动切换端点。"
        )
    return _MCPAccessError(
        f"{endpoint} MCP HTTP {status}：访问被拒绝，请检查端点权限与请求头配置；"
        "不自动重试或切换端点。"
    )


def _raise_for_mcp_status(resp: httpx.Response, url: str):
    if resp.status_code in (401, 403):
        try:
            resp.read()
            body = resp.json()
        except (ValueError, httpx.HTTPError):
            body = {}
        gateway = isinstance(body, dict) and str(body.get("Code")) == "10010101007"
        raise _access_error(url, resp.status_code, modelscope_gateway=gateway)
    resp.raise_for_status()


def _close_session(client: httpx.Client, url: str, session_id: str):
    # 关闭失败不能覆盖调用结果，也不能触发重复执行工具。
    try:
        client.delete(url, headers={**_HEADERS_BASE, "mcp-session-id": session_id}, timeout=5)
    except httpx.HTTPError:
        pass


def _new_session_id(client: httpx.Client, url: str) -> str:
    """初始化并通知会话就绪；复用 client 以减少跨副本路由风险。"""
    payload = {
        "jsonrpc": "2.0",
        "id":      0,
        "method":  "initialize",
        "params":  {
            "protocolVersion": "2024-11-05",
            "clientInfo":      {"name": "prompt-agent", "version": "1.0"},
            "capabilities":    {},
        },
    }
    with client.stream("POST", url, json=payload, headers=_HEADERS_BASE) as resp:
        _raise_for_mcp_status(resp, url)
        _check_rpc_response(_parse_response(resp, payload["id"]), url, "initialize")
        session_id = resp.headers.get("mcp-session-id")
    if not session_id:
        raise RuntimeError("MCP initialize 响应中没有 mcp-session-id header")
    try:
        check_tool_interrupted()
        initialized = client.post(
            url,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers={**_HEADERS_BASE, "mcp-session-id": session_id},
        )
        _raise_for_mcp_status(initialized, url)
    except Exception:
        _close_session(client, url, session_id)
        raise
    return session_id


def _parse_response(resp: httpx.Response, req_id: int) -> dict:
    if "text/event-stream" not in resp.headers.get("content-type", "").lower():
        resp.read()
        return resp.json()

    for event in EventSource(resp).iter_sse():
        check_tool_interrupted()
        if not event.data.strip():
            continue
        message = event.json()
        if not isinstance(message, dict) or "method" in message:
            continue
        if message.get("id") == req_id and ("result" in message or "error" in message):
            return message
        # Some gateways return an error envelope without a JSON-RPC ID.
        if message.get("id") is None and (
                "error" in message or (message.get("Success") is False and "Code" in message)):
            return message
    raise RuntimeError("MCP SSE 流结束时未收到本次请求的响应")


def _rpc(method: str, params: dict, req_id: int = 1) -> dict:
    if method == "tools/call":
        return retry_tool_timeout(lambda: _rpc_once(method, params, req_id), params.get("name", "MCP"))
    return _rpc_once(method, params, req_id)


class _MCPFailoverError(RuntimeError):
    """Both endpoints failed; the single ModelScope fallback is exhausted."""


def _error_messages(result):
    if not isinstance(result, dict):
        return []
    messages = []
    if result.get("Success") is False and "Code" in result:
        messages.append(str(result["Code"]))
    if "error" in result:
        messages.append(str(result["error"]))
    for block in result.get("content", []):
        if block.get("type") != "text":
            continue
        value = block.get("text", "")
        if result.get("isError"):
            messages.append(value)
        else:
            try:
                payload = json.loads(value)
            except (ValueError, TypeError):
                continue
            if isinstance(payload, dict):
                if "error" in payload:
                    messages.append(str(payload["error"]))
                if payload.get("Success") is False and "Code" in payload:
                    messages.append(str(payload["Code"]))
    return messages


def _reported_network_error(result):
    pattern = (r"\b(?:408|500|502|503|504|520|521|522|523|524)\b|"
               r"timed?\s*out|timeout|connection|disconnect|network|"
               r"remoteprotocolerror|server disconnected|name resolution|"
               r"连接|超时|网络|断开")
    return next((message for message in _error_messages(result) if re.search(pattern, message, re.I)), None)


def _check_rpc_response(rpc_resp: dict, url: str, method: str) -> dict:
    result = rpc_resp.get("result", {})
    for message in _error_messages(rpc_resp) + _error_messages(result):
        if "10010101007" in message:
            raise _access_error(url, 403, modelscope_gateway=True)
        if re.search(r"\b403\b|\bforbidden\b", message, re.I):
            raise _access_error(url, 403)
        if re.search(r"\b401\b|\bunauthorized\b", message, re.I):
            raise _access_error(url, 401)
    reported = _reported_network_error(rpc_resp) or _reported_network_error(result)
    if reported:
        raise RuntimeError(reported)
    if "error" in rpc_resp:
        raise RuntimeError(rpc_resp["error"].get("message", f"{method} 返回错误"))
    return result


def _rpc_on_endpoint(url: str, method: str, params: dict, req_id: int = 1,
                     timeout: float = _TIMEOUT) -> dict:
    # ModelScope 公开网关拒绝 Python 默认 UA 和 Authorization；MCP 不复用 LLM 凭据。
    with httpx.Client(timeout=timeout, headers=_HEADERS_BASE, auth=None) as client:
        session_id = _new_session_id(client, url)
        try:
            check_tool_interrupted()
            with client.stream(
                "POST", url,
                json={"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
                headers={**_HEADERS_BASE, "mcp-session-id": session_id},
            ) as resp:
                _raise_for_mcp_status(resp, url)
                return _check_rpc_response(_parse_response(resp, req_id), url, method)
        finally:
            _close_session(client, url, session_id)


def _rpc_once(method: str, params: dict, req_id: int = 1) -> dict:
    """HF 优先、MS 兜底；访问拒绝立即终止，_active_url 只用于展示。"""
    global _active_url

    last_error = None
    for url in (_MCP_URL_HF, _MCP_URL_MS):
        check_tool_interrupted()
        try:
            result = _rpc_on_endpoint(url, method, params, req_id)

            if url == _MCP_URL_MS:
                print("[tools] HF 端点本次失败，已回退 MS", file=sys.stderr)
            with _lock:
                _active_url = url  # 记录本次实际服务端点（供健康展示）
            return result

        except (AgentCancelled, _MCPAccessError):
            raise
        except Exception as e:
            check_tool_interrupted()
            if isinstance(e, httpx.HTTPStatusError) and e.response.status_code in (401, 403):
                _raise_for_mcp_status(e.response, url)
            if url == _MCP_URL_MS:
                def summary(error):
                    status = getattr(getattr(error, "response", None), "status_code", None)
                    return type(error).__name__ + (f" (HTTP {status})" if status else "")
                raise _MCPFailoverError(
                    f"HF: {summary(last_error)}; ModelScope: {summary(e)}; endpoint fallback exhausted"
                ) from e
            last_error = e
            continue

    raise last_error


def _probe(url: str, timeout: float = 20) -> dict:
    """
    向单个端点执行一次真实 search_tags 检索（query="1girl", search_mode="precise_lookup"），
    验证 MCP 服务和后端数据库均可用。
    返回 {"ok": bool, "latency_ms": int?, "error": str?}。
    """
    t0 = time.monotonic()
    try:
        result = _rpc_on_endpoint(
            url, "tools/call",
            {"name": "search_tags", "arguments": {"query": "1girl", "search_mode": "precise_lookup"}},
            timeout=timeout,
        )
        latency = round((time.monotonic() - t0) * 1000)
        messages = _error_messages(result)
        if result.get("isError") or messages:
            return {"ok": False, "error": messages[0] if messages else "MCP 工具报告错误"}
        return {"ok": True, "latency_ms": latency}

    except httpx.TimeoutException:
        return {"ok": False, "error": "超时，服务可能正在冷启动"}
    except httpx.HTTPStatusError as e:
        return {"ok": False, "error": f"HTTP {e.response.status_code}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def check_mcp_health(timeout: float = 15) -> dict:
    """
    并发检查 HF 和 MS 两个端点的健康状态。
    返回 {"hf": {...}, "ms": {...}, "active": "hf"|"ms"}。
    """
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as pool:
        hf_f = pool.submit(_probe, _MCP_URL_HF, timeout)
        ms_f = pool.submit(_probe, _MCP_URL_MS, timeout)
    return {"hf": hf_f.result(), "ms": ms_f.result(), "active": get_active_endpoint()}


def load_tools_from_mcp() -> list[dict]:
    """
    调用 MCP tools/list，将返回的工具定义转换为 OpenAI function calling 格式。
    拉取失败时打印警告并返回 _FALLBACK_TOOLS。
    """
    try:
        result = _rpc("tools/list", {})
        mcp_tools = result.get("tools", [])
        if not mcp_tools:
            raise RuntimeError("tools/list 返回的工具列表为空")

        converted = []
        for t in mcp_tools:
            converted.append({
                "type": "function",
                "function": {
                    "name":        t["name"],
                    "description": t.get("description", ""),
                    "parameters":  t.get("inputSchema", {"type": "object", "properties": {}}),
                },
            })

        compiler = next(t for t in _FALLBACK_TOOLS if t["function"]["name"] == "compile_moss_prompt")
        converted = [compiler if t["function"]["name"] == "compile_moss_prompt" else t for t in converted]
        if not any(t["function"]["name"] == "compile_moss_prompt" for t in converted):
            converted.append(compiler)

        print(f"[tools] 已加载 {len(converted)} 个工具定义（MOSS 编译使用本地实现）", file=sys.stderr)
        return converted

    except Exception as e:
        print(f"[tools] tools/list 拉取失败，使用回退定义：{e}", file=sys.stderr)
        return _FALLBACK_TOOLS


# 懒加载：首次调用 get_tools() 时从 MCP 拉取工具定义，后续缓存
_TOOLS_CACHE = None

def get_tools():
    """获取工具定义列表（懒加载，首次调用时从 MCP 拉取）。"""
    global _TOOLS_CACHE
    if _TOOLS_CACHE is None:
        _TOOLS_CACHE = load_tools_from_mcp()
    return _TOOLS_CACHE

TOOLS = []  # 兼容旧 import，实际使用请调用 get_tools()


def _call_mcp(tool_name: str, arguments: dict) -> dict:
    """Return parsed MCP content or an error; access rejections are not retried."""
    try:
        result = _rpc("tools/call", {"name": tool_name, "arguments": arguments})
        for block in result.get("content", []):
            if block.get("type") == "text":
                try:
                    return json.loads(block["text"])
                except (ValueError, TypeError):
                    return {"raw": block["text"]}
        return {"error": "MCP 返回内容为空"}
    except AgentCancelled:
        raise
    except (httpx.TimeoutException, TimeoutError) as error:
        raise_if_agent_timeout(error)
        return {"error": "工具调用超时，后端已重试 3 次仍未恢复"}
    except Exception as e:
        check_tool_interrupted()
        return {"error": str(e)}


def execute_search_tags(
    query: str,
    search_mode: str = "full_scene",
    category: str = "all",
    show_nsfw: bool = True,
    include_wiki: bool = False,
) -> str:
    """调用 MCP search_tags，直接透传服务端返回的原始 JSON 字符串。"""
    data = _call_mcp("search_tags", {
        "query":        query,
        "search_mode":  search_mode,
        "category":     category,
        "show_nsfw":    show_nsfw,
        "include_wiki": include_wiki,
    })

    if "error" in data:
        return json.dumps({"error": data["error"]}, ensure_ascii=False)

    return json.dumps(data, ensure_ascii=False, indent=2)


def execute_get_related_tags(
    tags: list[str],
    limit: int = 30,
    show_nsfw: bool = True,
    include_wiki: bool = False,
) -> str:
    """调用 MCP get_related_tags，直接透传服务端返回的原始 JSON 字符串。"""
    if not tags:
        return json.dumps({"error": "tags 列表为空"}, ensure_ascii=False)

    data = _call_mcp("get_related_tags", {
        "tags":         tags,
        "limit":        limit,
        "show_nsfw":    show_nsfw,
        "include_wiki": include_wiki,
    })

    if "error" in data:
        return json.dumps({"error": data["error"]}, ensure_ascii=False)

    return json.dumps(data, ensure_ascii=False, indent=2)


def execute_get_artist_recommendations(
    tags: list[str],
    limit: int = 30,
    min_cooc: int = 3,
    show_nsfw: bool = True,
) -> str:
    """调用 MCP get_artist_recommendations，直接透传服务端返回的原始 JSON 字符串。"""
    if not tags:
        return json.dumps({"error": "tags 列表为空"}, ensure_ascii=False)

    data = _call_mcp("get_artist_recommendations", {
        "tags":      tags,
        "limit":     limit,
        "min_cooc":  min_cooc,
        "show_nsfw": show_nsfw,
    })

    if "error" in data:
        return json.dumps({"error": data["error"]}, ensure_ascii=False)

    return json.dumps(data, ensure_ascii=False, indent=2)


def execute_get_artist_profile(
    artist_name: str,
    top_n: int = 20,
    show_nsfw: bool = True,
) -> str:
    """调用 MCP get_artist_profile，查询单个画师的常见共现标签。"""
    artist_name = str(artist_name or "").strip()
    if not artist_name:
        return json.dumps({"error": "artist_name 为空"}, ensure_ascii=False)

    data = _call_mcp("get_artist_profile", {
        "artist_name": artist_name,
        "top_n":      top_n,
        "show_nsfw":  show_nsfw,
    })

    if "error" in data:
        return json.dumps({"error": data["error"]}, ensure_ascii=False)

    return json.dumps(data, ensure_ascii=False, indent=2)


def execute_get_anima_format() -> str:
    """调用 MCP get_anima_format，获取 Anima 模型的提示词格式规范。"""
    data = _call_mcp("get_anima_format", {})

    if "error" in data:
        return json.dumps({"error": data["error"]}, ensure_ascii=False)

    # MCP 返回的 raw 文本直接透传
    if "raw" in data:
        return data["raw"]
    return json.dumps(data, ensure_ascii=False, indent=2)


def execute_get_newbie_format() -> str:
    """调用 MCP get_newbie_format，获取 NewBie 模型的提示词格式规范。"""
    data = _call_mcp("get_newbie_format", {})

    if "error" in data:
        return json.dumps({"error": data["error"]}, ensure_ascii=False)

    # MCP 返回的 raw 文本直接透传
    if "raw" in data:
        return data["raw"]
    return json.dumps(data, ensure_ascii=False, indent=2)


def execute_moss_tool(name, arguments):
    """本地编译 MOSS 草稿；其他 MOSS 工具继续调用 MCP。"""
    if name not in {"get_moss_image_format", "compile_moss_prompt", "convert_moss_bbox"}:
        raise ValueError(f"Unknown MOSS tool: {name}")
    if name == "compile_moss_prompt":
        from prompt_agent.moss_prompt import compile_prompt
        check_tool_interrupted()
        return compile_prompt(arguments.get("draft"))
    result = _rpc("tools/call", {"name": name, "arguments": arguments})
    blocks = result.get("content", [])
    text = "\n".join(b["text"] for b in blocks if b.get("type") == "text")
    if result.get("isError") or not text.strip():
        raise RuntimeError(f"{name}: {text or 'MCP 返回内容为空'}")
    return text
