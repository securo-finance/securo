"""Text holding U+0000 is refused before it reaches the database.

PostgreSQL fails on U+0000 in text, so these requests used to answer 500 on the
real database (SQLite here stores it, which is why the tests check the status
and that nothing was written rather than reproduce the 500).
"""

import json

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.nul_guard import NUL_MESSAGE, json_holds_nul
from app.models.account import Account
from app.models.category import Category
from app.models.payee import Payee
from app.models.transaction import Transaction


@pytest.mark.asyncio
async def test_payee_with_nul_is_refused_and_not_written(
    client: AsyncClient, session: AsyncSession, auth_headers: dict
):
    response = await client.post("/api/payees", headers=auth_headers, json={"name": "Shop a\u0000b"})

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "name"]
    count = await session.scalar(select(func.count()).select_from(Payee).where(Payee.name.like("Shop a%")))
    assert count == 0


@pytest.mark.asyncio
async def test_category_with_nul_is_refused(client: AsyncClient, auth_headers: dict):
    response = await client.post(
        "/api/categories", headers=auth_headers, json={"name": "Food\u0000x", "type": "expense"}
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_transaction_with_nul_is_refused_and_not_written(
    client: AsyncClient,
    session: AsyncSession,
    auth_headers: dict,
    test_account: Account,
    test_categories: list[Category],
):
    before = await session.scalar(select(func.count()).select_from(Transaction))
    response = await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": str(test_account.id),
            "category_id": str(test_categories[0].id),
            "description": "Lunch\u0000",
            "payee": "New payee\u0000",
            "amount": "32.50",
            "date": "2026-02-20",
            "type": "debit",
        },
    )

    assert response.status_code == 422
    assert [error["loc"] for error in response.json()["detail"]] == [["body", "description"], ["body", "payee"]]
    assert await session.scalar(select(func.count()).select_from(Transaction)) == before
    assert await session.scalar(select(func.count()).select_from(Payee).where(Payee.name.like("New payee%"))) == 0


@pytest.mark.asyncio
async def test_search_with_nul_is_refused(client: AsyncClient, auth_headers: dict):
    response = await client.get("/api/transactions?q=a%00b", headers=auth_headers)

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["query", "q"]


@pytest.mark.asyncio
async def test_setting_key_with_nul_is_not_found(client: AsyncClient, admin_auth_headers: dict):
    response = await client.get("/api/admin/settings/registration_enabled%00", headers=admin_auth_headers)

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_escaped_backslash_before_u0000_is_plain_text(
    client: AsyncClient, auth_headers: dict
):
    # The six characters \u0000 are ordinary text, not U+0000.
    response = await client.post("/api/payees", headers=auth_headers, json={"name": "Shop \\u0000"})

    assert response.status_code == 201
    assert response.json()["name"] == "Shop \\u0000"


@pytest.mark.parametrize(
    ("text", "holds"),
    [
        ("a\u0000b", True),
        ("\\\u0000", True),
        ("\\u0000", False),
        ("\\\\u0000", False),
        ("plain", False),
    ],
)
def test_json_holds_nul(text: str, holds: bool):
    assert json_holds_nul(json.dumps({"name": text}).encode()) is holds


async def _run_guard(
    chunks: list[bytes],
    path: str = "/api/health",
    headers: list[tuple[bytes, bytes]] | None = None,
) -> tuple[int, int, bytes, bytes]:
    """Run the guard alone on a JSON body sent in `chunks`.

    Returns the status, how many chunks the guard read before the route
    started, the body the route read and the response body.
    """
    from app.core.nul_guard import NulGuardMiddleware

    pending = list(chunks)
    reads = 0
    reads_before_app: list[int] = []
    seen: list[bytes] = []
    sent: list[dict] = []

    async def receive():
        nonlocal reads
        reads += 1
        chunk = pending.pop(0)
        return {"type": "http.request", "body": chunk, "more_body": bool(pending)}

    async def send(message):
        sent.append(message)

    async def app(scope, receive, send):
        reads_before_app.append(reads)
        while True:
            message = await receive()
            seen.append(message["body"])
            if not message.get("more_body"):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    scope = {
        "type": "http",
        "path": path,
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")] if headers is None else headers,
    }
    await NulGuardMiddleware(app)(scope, receive, send)
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return sent[0]["status"], (reads_before_app or [reads])[0], b"".join(seen), body


