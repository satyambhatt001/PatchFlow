"""LLM providers. Responses are normalized to plain dicts:

    {"stop_reason": "tool_use" | "end_turn" | ...,
     "content": [{"type": "text", "text": ...} | {"type": "tool_use", "id", "name", "input"}]}
"""
from __future__ import annotations

from typing import Any, Protocol

from .config import settings


class LLM(Protocol):
    def chat(self, system: str, messages: list[dict], tools: list[dict]) -> dict: ...


class AnthropicLLM:
    def __init__(self, api_key: str | None = None, model: str | None = None):
        import anthropic

        key = api_key or settings.anthropic_api_key
        if not key:
            raise RuntimeError("Set SELFHEAL_ANTHROPIC_API_KEY to use the fix agent")
        self.client = anthropic.Anthropic(api_key=key)
        self.model = model or settings.model

    def chat(self, system, messages, tools):
        resp = self.client.messages.create(
            model=self.model, max_tokens=8000, system=system, messages=messages, tools=tools,
        )
        content: list[dict[str, Any]] = []
        for b in resp.content:
            if b.type == "text":
                content.append({"type": "text", "text": b.text})
            elif b.type == "tool_use":
                content.append({"type": "tool_use", "id": b.id, "name": b.name, "input": b.input})
        return {"stop_reason": resp.stop_reason, "content": content,
                "usage": {"input": resp.usage.input_tokens, "output": resp.usage.output_tokens}}


class ScriptedLLM:
    """Replays a fixed list of tool calls. Used by tests and the offline demo."""

    def __init__(self, steps: list[dict]):
        self.steps = list(steps)
        self.calls = 0

    def chat(self, system, messages, tools):
        if not self.steps:
            return {"stop_reason": "end_turn", "content": [{"type": "text", "text": "done"}]}
        step = self.steps.pop(0)
        self.calls += 1
        return {"stop_reason": "tool_use", "content": [
            *([{"type": "text", "text": step["say"]}] if step.get("say") else []),
            {"type": "tool_use", "id": f"call_{self.calls}", "name": step["tool"], "input": step["input"]},
        ]}


def default_llm() -> LLM:
    return AnthropicLLM()
