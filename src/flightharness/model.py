"""Model layer: one small interface, a Claude adapter, and a scripted model for tests and the demo."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol

from langchain_core.messages import AIMessage, BaseMessage


class TransientModelError(RuntimeError):
    """Safe to retry: rate limits, timeouts, connection and server errors."""


class ModelClient(Protocol):
    def invoke(self, system: str, messages: list[BaseMessage], tools: list[dict[str, Any]]) -> AIMessage: ...


class ClaudeModel:
    def __init__(self, model: str, max_tokens: int):
        from langchain_anthropic import ChatAnthropic
        # The harness owns retries, so the client's are off.
        self.llm = ChatAnthropic(model=model, max_tokens=max_tokens, timeout=60, max_retries=0)

    def invoke(self, system: str, messages: list[BaseMessage], tools: list[dict[str, Any]]) -> AIMessage:
        import anthropic
        try:
            return self.llm.bind_tools(tools).invoke([("system", system), *messages])
        except (anthropic.APIConnectionError, anthropic.RateLimitError, anthropic.InternalServerError) as e:
            raise TransientModelError(type(e).__name__) from e


Step = AIMessage | Exception | Callable[[list[BaseMessage]], AIMessage]


class ScriptedModel:
    """Plays back a fixed script. A step may be a function of the messages, to pick up generated IDs."""

    def __init__(self, script: list[Step]):
        self.script = list(script)
        self.calls: list[dict[str, Any]] = []

    def invoke(self, system: str, messages: list[BaseMessage], tools: list[dict[str, Any]]) -> AIMessage:
        self.calls.append({"system": system, "messages": list(messages), "tools": [t["name"] for t in tools]})
        if not self.script:
            raise AssertionError("ScriptedModel ran out of steps")
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step(messages) if callable(step) else step


_counter = 0


def use(*calls: tuple[str, dict[str, Any]], tokens: tuple[int, int] = (100, 20)) -> AIMessage:
    global _counter
    tool_calls = []
    for name, args in calls:
        _counter += 1
        tool_calls.append({"id": f"call_{_counter}", "name": name, "args": args, "type": "tool_call"})
    return AIMessage(content="", tool_calls=tool_calls, usage_metadata={
        "input_tokens": tokens[0], "output_tokens": tokens[1], "total_tokens": sum(tokens)})


def say(text: str, tokens: tuple[int, int] = (100, 20)) -> AIMessage:
    return AIMessage(content=text, usage_metadata={
        "input_tokens": tokens[0], "output_tokens": tokens[1], "total_tokens": sum(tokens)})