@pytest.mark.asyncio
async def test_a_body_past_the_scan_limit_is_passed_on_unread(monkeypatch: pytest.MonkeyPatch):
    """The guard holds at most SCAN_LIMIT bytes of a request, then hands it on."""
    from app.core import nul_guard

    monkeypatch.setattr(nul_guard, "SCAN_LIMIT", 12)
    status, reads, seen, _ = await _run_guard([b'{"name": "', b"0123456789", b'\\u0000"}'])

    assert status == 200
    # The first chunk is under the limit, the second takes it past: the route
    # starts after those two and reads the third itself.
    assert reads == 2
    assert seen == b'{"name": "0123456789\\u0000"}'


@pytest.mark.asyncio
async def test_a_single_chunk_past_the_scan_limit_is_passed_on_unread(monkeypatch: pytest.MonkeyPatch):
    from app.core import nul_guard

    monkeypatch.setattr(nul_guard, "SCAN_LIMIT", 8)
    status, reads, seen, _ = await _run_guard([b'{"name": "0123456789\\u0000"}'])

    assert (status, reads) == (200, 1)
    assert seen == b'{"name": "0123456789\\u0000"}'


@pytest.mark.asyncio
async def test_a_body_under_the_scan_limit_is_read_whole_and_refused():
    status, reads, seen, _ = await _run_guard([b'{"name": "', b"0123456789", b'\\u0000"}'])

    assert (status, reads, seen) == (422, 3, b"")


@pytest.mark.asyncio
async def test_a_key_with_a_lone_surrogate_still_gets_a_422():
    status, _, _, body = await _run_guard([b'{"\\ud800": "\\u0000"}'])

    assert status == 422
    assert json.loads(body)["detail"][0]["loc"] == ["body", "?"]


@pytest.mark.asyncio
async def test_a_body_of_many_nul_strings_names_a_bounded_number_of_fields():
    from app.core.nul_guard import MAX_LOCATIONS

    many = json.dumps(["\u0000"] * (MAX_LOCATIONS * 50)).encode()
    status, _, _, body = await _run_guard([many])

    assert status == 422
    assert [error["loc"] for error in json.loads(body)["detail"]] == [["body", i] for i in range(MAX_LOCATIONS)]


@pytest.mark.asyncio
async def test_deeply_nested_json_with_a_nul_gets_a_422():
    deep = b"[" * 100_000 + b'"\\u0000"' + b"]" * 100_000
    status, _, _, body = await _run_guard([deep])

    assert status == 422
    assert json.loads(body)["detail"][0]["loc"] == ["body"]


@pytest.mark.asyncio
async def test_a_nul_after_many_siblings_is_named_by_its_index():
    wide = json.dumps({"rows": [0] * 100_000 + ["\u0000"]}).encode()
    status, _, _, body = await _run_guard([wide])

    assert status == 422
    assert json.loads(body)["detail"][0]["loc"] == ["body", "rows", 100_000]


@pytest.mark.asyncio
async def test_a_nul_nested_past_the_named_depth_is_named_as_the_body():
    from app.core.nul_guard import MAX_DEPTH

    deep = ("[" * (MAX_DEPTH + 5) + '"\\u0000"' + "]" * (MAX_DEPTH + 5)).encode()
    status, _, _, body = await _run_guard([deep])

    assert status == 422
    assert json.loads(body)["detail"] == [{"type": "string_nul", "loc": ["body"], "msg": NUL_MESSAGE}]


