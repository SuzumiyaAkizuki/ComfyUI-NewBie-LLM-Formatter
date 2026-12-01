"""Canvas conversations are explicit turns, separate from Formatter diff caching.

Only accepted turns live in the job manager's memory. Tool traces are transient;
the current canvas is attached afresh on every turn, never reconstructed from history.
"""
from copy import deepcopy
import json
from threading import Lock

from prompt_agent.agent_core import PromptAgent
from prompt_agent.execution_context import check_interrupted


CANVAS_RULES = """\n[CANVAS_CONVERSATION_RULES]
这是同一作品的连续对话。本轮要求是新消息，不是上一轮输入的替换文本。
本轮 CURRENT_CANVAS_DATA 是当前作品的事实基准，优先于历史中的旧布局。
保留用户手动修订；默认只修改本轮要求涉及的部分，不无故恢复或重做其他内容。
空画板按要求创建，有内容时按要求修改；只有用户明确要求时才重新构图。
必须使用 Layout，保持当前画布宽高；用原始 abs/xyxy 草稿调用 compile_moss_prompt。
"""


def canvas_input(state, request, locked=False):
    from prompt_agent.layout_tasks import state_draft
    draft = state_draft(state, allow_empty_captions=True, allow_incomplete=not locked)
    text = ("必须使用Layout模式，禁止使用caption模式。\n"
            f"当前画布宽度：{state['width']} px；高度：{state['height']} px。\n\n"
            + request + CANVAS_RULES)
    if locked:
        text += "\n本轮仅润色描述：禁止修改宽高、元素数量/顺序、label、bbox 和可见 text。\n"
    text += "\n[CURRENT_CANVAS_DATA]\n" + json.dumps(draft, ensure_ascii=False)
    return text, draft


class LayoutConversationAgent(PromptAgent):
    def _format_tool_directive(self):
        cached = getattr(self, "_layout_format_cache", None)
        if not cached:
            return super()._format_tool_directive()
        return ("\n\n## 格式规范复用\n"
                f"当前已缓存 art_profile={cached['art_profile']} 的 MOSS 规范，完整内容见系统消息。"
                "本轮沿用该艺术规范时直接使用，不调用 get_moss_image_format；"
                "只有本轮需求切换艺术规范时才调用该工具，并传入新的 art_profile。"
                "Danbooru 标签仍按未覆盖的视觉维度检索。")

    def _execute_tool(self, name, args):
        if name != "get_moss_image_format":
            return super()._execute_tool(name, args)
        check_interrupted(self)
        profile = args.get("art_profile")
        if profile is None:
            profile = "illustration"
        with self.__dict__.setdefault("_layout_format_lock", Lock()):
            check_interrupted(self)
            cached = getattr(self, "_layout_format_cache", None)
            if cached and cached["art_profile"] == profile:
                return cached["spec"]
            result = super()._execute_tool(name, args)
            if profile in ("illustration", "graphic_design") and isinstance(result, str) and result.strip():
                self._layout_format_cache = {"art_profile": profile, "spec": result}
            return result

    def _store_baseline(self, *args, **kwargs):
        # Layout sessions never read/write the ordinary Formatter's diff baseline.
        pass

    def _build_cold_run(self, user_text, image):
        messages, rounds, provided = super()._build_cold_run(user_text, image)
        cached = getattr(self, "_layout_format_cache", None)
        if cached:
            messages[0]["content"] += ("\n\n## 当前画板缓存的 MOSS 规范\n"
                f"art_profile={cached['art_profile']}\n" + cached["spec"])
        messages[-1:-1] = deepcopy(self._layout_history)
        return messages, rounds, provided

    def _conversation_text(self, text):
        if not self._layout_history:
            return text
        return (text + "\n[PREVIOUS_CREATIVE_TURNS]\n"
                + json.dumps(self._layout_history, ensure_ascii=False)
                + "\n以上仅为创作历史，当前作品以本轮 CURRENT_CANVAS_DATA 为准。")

    def _assemble_low_output(self, tags, translations, user_text, user_tags, image):
        return super()._assemble_low_output(tags, translations,
            self._conversation_text(user_text), user_tags, image)

    def _fallback_normal(self, user_text, image):
        return super()._fallback_normal(self._conversation_text(user_text), image)
