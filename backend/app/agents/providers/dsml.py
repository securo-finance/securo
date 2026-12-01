"""Tool calls a model wrote as DSML markup in its answer text.

DeepSeek models call tools by writing a DSML block (V4.1 shown; V4 has no
space after the second bar and wraps the calls in `tool_calls`):

    <｜DSML｜ calls>
    <｜DSML｜ invoke name="list_accounts">
    <｜DSML｜ parameter name="limit" string="false">5</｜DSML｜ parameter>
    </｜DSML｜ invoke>
    </｜DSML｜ calls>

The serving side is meant to parse it into `tool_calls`. Some OpenAI
compatible routes leave it in `content` instead, so the person saw the markup
and no tool ran. `DsmlFilter` sits on the text stream: it passes ordinary text
through, holds back whatever could be the start of a block, and turns each
complete block into tool calls. Markup it cannot read is dropped from the
text and logged, never shown.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# The bar is the full-width U+FF5C in the model's vocabulary; some routes
# render it as an ASCII pipe.
_BAR = "[｜|]"
_TAG = f"<{_BAR}DSML{_BAR}"
_STARTS = ("<｜DSML｜", "<|DSML|")
_START = re.compile(_TAG)
_CLOSE = re.compile(rf"</{_BAR}DSML{_BAR}\s*(?:calls|tool_calls|function_calls)\s*>")
_INVOKE = re.compile(
    rf"{_TAG}\s*invoke\s+name=\"([^\"]+)\"\s*>(.*?)</{_BAR}DSML{_BAR}\s*invoke\s*>",
    re.DOTALL,
)
_PARAMETER = re.compile(
    rf"{_TAG}\s*parameter\s+name=\"([^\"]+)\"(?:\s+string=\"(true|false)\")?\s*>"
    rf"(.*?)</{_BAR}DSML{_BAR}\s*parameter\s*>",
    re.DOTALL,
)
# The end-of-turn token can trail a block when the route does not strip it.
_END_OF_SENTENCE = re.compile(r"^\s*<[｜|]end▁of▁sentence[｜|]>")


@dataclass
class DsmlCall:
    name: str
    arguments: dict = field(default_factory=dict)


def _held_back(text: str) -> int:
    """How many trailing characters could be the start of a DSML tag."""
    for size in range(min(len(text), max(len(s) for s in _STARTS)), 0, -1):
        tail = text[-size:]
        if any(start.startswith(tail) for start in _STARTS):
            return size
    return 0


def _value(raw: str, is_string: str | None):
    if is_string == "true":
        return raw
    try:
        return json.loads(raw)
    except ValueError:
        # A value marked as JSON that is not: keep the text, the tool's own
        # validation answers it like any other bad argument.
        return raw.strip()


def parse_block(block: str) -> list[DsmlCall]:
    calls = []
    for name, body in _INVOKE.findall(block):
        arguments = {
            param: _value(raw, is_string) for param, is_string, raw in _PARAMETER.findall(body)
        }
        # A namespaced call (`search::lookup`) names the tool after the `::`.
        calls.append(DsmlCall(name=name.split("::")[-1].strip(), arguments=arguments))
    return calls


class DsmlFilter:
    """Takes text deltas, gives back the text to show; collects the calls."""

    def __init__(self) -> None:
        self.calls: list[DsmlCall] = []
        self._pending = ""
        self._block: str | None = None

    def feed(self, text: str) -> str:
        if self._block is not None:
            self._block += text
            return self._close_block()
        buffer = self._pending + text
        match = _START.search(buffer)
        if match:
            self._pending = ""
            self._block = buffer[match.start():]
            return buffer[: match.start()] + self._close_block()
        hold = _held_back(buffer)
        self._pending = buffer[len(buffer) - hold:] if hold else ""
        return buffer[: len(buffer) - hold]

    def finish(self) -> str:
        """End of the stream: read a block left open, release held text."""
        if self._block is not None:
            self._read(self._block)
            self._block = None
        tail, self._pending = self._pending, ""
        return tail

    def _close_block(self) -> str:
        assert self._block is not None
        close = _CLOSE.search(self._block)
        if not close:
            return ""
        block, rest = self._block[: close.end()], self._block[close.end():]
        self._block = None
        self._read(block)
        return self.feed(_END_OF_SENTENCE.sub("", rest))

    def _read(self, block: str) -> None:
        calls = parse_block(block)
        if calls:
            self.calls.extend(calls)
            return
        # The content can hold the person's data: log its size, not the text.
        logger.warning(
            "dropped %d characters of DSML tool-call markup that could not be read", len(block)
        )