@pytest.mark.asyncio
async def test_a_huge_key_gets_a_short_422():
    """The refusal names fields, but never grows past a few kilobytes.

    One long ancestor key over many NUL strings used to be repeated in full
    in every location: a 1 MB key answered with 20 MB.
    """
    from app.core.nul_guard import MAX_DETAIL_CHARS, MAX_NAME_CHARS

    huge = "k" * 1_000_000
    payload = json.dumps({huge: ["\u0000"] * 50, "name\u0000" + "n" * 1_000_000: 1}).encode()
    status, _, _, body = await _run_guard([payload])

    assert status == 422
    assert len(body) < 2 * MAX_DETAIL_CHARS + 4096
    locations = [error["loc"] for error in json.loads(body)["detail"]]
    assert locations[0] == ["body", "k" * MAX_NAME_CHARS + "…", 0]
    assert all(len(part) <= MAX_NAME_CHARS + 1 for loc in locations for part in loc if isinstance(part, str))


@pytest.mark.asyncio
async def test_long_ancestor_keys_keep_the_refusal_bounded():
    from app.core.nul_guard import MAX_DEPTH, MAX_DETAIL_CHARS

    # Ancestors as long as a name may be, as deep as a name is given, with a
    # NUL string in every slot below them.
    keys = [f"{i:02d}" + "x" * 200 for i in range(MAX_DEPTH - 2)]
    value: object = ["\u0000"] * 50
    for key in reversed(keys):
        value = {key: value}
    status, _, _, body = await _run_guard([json.dumps(value).encode()])

    assert status == 422
    assert len(body) < 2 * MAX_DETAIL_CHARS + 4096
    assert json.loads(body)["detail"][0]["loc"][:2] == ["body", "00" + "x" * 62 + "…"]


@pytest.mark.asyncio
async def test_a_huge_query_name_gets_a_short_422():
    from app.core.nul_guard import MAX_DETAIL_CHARS, MAX_NAME_CHARS, NulGuardMiddleware

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def receive():  # pragma: no cover - never reached
        raise AssertionError("the body was read")

    async def app(scope, receive, send):  # pragma: no cover - never reached
        raise AssertionError("the route ran")

    scope = {"type": "http", "path": "/api/transactions", "query_string": b"q" * 1_000_000 + b"%00=1", "headers": []}
    await NulGuardMiddleware(app)(scope, receive, send)
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")

    assert sent[0]["status"] == 422
    assert len(body) < 2 * MAX_DETAIL_CHARS + 4096
    assert json.loads(body)["detail"][0]["loc"] == ["query", "q" * MAX_NAME_CHARS + "…"]


@pytest.mark.asyncio
async def test_a_provider_webhook_body_reaches_its_route_unchecked():
    """A signed notification is the provider's text, not the user's.

    Its route checks the signature on the raw bytes and reads only the fields
    it acts on, so a U+0000 in a field it ignores must not turn it away.
    """
    payload = b'{"event": "item/updated", "itemId": "abc", "note": "\\u0000"}'
    status, reads, seen, _ = await _run_guard([payload], path="/api/webhooks/pluggy")

    assert (status, reads, seen) == (200, 0, payload)


@pytest.mark.asyncio
async def test_a_body_in_many_chunks_reaches_the_route_as_one_message():
    """The guard keeps the bytes it read, not one message object per chunk."""
    from app.core.nul_guard import NulGuardMiddleware

    payload = json.dumps({"name": "Shop"}).encode()
    pending = [payload[i : i + 1] for i in range(len(payload))]
    seen: list[dict] = []

    async def receive():
        chunk = pending.pop(0)
        return {"type": "http.request", "body": chunk, "more_body": bool(pending)}

    async def send(message):
        pass

    async def app(scope, receive, send):
        while True:
            message = await receive()
            seen.append(message)
            if not message.get("more_body"):
                break

    scope = {"type": "http", "path": "/api/payees", "query_string": b"", "headers": [(b"content-type", b"application/json")]}
    await NulGuardMiddleware(app)(scope, receive, send)

    assert seen == [{"type": "http.request", "body": payload, "more_body": False}]


