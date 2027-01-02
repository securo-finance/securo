"""Calls that read their plugin's store, and the backend that answers them (ADR 0118).

The runner has no database. When a plugin reads its store, the runner answers
the backend's request for that call with the question instead of the reply:
`{"read": {...}, "call": "<id>"}`. The backend reads it with the call's own
session and sends the answer to `/calls/<id>`, which is answered in turn with
the next question or with the reply. The call runs on meanwhile, in its place,
within its own time: a backend that never comes back holds it no longer than
that.
"""
from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any

#: Seconds a finished call waits for the backend to fetch its reply, after which it is forgotten.
UNCLAIMED = 60

Ask = Callable[[Any], Awaitable[Any]]


@dataclass
class StoreLink:
    """A call's way to its plugin's store: `ask` answers each read, and `writes` is what it asked to save."""

    ask: Ask
    writable: bool = False
    writes: list[Any] = field(default_factory=list)


class _Call:
    def __init__(self) -> None:
        self.id = uuid.uuid4().hex
        self.questions: asyncio.Queue[Any] = asyncio.Queue()
        self.answers: asyncio.Queue[Any] = asyncio.Queue()
        self.task: asyncio.Task[dict[str, Any]] | None = None

    async def ask(self, question: Any) -> Any:
        await self.questions.put(question)
        return await self.answers.get()


class UnknownCall(LookupError):
    """No call waits under that id: it ended, or never was."""


class Calls:
    def __init__(self) -> None:
        self._waiting: dict[str, _Call] = {}

    async def start(self, run: Callable[[Ask], Coroutine[Any, Any, dict[str, Any]]]) -> dict[str, Any]:
        """Start a call, and give its reply, or its first question."""
        call = _Call()
        call.task = asyncio.create_task(run(call.ask))
        loop = asyncio.get_running_loop()

        def forget(_: asyncio.Task) -> None:
            # Over while it waited for an answer that never came: the backend may still fetch its reply, for a while.
            if call.id in self._waiting:
                loop.call_later(UNCLAIMED, self._waiting.pop, call.id, None)

        call.task.add_done_callback(forget)
        return await self._next(call)

    async def answer(self, call_id: str, answer: Any) -> dict[str, Any]:
        """Give a waiting call its answer, and then its reply, or its next question."""
        call = self._waiting.pop(call_id, None)
        if call is None:
            raise UnknownCall(call_id)
        call.answers.put_nowait(answer)
        return await self._next(call)

    async def _next(self, call: _Call) -> dict[str, Any]:
        assert call.task is not None
        asked = asyncio.ensure_future(call.questions.get())
        try:
            await asyncio.wait({call.task, asked}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if not asked.done():
                asked.cancel()
        # Over, perhaps stopped while it asked: nobody needs that answer any more.
        if call.task.done():
            return call.task.result()
        self._waiting[call.id] = call
        return {"read": asked.result(), "call": call.id}
