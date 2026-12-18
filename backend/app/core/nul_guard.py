"""Turn away text holding the NUL character (U+0000) before it reaches the database.

PostgreSQL refuses U+0000 in a text column or parameter, so a payee name, a
transaction description or a search term carrying it failed with a 500 (asyncpg's
CharacterNotInRepertoireError) wherever a route did not happen to filter it. No
legitimate text holds it, so it is refused once, for every route: a path is not
found (404), as any other unknown path; a query string or a JSON body answers
422, before the route runs, so no part of the request is written.

Other bodies (multipart uploads, forms), and JSON bodies over SCAN_LIMIT, pass
through as before.
"""

import json
import re
from typing import Any
from urllib.parse import parse_qsl, unquote_to_bytes

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

NUL_MESSAGE = "Text cannot contain the NUL character (U+0000)."

# The most of a JSON body the guard reads before the route does: the request
# size nginx lets through by default (NGINX_CLIENT_MAX_BODY_SIZE). A bigger one
# is passed on unchecked, so a client posting to the backend's own port cannot
# make the guard hold an unbounded body.
SCAN_LIMIT = 30 * 1024 * 1024

# A \u0000 escape in JSON text, not preceded by an escaped backslash ("\\u0000"
# is the six characters \u0000, which are fine).
_JSON_NUL = re.compile(rb"(?<!\\)(?:\\\\)*\\u0000")


def _is_json(scope: Scope) -> bool:
    for name, value in scope.get("headers", ()):
        if name == b"content-type":
            media_type = value.split(b";", 1)[0].strip().lower()
            return media_type == b"application/json" or media_type.endswith(b"+json")
    return False


def json_holds_nul(body: bytes) -> bool:
    return b"\x00" in body or _JSON_NUL.search(body) is not None


def _nul_paths(value: Any, path: tuple[str | int, ...] = ()) -> list[tuple[str | int, ...]]:
    """Where U+0000 sits in decoded JSON: each string (or key) holding it."""
    if isinstance(value, str):
        return [path] if "\x00" in value else []
    if isinstance(value, dict):
        found: list[tuple[str | int, ...]] = []
        for key, item in value.items():
            found += [path + (key,)] if "\x00" in key else _nul_paths(item, path + (key,))
        return found
    if isinstance(value, list):
        return [p for index, item in enumerate(value) for p in _nul_paths(item, path + (index,))]
    return []


def _body_locations(body: bytes) -> list[tuple[str | int, ...]]:
    try:
        found = _nul_paths(json.loads(body))
    except ValueError:
        found = []
    return [("body", *path) for path in found] or [("body",)]


def _query_locations(query_string: bytes) -> list[tuple[str | int, ...]]:
    pairs = parse_qsl(query_string.decode("latin-1"), keep_blank_values=True, encoding="utf-8", errors="replace")
    found: list[tuple[str | int, ...]] = [("query", name) for name, value in pairs if "\x00" in name or "\x00" in value]
    return found or [("query",)]


def _invalid(locations: list[tuple[str | int, ...]]) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={"detail": [{"type": "string_nul", "loc": list(loc), "msg": NUL_MESSAGE} for loc in locations]},
    )


class NulGuardMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if "\x00" in scope.get("path", ""):
            await JSONResponse(status_code=404, content={"detail": "Not Found"})(scope, receive, send)
            return
        query_string = scope.get("query_string", b"")
        if b"\x00" in unquote_to_bytes(query_string):
            await _invalid(_query_locations(query_string))(scope, receive, send)
            return
        if not _is_json(scope):
            await self.app(scope, receive, send)
            return

        messages: list[Message] = []
        size = 0
        complete = False
        while size <= SCAN_LIMIT:
            message = await receive()
            messages.append(message)
            size += len(message.get("body", b""))
            if message["type"] != "http.request" or not message.get("more_body", False):
                complete = True
                break
        # A body past the limit is handed on unread, as before: the guard never
        # holds more than that much of a request.
        body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.request")
        if complete and json_holds_nul(body):
            await _invalid(_body_locations(body))(scope, receive, send)
            return

        async def replay() -> Message:
            if messages:
                return messages.pop(0)
            return await receive()

        await self.app(scope, replay, send)
