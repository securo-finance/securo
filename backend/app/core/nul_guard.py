"""Turn away text holding the NUL character (U+0000) before it reaches the database.

PostgreSQL refuses U+0000 in a text column or parameter, so a payee name, a
transaction description or a search term carrying it failed with a 500 (asyncpg's
CharacterNotInRepertoireError) wherever a route did not happen to filter it. No
legitimate text holds it, so it is refused once, for every route: a path is not
found (404), as any other unknown path; a query string or a JSON body answers
422, before the route runs, so no part of the request is written.

A body sent with no Content-Type is read too, since FastAPI and the routes
that parse their own body read it as JSON: it is refused only when it holds
U+0000 and parses as JSON, so a raw upload with zero bytes passes.

Other bodies (multipart uploads, forms), JSON bodies over SCAN_LIMIT and the
bodies of provider webhooks pass through as before. A body that does not
arrive whole within BODY_WAIT_SECONDS is answered 408 and never reaches the
route unscanned.
"""

import asyncio
import json
import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qsl, unquote_to_bytes

from starlette._utils import get_route_path
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

NUL_MESSAGE = "Text cannot contain the NUL character (U+0000)."

# The most of a JSON body the guard reads before the route does: the request
# size nginx lets through by default (NGINX_CLIENT_MAX_BODY_SIZE). A bigger one
# is passed on unchecked, so a client posting to the backend's own port cannot
# make the guard hold an unbounded body.
SCAN_LIMIT = 30 * 1024 * 1024

# How long the guard waits for the body it scans, all chunks together. A route
# that never reads its body (GET /api/health) used to answer at once; now the
# guard reads first, so a client that declares a body and never finishes it is
# answered 408 instead of holding the request open. nginx's client_body_timeout
# is 60s between reads; this bounds the whole body.
BODY_WAIT_SECONDS = 60.0

# A \u0000 escape in JSON text, not preceded by an escaped backslash ("\\u0000"
# is the six characters \u0000, which are fine).
_JSON_NUL = re.compile(r"(?<!\\)(?:\\\\)*\\u0000")
_JSON_NUL_UTF8 = re.compile(_JSON_NUL.pattern.encode())


# A provider's signed notification is read by its route from the raw bytes,
# and only for the fields it acts on: a U+0000 in a field it ignores must not
# turn the whole notification away before the signature is even checked.
_PROVIDER_WEBHOOKS = "/api/webhooks/"


def _media_type(scope: Scope) -> bytes | None:
    """The request's media type, lower-cased, or None when it sends no Content-Type."""
    for name, value in scope.get("headers", ()):
        if name == b"content-type":
            return value.split(b";", 1)[0].strip().lower()
    return None


def _is_json(media_type: bytes) -> bool:
    return media_type == b"application/json" or media_type.endswith(b"+json")


def _parses_as_json(body: bytes) -> bool:
    try:
        json.loads(body)
    except (ValueError, RecursionError):
        return False
    return True


# How many fields one refusal names: a body of many such strings still gets a
# short answer.
MAX_LOCATIONS = 20
# How deep a named field may sit; deeper ones are named as the body.
MAX_DEPTH = 32
# The names are the caller's own keys: each is cut to MAX_NAME_CHARS, and the
# locations stop once their names add up to MAX_DETAIL_CHARS, so the answer
# stays a few kilobytes whatever the body or query string holds.
MAX_NAME_CHARS = 64
MAX_DETAIL_CHARS = 2048

Location = tuple[str | int, ...]


def json_holds_nul(body: bytes) -> bool:
    """Whether the JSON text holds U+0000, read in the encoding json.loads reads it in.

    In UTF-8 a zero byte is U+0000; in UTF-16 and UTF-32 most characters carry
    zero bytes, so those bodies are decoded first.
    """
    encoding = json.detect_encoding(body)
    if encoding in ("utf-8", "utf-8-sig"):
        return b"\x00" in body or _JSON_NUL_UTF8.search(body) is not None
    try:
        text = body.decode(encoding, "surrogatepass")
    except UnicodeDecodeError:
        return False  # not JSON json.loads can read: the route refuses it
    return "\x00" in text or _JSON_NUL.search(text) is not None


def _name(part: str | int) -> str | int:
    if not isinstance(part, str):
        return part
    if len(part) > MAX_NAME_CHARS:
        part = part[:MAX_NAME_CHARS] + "…"
    # A lone surrogate ("\ud800") decodes from JSON but cannot be encoded back.
    return part.encode("utf-8", "replace").decode("utf-8")