@pytest.mark.asyncio
async def test_a_disconnect_while_reading_reaches_the_route_after_the_body():
    from app.core.nul_guard import NulGuardMiddleware

    messages = [
        {"type": "http.request", "body": b'{"na', "more_body": True},
        {"type": "http.request", "body": b'me"', "more_body": True},
        {"type": "http.disconnect"},
    ]
    seen: list[dict] = []

    async def receive():
        return messages.pop(0)

    async def send(message):
        pass

    async def app(scope, receive, send):
        seen.append(await receive())
        seen.append(await receive())

    scope = {"type": "http", "path": "/api/payees", "query_string": b"", "headers": [(b"content-type", b"application/json")]}
    await NulGuardMiddleware(app)(scope, receive, send)

    assert seen == [{"type": "http.request", "body": b'{"name"', "more_body": True}, {"type": "http.disconnect"}]


@pytest.mark.asyncio
async def test_a_provider_webhook_under_a_root_path_reaches_its_route_unchecked():
    """Behind a proxy prefix the scope path carries the root path too."""
    from app.core.nul_guard import NulGuardMiddleware

    payload = b'{"event": "item/updated", "note": "\\u0000"}'
    sent: list[dict] = []
    seen: list[bytes] = []

    async def receive():
        return {"type": "http.request", "body": payload, "more_body": False}

    async def send(message):
        sent.append(message)

    async def app(scope, receive, send):
        seen.append((await receive())["body"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    scope = {
        "type": "http",
        "root_path": "/securo",
        "path": "/securo/api/webhooks/pluggy",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
    }
    await NulGuardMiddleware(app)(scope, receive, send)

    assert (sent[0]["status"], seen) == (200, [payload])


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/webhooks", "/api/webhooksx/pluggy", "/api/payees/api/webhooks/x"])
async def test_only_the_webhooks_prefix_is_exempt(path: str):
    status, _, _, _ = await _run_guard([b'{"note": "\\u0000"}'], path=path)

    assert status == 422


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be", "utf-16", "utf-8-sig"])
def test_json_in_another_unicode_encoding_is_read_as_text(encoding: str):
    # json.loads reads these encodings too; their zero bytes are not U+0000.
    assert json_holds_nul(json.dumps({"name": "Shop"}).encode(encoding)) is False
    assert json_holds_nul(json.dumps({"name": "a\u0000b"}).encode(encoding)) is True
    assert json_holds_nul(json.dumps({"name": "a\u0000b"}, ensure_ascii=False).encode(encoding)) is True
    assert json_holds_nul(json.dumps({"name": "Shop \\u0000"}).encode(encoding)) is False


@pytest.mark.asyncio
async def test_a_utf16_payee_is_created(client: AsyncClient, auth_headers: dict):
    response = await client.post(
        "/api/payees",
        headers={**auth_headers, "content-type": "application/json"},
        content=json.dumps({"name": "Shop"}).encode("utf-16-le"),
    )

    assert response.status_code == 201
    assert response.json()["name"] == "Shop"


@pytest.mark.asyncio
async def test_a_utf16_payee_with_nul_is_refused(client: AsyncClient, auth_headers: dict):
    response = await client.post(
        "/api/payees",
        headers={**auth_headers, "content-type": "application/json"},
        content=json.dumps({"name": "Shop\u0000"}, ensure_ascii=False).encode("utf-16-le"),
    )

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "name"]


@pytest.mark.asyncio
async def test_a_payee_sent_without_a_content_type_is_refused_and_not_written(
    client: AsyncClient, session: AsyncSession, auth_headers: dict
):
    """FastAPI reads a body with no Content-Type as JSON, so the guard reads it too."""
    response = await client.post("/api/payees", headers=auth_headers, content=b'{"name": "Shop a\\u0000b"}')

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "name"]
    count = await session.scalar(select(func.count()).select_from(Payee).where(Payee.name.like("Shop a%")))
    assert count == 0


