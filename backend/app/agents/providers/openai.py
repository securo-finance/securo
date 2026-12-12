from __future__ import annotations

import json
import re
from typing import AsyncIterator, Optional
from urllib.parse import urlparse

import httpx

from app.core.app_version import securo_version
from app.agents.providers.base import (
    ChatChunk,
    ChatMessage,
    LLMAuthError,
    LLMProvider,
    LLMRateLimitError,
    LLMUnavailableError,
    ToolDefinition,
    Usage,
)
from app.agents.providers.dsml import DsmlTextFilter


def normalize_openai_base_url(url: str) -> str:
    """Ensure the URL points to an OpenAI-compatible /v1 root.

    Most local OpenAI-compatible servers (LM Studio, vLLM, Ollama's
    openai endpoint, etc.) live under `/v1/*`. Users typically paste
    just the host — `http://lmstudio:1234` — expecting the client to
    append `/v1`. Without this, requests hit `/chat/completions` and
    silently 404 (LM Studio in particular returns 200 with no body).

    Rules:
      - empty → returned as-is
      - trailing slashes stripped
      - if any path segment looks like a version (`v1`, `v2`, `v1beta`, `beta`,
        `latest`, `api/v3`, etc.), leave the URL alone
      - otherwise, append `/v1`
    """
    if not url:
        return url
    url = url.rstrip("/")
    path_segments = [s for s in (urlparse(url).path or "").split("/") if s]
    for seg in path_segments:
        if (
            re.fullmatch(r"v\d+(?:(?:alpha|beta)\d*)?", seg)
            or seg in {"beta", "latest"}
        ):
            return url
    return url + "/v1"


def _serialize_messages(messages: list[ChatMessage]) -> list[dict]:
    out: list[dict] = []
    for m in messages:
        # Some chat templates (Qwen on vLLM) refuse a system message that is
        # not the first one, so fold the leading system messages into one.
        if m.role == "system" and len(out) == 1 and out[0]["role"] == "system":
            out[0]["content"] = f"{out[0].get('content') or ''}\n\n{m.content or ''}"
            continue
        msg: dict = {"role": m.role}
        if m.images:
            parts: list[dict] = [
                {"type": "image_url", "image_url": {"url": f"data:{img.media_type};base64,{img.data}"}}
                for img in m.images
            ]
            if m.content:
                parts.append({"type": "text", "text": m.content})
            msg["content"] = parts
        elif m.content is not None:
            msg["content"] = m.content
        if m.tool_calls:
            msg["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)},
                    **({"extra_content": {"google": {"thought_signature": tc.thought_signature}}}
                       if tc.thought_signature is not None else {}),
                }
                for tc in m.tool_calls
            ]
        if m.role == "tool":
            if m.tool_call_id:
                msg["tool_call_id"] = m.tool_call_id
        out.append(msg)
    return out


def _serialize_tools(tools: Optional[list[ToolDefinition]]) -> Optional[list[dict]]:
    if not tools:
        return None
    return [
        {
            "type": "function",
            "function": {"name": t.name, "description": t.description, "parameters": t.parameters},
        }
        for t in tools
    ]


def _raise_for_status(status: int, body: str) -> None:
    if status == 401 or status == 403:
        raise LLMAuthError(f"OpenAI auth failed: {body}", status=status)
    if status == 429:
        raise LLMRateLimitError(f"OpenAI rate limit: {body}", status=status)
    if status >= 500:
        raise LLMUnavailableError(f"OpenAI {status}: {body}", status=status)
    if status >= 400:
        raise LLMUnavailableError(f"OpenAI {status}: {body}", status=status)


def _app_user_agent() -> str:
    """Client identity for model backends.

    Backends see the HTTP library name by default (e.g. `python-httpx/0.x`);
    a few of them ask for the real client instead. Identifying as
    `securo/<version>` keeps the logs on their side meaningful.
    """
    version = securo_version()
    return f"securo/{version}" if version else "securo"


_APP_USER_AGENT = _app_user_agent()


def _tool_call_key(
    tc: dict, last_key: Optional[tuple[str, object]]
) -> tuple[str, object]:
    """Which streamed tool call a delta belongs to.

    OpenAI keys every delta by `index`; only the first one of a call carries
    `id` and `name`, so `index` wins when present. Gemini's OpenAI endpoint
    leaves `index` out: there a new `id` opens a new call, and a delta with
    neither continues the call before it. Defaulting a missing index to 0
    glued parallel calls into one (`{"months":12}{}`).
    """
    if tc.get("index") is not None:
        return ("index", int(tc["index"]))
    if tc.get("id"):
        return ("id", tc["id"])
    return last_key or ("index", 0)