def _bounded(locations: list[Location], fallback: Location) -> list[Location]:
    """The first locations whose names fit in MAX_DETAIL_CHARS, else the fallback."""
    kept: list[Location] = []
    total = 0
    for location in locations[:MAX_LOCATIONS]:
        total += sum(len(str(part)) for part in location)
        if total > MAX_DETAIL_CHARS:
            break
        kept.append(location)
    return kept or [fallback]


def _children(item: Any) -> Iterator[tuple[str | int, Any]] | None:
    if isinstance(item, dict):
        return iter(item.items())
    if isinstance(item, list):
        return enumerate(item)
    return None


def _holds_nul(part: Any) -> bool:
    return isinstance(part, str) and "\x00" in part


def _nul_paths(value: Any) -> list[Location]:
    """Where U+0000 sits in decoded JSON: each string (or key) holding it.

    Walked lazily, one iterator per open container and no recursion, so the
    walk holds no more than the nesting depth. It stops at MAX_LOCATIONS, and a
    field nested deeper than MAX_DEPTH is named only as the body.
    """
    if _holds_nul(value):
        return [()]
    root = _children(value)
    if root is None:
        return []
    found: list[Location] = []
    path: list[str | int] = []
    stack = [root]
    while stack and len(found) < MAX_LOCATIONS:
        entry = next(stack[-1], None)
        if entry is None:
            stack.pop()
            if path:
                path.pop()
            continue
        key, child = entry
        if _holds_nul(key) or _holds_nul(child):
            location = tuple(_name(part) for part in (*path, key)) if len(path) < MAX_DEPTH else ()
            if location not in found:
                found.append(location)
            continue
        nested = _children(child)
        if nested is not None:
            path.append(key)
            stack.append(nested)
    return found


def _body_locations(body: bytes) -> list[Location]:
    try:
        found = _nul_paths(json.loads(body))
    except (ValueError, RecursionError):
        found = []
    return _bounded([("body", *path) for path in found], ("body",))


def _query_locations(query_string: bytes) -> list[Location]:
    pairs = parse_qsl(query_string.decode("latin-1"), keep_blank_values=True, encoding="utf-8", errors="replace")
    found: list[Location] = [("query", _name(name)) for name, value in pairs if "\x00" in name or "\x00" in value]
    return _bounded(found, ("query",))


def _timed_out() -> JSONResponse:
    return JSONResponse(
        status_code=408,
        content={"detail": "The request body did not arrive in time."},
        headers={"Connection": "close"},
    )


def _invalid(locations: list[Location]) -> JSONResponse:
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
        media_type = _media_type(scope)
        declared_json = media_type is not None and _is_json(media_type)
        if not (declared_json or media_type is None) or get_route_path(scope).startswith(_PROVIDER_WEBHOOKS):
            await self.app(scope, receive, send)
            return

        # The chunks are kept as one buffer, not one message each: a body sent a
        # byte at a time must not hold a message object per byte.
        body = bytearray()
        more_body = False
        read_any = False
        tail: list[Message] = []
        deadline = asyncio.get_running_loop().time() + BODY_WAIT_SECONDS
        while len(body) <= SCAN_LIMIT:
            try:
                async with asyncio.timeout_at(deadline):
                    message = await receive()
            except TimeoutError:
                # Never hand the route a body the guard has not scanned.
                await _timed_out()(scope, receive, send)
                return
            if message["type"] != "http.request":
                tail.append(message)  # the client left: the route hears it after the body
                break
            read_any = True
            body += message.get("body", b"")
            more_body = message.get("more_body", False)
            if not more_body:
                break
        # A body past the limit is handed on unread, as before: the guard never
        # holds more than that much of a request.
        data = bytes(body)
        del body
        if (
            not more_body
            and not tail
            and len(data) <= SCAN_LIMIT
            and json_holds_nul(data)
            # With no Content-Type, only a body that is JSON is the guard's: a
            # raw file holding zero bytes is passed on.
            and (declared_json or _parses_as_json(data))
        ):
            await _invalid(_body_locations(data))(scope, receive, send)
            return

        pending: list[Message] = tail
        if read_any:
            pending.insert(0, {"type": "http.request", "body": data, "more_body": more_body})

        async def replay() -> Message:
            if pending:
                return pending.pop(0)
            return await receive()

        await self.app(scope, replay, send)
