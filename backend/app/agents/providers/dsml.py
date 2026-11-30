"""Tool calls a DeepSeek model writes into the answer text.

DeepSeek models served behind an OpenAI-compatible endpoint (OpenRouter and
others) sometimes skip the structured `tool_calls` field and write their
native DSML markup into `content` instead:

    <｜DSML｜function_calls>
    <｜DSML｜invoke name="get_dashboard_snapshot">
    <｜DSML｜parameter name="months" string="false">3</｜DSML｜parameter>
    </｜DSML｜invoke>
    </｜DSML｜function_calls>

Streamed as is, the person reads that markup as the answer and the tool
never runs. `DsmlTextFilter` sits on the text stream: it passes ordinary
text through, holds back anything from the DSML opening marker on, and
turns the held blocks into tool calls when the stream ends. The markup is
never passed on, even when it cannot be parsed.

The bar is the fullwidth `｜` (U+FF5C); servers have been seen to put
spaces inside the tags (`<｜DSML｜ calls>`), so the patterns allow them and
an ASCII `|` too.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

_BAR = r"[｜|]"
_TAG = rf"{_BAR}\s*DSML\s*{_BAR}\s*"

_OPEN = re.compile(rf"<\s*{_TAG}")
_CLOSE_BLOCK = re.compile(rf"<\s*/\s*{_TAG}(?:function_)?\s*calls\s*>")
_INVOKE = re.compile(
    rf"<\s*{_TAG}invoke\s+name\s*=\s*\"([^\"]+)\"\s*>(.*?)<\s*/\s*{_TAG}invoke\s*>",
    re.DOTALL,
)
_PARAMETER = re.compile(
    rf"<\s*{_TAG}parameter\s+name\s*=\s*\"([^\"]+)\"((?:\s+[a-z_]+\s*=\s*\"[^\"]*\")*)\s*>"
    rf"(.*?)<\s*/\s*{_TAG}parameter\s*>",
    re.DOTALL,
)
_STRING_ATTR = re.compile(r"string\s*=\s*\"(true|false)\"")

_PARAMETER_OPEN = re.compile(rf"<\s*{_TAG}parameter\b")
_MARKER = "<｜DSML｜"


@dataclass
class DsmlCall:
    name: str
    # A JSON object, the same shape the structured field carries; anything
    # else makes the executor refuse the call and tell the model.
    arguments: str


def _compact(tail: str) -> str:
    return re.sub(r"\s+", "", tail).replace("|", "｜")


def _could_open_marker(tail: str) -> bool:
    """Whether `tail` (starting at a `<`) may still grow into the marker.

    No length cap: the tags allow any whitespace, so `<` and a run of spaces
    stay held until a character shows they are not the marker.
    """
    return _MARKER.startswith(_compact(tail))


def _is_cut_marker(tail: str) -> bool:
    """A held tail at the end of the stream that is clearly a cut marker.

    A lone `<` (or `<|`) is ordinary text; from `<｜D` on it is markup.
    """
    compact = _compact(tail)
    return "｜" in tail or len(compact) >= 3


def _parameter_value(raw: str, is_string: bool) -> Any:
    if is_string:
        return raw
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw.strip()


def parse_dsml_calls(markup: str) -> list[DsmlCall]:
    calls: list[DsmlCall] = []
    for name, body in _INVOKE.findall(markup):
        params = _PARAMETER.findall(body)
        if len(params) != len(_PARAMETER_OPEN.findall(body)):
            # A parameter that never closed: running the tool without it
            # would make up its arguments, so pass the raw body instead and
            # let the executor refuse the call.
            calls.append(DsmlCall(name=name.strip(), arguments=body.strip() or "<unparsed>"))
            continue
        args: dict[str, Any] = {}
        for pname, attrs, raw in params:
            flag = _STRING_ATTR.search(attrs)
            args[pname] = _parameter_value(raw, is_string=bool(flag and flag.group(1) == "true"))
        calls.append(DsmlCall(name=name.strip(), arguments=json.dumps(args)))
    return calls


class DsmlTextFilter:
    """Feed it text deltas; it returns the part safe to show the person."""

    def __init__(self) -> None:
        # Text held back: a possible marker start, or the open block itself.
        self._pending = ""
        self._in_block = False
        self.calls: list[DsmlCall] = []

    def feed(self, text: str) -> str:
        self._pending += text
        out: list[str] = []
        while self._pending:
            if self._in_block:
                # The block stays in `_pending` until it closes, so a closing
                # tag split across deltas is still found.
                end = _CLOSE_BLOCK.search(self._pending)
                if not end:
                    break
                self._end_block(self._pending[: end.end()])
                self._pending = self._pending[end.end():]
                continue
            start = _OPEN.search(self._pending)
            if start:
                out.append(self._pending[: start.start()])
                self._pending = self._pending[start.start():]
                self._in_block = True
                continue
            cut = self._pending.rfind("<")
            if cut != -1 and _could_open_marker(self._pending[cut:]):
                out.append(self._pending[:cut])
                self._pending = self._pending[cut:]
            else:
                out.append(self._pending)
                self._pending = ""
            break
        return "".join(out)

    def finish(self) -> str:
        """End of stream: parse what was held, return text still owed."""
        rest, self._pending = self._pending, ""
        if self._in_block:
            self._end_block(rest)
            return ""
        if rest.startswith("<") and _is_cut_marker(rest):
            return ""
        return rest

    def _end_block(self, markup: str) -> None:
        self.calls.extend(parse_dsml_calls(markup))
        self._in_block = False
