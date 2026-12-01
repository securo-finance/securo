"""DeepSeek tool-call markup (DSML) left in the answer text by the route.

On the managed instance (OpenRouter, deepseek-v4.1-flash) the markup reached
the chat as text and no tool ran. The streams below are canned SSE responses
in the shape the route sends: the call written into `content`, split across
chunks in the middle of the tags, no `tool_calls` field.
"""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager

import pytest

import app.agents.providers.openai as openai_module
from app.agents.providers.base import ChatMessage
from app.agents.providers.dsml import DsmlFilter
from app.agents.providers.openai_compatible import OpenAICompatibleProvider


def _sse(*contents: str, finish: str = "stop") -> list[str]:
    lines = [
        "data: " + json.dumps({"choices": [{"index": 0, "delta": {"role": "assistant", "content": c}}]})
        for c in contents
    ]
    lines.append("data: " + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}))
    lines.append("data: [DONE]")
    return lines


# The V4.1 call as the route streamed it: one tag cut across three chunks.
V41_STREAM = _sse(
    "Vou consultar suas contas.\n\n<｜DS",
    "ML｜ calls>\n<｜DSML｜ invoke name=\"list_accounts\">\n",
    "<｜DSML｜ parameter name=\"include_closed\" string=\"false\">false</｜DSML｜ parameter>\n",
    "<｜DSML｜ parameter name=\"query\" string=\"true\">Nubank</｜DSML｜ parameter>\n",
    "</｜DSML｜ invoke>\n<｜DSML｜ invoke name=\"get_budget\">\n",
    "<｜DSML｜ parameter name=\"month\" string=\"true\">2026-11</｜DSML｜ parameter>\n",
    "</｜DSML｜ invoke>\n</｜DSML｜ calls><｜end▁of▁sentence｜>",
)


class _Response:
    status_code = 200

    def __init__(self, lines):
        self._lines = lines

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class _Client:
    lines: list[str] = []

    def __init__(self, *_, **__):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    @asynccontextmanager
    async def stream(self, *_, **__):
        yield _Response(type(self).lines)


async def _chunks(monkeypatch, lines):
    _Client.lines = lines
    monkeypatch.setattr(openai_module.httpx, "AsyncClient", _Client)
    provider = OpenAICompatibleProvider(base_url="https://openrouter.ai/api/v1", api_key="k")
    return [c async for c in provider.chat_stream(
        [ChatMessage(role="user", content="Quanto tenho no Nubank?")],
        model="deepseek/deepseek-v4.1-flash-1017",
    )]


def _text(chunks) -> str:
    return "".join(c.text or "" for c in chunks if c.type == "text_delta")


def _calls(chunks) -> list[tuple[str, dict]]:
    names = {c.tool_call_id: c.tool_name for c in chunks if c.type == "tool_call_start"}
    args = {c.tool_call_id: c.args_delta for c in chunks if c.type == "tool_call_args_delta"}
    return [(name, json.loads(args.get(call_id) or "{}")) for call_id, name in names.items()]


async def test_a_dsml_answer_becomes_tool_calls_and_no_markup_is_shown(monkeypatch):
    chunks = await _chunks(monkeypatch, V41_STREAM)

    assert _text(chunks) == "Vou consultar suas contas.\n\n"
    assert _calls(chunks) == [
        ("list_accounts", {"include_closed": False, "query": "Nubank"}),
        ("get_budget", {"month": "2026-11"}),
    ]
    ids = [c.tool_call_id for c in chunks if c.type == "tool_call_start"]
    assert len(set(ids)) == 2
    assert chunks[-1].type == "finish" and chunks[-1].finish_reason == "tool_calls"


@pytest.mark.parametrize(
    "markup",
    [
        # V4: no space after the bar, `tool_calls` wrapper.
        '<｜DSML｜tool_calls>\n<｜DSML｜invoke name="list_accounts">\n'
        '<｜DSML｜parameter name="limit" string="false">5</｜DSML｜parameter>\n'
        "</｜DSML｜invoke>\n</｜DSML｜tool_calls>",
        # The full-width bar rendered as an ASCII pipe.
        '<|DSML| calls>\n<|DSML| invoke name="list_accounts">\n'
        '<|DSML| parameter name="limit" string="false">5</|DSML| parameter>\n'
        "</|DSML| invoke>\n</|DSML| calls>",
    ],
)
async def test_other_dsml_spellings_are_read_too(monkeypatch, markup):
    chunks = await _chunks(monkeypatch, _sse(markup))

    assert _text(chunks) == ""
    assert _calls(chunks) == [("list_accounts", {"limit": 5})]


async def test_markup_that_cannot_be_read_is_dropped_and_logged(monkeypatch, caplog):
    broken = '<｜DSML｜ calls>\n<｜DSML｜ invoke nome="x">sem fechamento'
    with caplog.at_level(logging.WARNING, logger="app.agents.providers.dsml"):
        chunks = await _chunks(monkeypatch, _sse("Um momento. ", broken))

    assert _text(chunks) == "Um momento. "
    assert _calls(chunks) == []
    assert chunks[-1].finish_reason == "stop"
    assert any("could not be read" in r.message for r in caplog.records)
    assert not any("sem fechamento" in r.message for r in caplog.records)


async def test_text_after_a_block_is_still_shown(monkeypatch):
    chunks = await _chunks(monkeypatch, _sse(
        'A<｜DSML｜ calls><｜DSML｜ invoke name="t"></｜DSML｜ invoke></｜DSML｜ calls>B',
    ))

    assert _text(chunks) == "AB"
    assert _calls(chunks) == [("t", {})]


async def test_ordinary_text_with_angle_brackets_passes_through(monkeypatch):
    chunks = await _chunks(monkeypatch, _sse("Saldo <", "R$ 10 e x < y <", "b>ok</b>"))

    assert _text(chunks) == "Saldo <R$ 10 e x < y <b>ok</b>"
    assert _calls(chunks) == []


def test_a_held_back_prefix_is_released_at_the_end():
    dsml = DsmlFilter()
    assert dsml.feed("fim <｜DS") == "fim "
    assert dsml.finish() == "<｜DS"
    assert dsml.calls == []


def test_a_json_parameter_that_is_not_json_keeps_its_text():
    dsml = DsmlFilter()
    dsml.feed(
        '<｜DSML｜ calls><｜DSML｜ invoke name="t">'
        '<｜DSML｜ parameter name="n" string="false">cinco</｜DSML｜ parameter>'
        "</｜DSML｜ invoke></｜DSML｜ calls>"
    )
    assert [(c.name, c.arguments) for c in dsml.calls] == [("t", {"n": "cinco"})]
