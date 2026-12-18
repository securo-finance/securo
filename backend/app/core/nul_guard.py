"""Turn away text holding the NUL character (U+0000) before it reaches the database.

PostgreSQL refuses U+0000 in a text column or parameter, so a payee name, a
transaction description or a search term carrying it failed with a 500 (asyncpg's
CharacterNotInRepertoireError) wherever a route did not happen to filter it. No
legitimate text holds it, so it is refused once, for every route: a path is not
found (404), as any other unknown path; a query string or a JSON body answers
422, before the route runs, so no part of the request is written.

Other bodies (multipart uploads, forms) pass through: their content reaches the
parsers that read it, not a query.
"""

import re
from urllib.parse import unquote_to_bytes

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

NUL_MESSAGE = "Text cannot contain the NUL character (U+0000)."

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


def _invalid(location: str) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={"detail": [{"type": "string_nul", "loc": [location], "msg": NUL_MESSAGE}]},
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
        if b"\x00" in unquote_to_bytes(scope.get("query_string", b"")):
            await _invalid("query")(scope, receive, send)
            return
        if not _is_json(scope):
            await self.app(scope, receive, send)
            return

        messages: list[Message] = []
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] != "http.request" or not message.get("more_body", False):
                break
        body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.request")
        if json_holds_nul(body):
            await _invalid("body")(scope, receive, send)
            return

        async def replay() -> Message:
            if messages:
                return messages.pop(0)
            return await receive()

        await self.app(scope, replay, send)