@pytest.mark.asyncio
async def test_email_templates_sent_without_a_content_type_with_nul_are_refused(
    client: AsyncClient, admin_auth_headers: dict
):
    """The email route reads its own body with json.loads, whatever the Content-Type says."""
    body = b'{"first_access_templates": {}, "templates": {"en": {"subject": "a\\u0000b", "body": "x"}}}'
    response = await client.put("/api/admin/email", headers=admin_auth_headers, content=body)

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "templates", "en", "subject"]


@pytest.mark.asyncio
async def test_a_body_without_a_content_type_that_is_not_json_is_passed_on():
    """A raw upload with zero bytes and no Content-Type is not the guard's to read."""
    payload = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    status, _, seen, _ = await _run_guard([payload], headers=[])

    assert (status, seen) == (200, payload)


@pytest.mark.asyncio
async def test_a_json_body_without_a_content_type_and_no_nul_reaches_the_route():
    payload = b'{"name": "Shop"}'
    status, _, seen, _ = await _run_guard([payload], headers=[])

    assert (status, seen) == (200, payload)


@pytest.mark.asyncio
async def test_a_body_with_another_content_type_is_still_passed_on_unchecked():
    payload = b'{"name": "a\\u0000b"}'
    status, reads, seen, _ = await _run_guard([payload], headers=[(b"content-type", b"text/plain")])

    assert (status, reads, seen) == (200, 0, payload)


@pytest.mark.asyncio
@pytest.mark.parametrize("chunks_before_stall", [0, 1])
async def test_a_body_that_never_finishes_gets_a_408_and_never_reaches_the_route(
    monkeypatch: pytest.MonkeyPatch, chunks_before_stall: int
):
    """A route that never reads its body must not wait on the guard forever."""
    import asyncio

    from app.core import nul_guard

    monkeypatch.setattr(nul_guard, "BODY_IDLE_SECONDS", 0.05)
    sent: list[dict] = []
    reached: list[bool] = []
    chunks = [b'{"name": "'][:chunks_before_stall]

    async def receive():
        if chunks:
            return {"type": "http.request", "body": chunks.pop(0), "more_body": True}
        await asyncio.Event().wait()  # the client never sends the rest

    async def send(message):
        sent.append(message)

    async def app(scope, receive, send):  # pragma: no cover - never reached
        reached.append(True)

    scope = {
        "type": "http",
        "path": "/api/health",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
    }
    await asyncio.wait_for(nul_guard.NulGuardMiddleware(app)(scope, receive, send), timeout=2)

    assert sent[0]["status"] == 408
    assert (b"connection", b"close") in sent[0]["headers"]
    assert reached == []


@pytest.mark.asyncio
async def test_a_slow_body_that_keeps_arriving_is_scanned_whole(monkeypatch: pytest.MonkeyPatch):
    """The wait is per chunk: a slow upload is never cut off by the guard."""
    import asyncio

    from app.core import nul_guard

    monkeypatch.setattr(nul_guard, "BODY_IDLE_SECONDS", 0.05)
    chunks = [b'{"name": "', b"slow", b'\\u0000"}']
    sent: list[dict] = []

    async def receive():
        await asyncio.sleep(0.03)  # each chunk inside the wait, all of them past it
        chunk = chunks.pop(0)
        return {"type": "http.request", "body": chunk, "more_body": bool(chunks)}

    async def send(message):
        sent.append(message)

    async def app(scope, receive, send):  # pragma: no cover - never reached
        raise AssertionError("a body holding U+0000 reached the route")

    scope = {
        "type": "http",
        "path": "/api/payees",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
    }
    await nul_guard.NulGuardMiddleware(app)(scope, receive, send)

    assert sent[0]["status"] == 422