class OpenAIProvider(LLMProvider):
    name = "openai"

    def __init__(self, *, api_key: str = "", base_url: str = "https://api.openai.com/v1", model: Optional[str] = None):
        # Normalize at construction so every URL helper sees a `/v1`-rooted base.
        super().__init__(api_key=api_key, base_url=normalize_openai_base_url(base_url), model=model)

    def _headers(self) -> dict[str, str]:
        # Only attach Authorization when we actually have a key. Many local
        # OpenAI-compatible servers (LM Studio, vLLM, Ollama's OpenAI mode)
        # don't require auth — and httpx refuses to send the literal
        # `Bearer ` (with trailing space) as an illegal header value.
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        # Identify the client to model backends; a few OpenAI-compatible
        # endpoints also route on a per-conversation session id.
        h["User-Agent"] = _APP_USER_AGENT
        if self.session_id:
            h["x-opencode-session"] = self.session_id
        return h

    async def chat_stream(
        self,
        messages: list[ChatMessage],
        *,
        model: str,
        tools: Optional[list[ToolDefinition]] = None,
        temperature: float = 0.4,
        max_tokens: Optional[int] = None,
    ) -> AsyncIterator[ChatChunk]:
        url = f"{self.base_url.rstrip('/')}/chat/completions"
        payload: dict = {
            "model": model,
            "messages": _serialize_messages(messages),
            "temperature": temperature,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if tools:
            payload["tools"] = _serialize_tools(tools)
        supports_tools_without_reasoning = (
            urlparse(self.base_url).hostname == "api.openai.com"
            and model in {"gpt-6-luna", "gpt-6-sol"}
        )
        if supports_tools_without_reasoning:
            # Chat Completions supports function calls for these models only with reasoning disabled.
            payload["reasoning_effort"] = "none"
        if max_tokens is not None:
            limit_key = "max_completion_tokens" if supports_tools_without_reasoning else "max_tokens"
            payload[limit_key] = max_tokens

        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=10.0)) as client:
                async with client.stream("POST", url, json=payload, headers=self._headers()) as resp:
                    if resp.status_code >= 400:
                        body = (await resp.aread()).decode("utf-8", errors="replace")
                        _raise_for_status(resp.status_code, body)
                    # Tool calls are collected over the whole stream and
                    # emitted once it ends: a server may split the name
                    # across chunks, so it is only complete at the end.
                    # See `_tool_call_key` for how chunks find their call.
                    calls: dict[tuple[str, object], dict] = {}
                    last_key: Optional[tuple[str, object]] = None
                    finish_reason: Optional[str] = None
                    usage: Optional[Usage] = None
                    # DeepSeek may write its tool calls into the text as DSML
                    # markup; never show it, run the calls it names.
                    text_filter = DsmlTextFilter()
                    async for raw in resp.aiter_lines():
                        if not raw.startswith("data:"):
                            continue
                        chunk_str = raw[5:].strip()
                        if not chunk_str or chunk_str == "[DONE]":
                            continue
                        chunk = json.loads(chunk_str)
                        if chunk.get("usage"):
                            u = chunk["usage"]
                            usage = Usage(
                                input_tokens=int(u.get("prompt_tokens") or 0),
                                output_tokens=int(u.get("completion_tokens") or 0),
                            )
                        for choice in chunk.get("choices", []):
                            delta = choice.get("delta") or {}
                            content = delta.get("content")
                            if isinstance(content, list):
                                content = "".join(
                                    part.get("text") or ""
                                    for part in content
                                    if isinstance(part, dict) and part.get("type") == "text"
                                )
                            if content:
                                visible = text_filter.feed(content)
                                if visible:
                                    yield ChatChunk(type="text_delta", text=visible)
                            for tc in delta.get("tool_calls") or []:
                                last_key = _tool_call_key(tc, last_key)
                                fn = tc.get("function") or {}
                                state = calls.setdefault(last_key, {
                                    "id": None,
                                    "name": "",
                                    "args": "",
                                })
                                # Gemini's OpenAI endpoint puts the opaque signature
                                # beside function, potentially in a later delta.
                                extra = tc.get("extra_content")
                                google = extra.get("google") if isinstance(extra, dict) else None
                                signature = google.get("thought_signature") if isinstance(google, dict) else None
                                if isinstance(signature, str):
                                    state["thought_signature"] = signature
                                if tc.get("id") and not state["id"]:
                                    state["id"] = tc["id"]
                                if fn.get("name"):
                                    state["name"] += fn["name"]
                                if fn.get("arguments"):
                                    state["args"] += fn["arguments"]
                            if choice.get("finish_reason"):
                                finish_reason = choice["finish_reason"]
                    tail = text_filter.finish()
                    if tail:
                        yield ChatChunk(type="text_delta", text=tail)
                    for call in text_filter.calls:
                        calls[("dsml", len(calls))] = {"id": None, "name": call.name, "args": call.arguments}
                    if text_filter.calls:
                        finish_reason = "tool_calls"
                    for position, state in enumerate(calls.values()):
                        # A call with no name cannot be dispatched.
                        if not state["name"]:
                            continue
                        call_id = state["id"] or f"_call_{position}"
                        yield ChatChunk(
                            type="tool_call_start", tool_call_id=call_id, tool_name=state["name"],
                        )
                        if state["args"]:
                            yield ChatChunk(
                                type="tool_call_args_delta", tool_call_id=call_id, args_delta=state["args"],
                            )
                        yield ChatChunk(
                            type="tool_call_end", tool_call_id=call_id,
                            thought_signature=state.get("thought_signature"),
                        )
                    if usage:
                        yield ChatChunk(type="usage", usage=usage)
                    yield ChatChunk(type="finish", finish_reason=finish_reason or "stop")
        except httpx.HTTPError as exc:
            raise LLMUnavailableError(f"OpenAI unreachable: {exc}") from exc

    async def embed(self, texts: list[str], *, model: str) -> list[list[float]]:
        url = f"{self.base_url.rstrip('/')}/embeddings"
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=10.0)) as client:
                resp = await client.post(url, json={"model": model, "input": texts}, headers=self._headers())
                if resp.status_code >= 400:
                    _raise_for_status(resp.status_code, resp.text)
                data = resp.json()
                return [item["embedding"] for item in data.get("data", [])]
        except httpx.HTTPError as exc:
            raise LLMUnavailableError(f"OpenAI unreachable: {exc}") from exc
