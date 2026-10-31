"""Bounded transport-timeout retries shared by both Agent entry points."""
from contextvars import ContextVar
from functools import wraps
import sys
import time

import httpx

from prompt_agent.execution_context import check_interrupted


RETRY_DELAYS = (1, 2, 4)
_agent = ContextVar("tool_retry_agent", default=None)


class ToolTimeoutExhausted(TimeoutError):
    """The backend has exhausted this tool call's timeout retry budget."""


def raise_if_agent_timeout(error):
    if isinstance(error, ToolTimeoutExhausted) and _agent.get() is not None:
        raise error


def tool_context(function):
    @wraps(function)
    def wrapped(agent, *args, **kwargs):
        token = _agent.set(agent)
        try:
            return function(agent, *args, **kwargs)
        finally:
            _agent.reset(token)
    return wrapped


def check_tool_interrupted():
    agent = _agent.get()
    if agent is not None:
        check_interrupted(agent)


def _wait(delay):
    agent = _agent.get()
    event = getattr(agent, "_cancel_event", None) if agent is not None else None
    if event is not None:
        event.wait(delay)
    elif agent is None:
        time.sleep(delay)
    else:
        deadline = time.monotonic() + delay
        while time.monotonic() < deadline:
            check_tool_interrupted()
            time.sleep(min(.1, max(0, deadline - time.monotonic())))
    check_tool_interrupted()


def retry_tool_timeout(call, name):
    for attempt in range(len(RETRY_DELAYS) + 1):
        check_tool_interrupted()
        try:
            result = call()
            check_tool_interrupted()
            return result
        except (httpx.TimeoutException, TimeoutError, httpx.HTTPStatusError) as error:
            if isinstance(error, httpx.HTTPStatusError) and error.response.status_code not in (408, 504):
                raise
            check_tool_interrupted()
            if attempt == len(RETRY_DELAYS):
                raise ToolTimeoutExhausted(f"{name} 调用超时，后端已重试 3 次仍未恢复") from None
            delay = RETRY_DELAYS[attempt]
            summary = f"{name} 调用超时，{delay} 秒后重试（{attempt + 1}/{len(RETRY_DELAYS)}）"
            print(f"[tools] {summary}", file=sys.stderr)
            agent = _agent.get()
            if agent is not None:
                agent._trace("retry", status="running", title="工具超时重试", summary=summary,
                    details={"tool": name, "retry": attempt + 1,
                             "max_retries": len(RETRY_DELAYS), "delay_seconds": delay})
            _wait(delay)
