"""Voice input: the workspace setting, POST /api/agents/transcriptions and the
service behind it (ADR 0066)."""
from __future__ import annotations


import httpx
import pytest

from app.agents.services import transcription
from app.agents.services.crypto import encrypt
from app.core.config import get_settings

URL = "/api/agents/transcriptions"
SETTINGS = "/api/agents/voice-input/settings"
STATUS = "/api/agents/voice-input/status"


async def make_connection(session, user, *, kind="openai_compatible", base_url="http://whisper.local:8000",
                          api_key="sk-test", name="Home whisper"):
    from app.agents.models.connection import LlmConnection

    conn = LlmConnection(
        user_id=user.id, name=name, kind=kind, base_url=base_url,
        api_key_encrypted=encrypt(api_key) if api_key else None, default_model="gpt-4o-mini", extra={},
    )
    session.add(conn)
    await session.commit()
    await session.refresh(conn)
    return conn


@pytest.fixture
async def voice_on(session, test_user, test_workspace):
    conn = await make_connection(session, test_user)
    await transcription.save_workspace_settings(
        session, test_workspace.id, test_user.id, connection_id=conn.id, model="Systran/faster-whisper-small",
    )
    return conn


@pytest.fixture
def server(monkeypatch):
    """Stands in for the transcription server; records what it was sent."""
    seen: list[httpx.Request] = []
    state = {"respond": lambda req: httpx.Response(200, json={"text": "  quanto gastei no mercado?  "})}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return state["respond"](request)

    monkeypatch.setattr(
        transcription,
        "_http_client",
        lambda timeout: httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=timeout),
    )
    return seen, state


def _clip(content: bytes = b"\x1aE\xdf\xa3voice", mime: str = "audio/webm;codecs=opus"):
    """The clip goes as the raw body, typed by Content-Type."""
    return {"content": content, "headers": {"content-type": mime}}


async def _send(client, headers, **clip):
    c = _clip(**clip)
    return await client.post(URL, content=c["content"], headers={**headers, **c["headers"]})


# --- the setting -----------------------------------------------------------


@pytest.mark.asyncio
async def test_off_until_a_connection_is_picked(client, auth_headers, server):
    seen, _ = server
    assert (await client.get(STATUS, headers=auth_headers)).json() == {
        "enabled": False, "connection_name": None, "model": None,
    }
    r = await _send(client, auth_headers)
    assert r.status_code == 404
    assert r.json()["detail"] == "Voice input is not enabled in this workspace"
    assert seen == []


@pytest.mark.asyncio
async def test_owner_picks_one_of_their_own_connections(client, auth_headers, session, test_user):
    from app.models.user import User

    mine = await make_connection(session, test_user)
    stranger = User(email="voice-other@example.com", hashed_password="x", is_active=True, is_verified=True)
    session.add(stranger)
    await session.commit()
    theirs = await make_connection(session, stranger, name="Not yours")

    refused = await client.put(SETTINGS, headers=auth_headers, json={"connection_id": str(theirs.id)})
    assert refused.status_code == 404

    # A self-hosted server names its models its own way: no guessing whisper-1.
    blank = await client.put(SETTINGS, headers=auth_headers, json={"connection_id": str(mine.id), "model": "  "})
    assert blank.status_code == 400
    assert blank.json()["detail"] == "Name the transcription model this provider serves"

    picked = await client.put(
        SETTINGS, headers=auth_headers, json={"connection_id": str(mine.id), "model": "Systran/faster-whisper-small"},
    )
    assert picked.status_code == 200
    assert (await client.get(STATUS, headers=auth_headers)).json() == {
        "enabled": True, "connection_name": "Home whisper", "model": "Systran/faster-whisper-small",
    }

    # On OpenAI itself an empty model means whisper-1 (the connection's
    # default model is a chat model).
    openai = await make_connection(session, test_user, kind="openai", base_url=None, name="OpenAI")
    await client.put(SETTINGS, headers=auth_headers, json={"connection_id": str(openai.id)})
    assert (await client.get(STATUS, headers=auth_headers)).json()["model"] == "whisper-1"

    await client.put(SETTINGS, headers=auth_headers, json={"connection_id": str(mine.id), "model": "whisper-large-v3"})
    assert (await client.get(SETTINGS, headers=auth_headers)).json()["model"] == "whisper-large-v3"

    off = await client.put(SETTINGS, headers=auth_headers, json={"connection_id": None})
    assert off.status_code == 200
    assert (await client.get(STATUS, headers=auth_headers)).json()["enabled"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["ollama", "anthropic"])
async def test_a_connection_without_transcription_is_refused(client, auth_headers, session, test_user, kind):
    conn = await make_connection(session, test_user, kind=kind)
    r = await client.put(SETTINGS, headers=auth_headers, json={"connection_id": str(conn.id)})
    assert r.status_code == 400
    assert r.json()["detail"] == "This connection cannot transcribe audio"


@pytest.mark.asyncio
async def test_settings_are_owner_only(client, viewer_auth_headers, voice_on):
    assert (await client.get(SETTINGS, headers=viewer_auth_headers)).status_code == 403
    r = await client.put(SETTINGS, headers=viewer_auth_headers, json={"connection_id": None})
    assert r.status_code == 403
    # Members still learn whether the microphone shows.
    assert (await client.get(STATUS, headers=viewer_auth_headers)).json()["enabled"] is True


@pytest.mark.asyncio
async def test_a_deleted_connection_turns_voice_input_off(session, test_workspace, voice_on):
    assert await transcription.resolve(session, test_workspace.id) is not None
    await session.delete(voice_on)
    await session.commit()
    assert await transcription.resolve(session, test_workspace.id) is None


@pytest.mark.asyncio
async def test_off_on_a_managed_instance(client, auth_headers, voice_on, monkeypatch):
    monkeypatch.setattr(get_settings(), "managed_instance", True)
    assert (await client.get(STATUS, headers=auth_headers)).json()["enabled"] is False
    assert (await client.get(SETTINGS, headers=auth_headers)).status_code == 404


# --- transcription ---------------------------------------------------------


@pytest.mark.asyncio
async def test_transcribes_with_the_workspace_connection(client, auth_headers, voice_on, server):
    seen, _ = server
    r = await _send(client, auth_headers)
    assert r.status_code == 200, r.text
    assert r.json() == {"text": "quanto gastei no mercado?"}

    [req] = seen
    # A bare host gets /v1, as for chat on the same connection.
    assert str(req.url) == "http://whisper.local:8000/v1/audio/transcriptions"
    assert req.headers["authorization"] == "Bearer sk-test"
    body = req.content.decode("latin-1")
    assert 'name="model"\r\n\r\nSystran/faster-whisper-small' in body
    # The server detects the language: a wrong hint makes Whisper translate.
    assert 'name="language"' not in body
    assert 'filename="voice.webm"' in body


@pytest.mark.asyncio
async def test_openai_connection_defaults_to_the_openai_url(
    client, auth_headers, session, test_user, test_workspace, server,
):
    conn = await make_connection(session, test_user, kind="openai", base_url=None)
    await transcription.save_workspace_settings(
        session, test_workspace.id, test_user.id, connection_id=conn.id, model=None,
    )
    seen, _ = server
    r = await _send(client, auth_headers)
    assert r.status_code == 200
    assert str(seen[0].url) == "https://api.openai.com/v1/audio/transcriptions"
    assert 'name="model"\r\n\r\nwhisper-1' in seen[0].content.decode("latin-1")


@pytest.mark.asyncio
async def test_no_key_sends_no_authorization(client, auth_headers, session, test_user, test_workspace, server):
    conn = await make_connection(session, test_user, api_key="")
    await transcription.save_workspace_settings(
        session, test_workspace.id, test_user.id, connection_id=conn.id, model="whisper-small",
    )
    seen, _ = server
    r = await _send(client, auth_headers)
    assert r.status_code == 200
    assert "authorization" not in seen[0].headers


@pytest.mark.asyncio
async def test_refuses_unsupported_type(client, auth_headers, voice_on, server):
    seen, _ = server
    r = await _send(client, auth_headers, mime="text/plain")
    assert r.status_code == 422
    assert r.json()["detail"] == "This audio format is not supported."
    assert seen == []


@pytest.mark.asyncio
async def test_refuses_empty_and_oversized(client, auth_headers, voice_on, server):
    seen, _ = server
    r = await _send(client, auth_headers, content=b"")
    assert r.status_code == 422
    assert r.json()["detail"] == "The recording is empty."

    r = await _send(client, auth_headers, content=b"x" * (transcription.max_bytes() + 1))
    assert r.status_code == 413
    assert r.json()["detail"] == "The recording is too long."
    assert seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "respond",
    [
        lambda req: httpx.Response(401, text="invalid key sk-test for org-123"),
        lambda req: httpx.Response(200, text="not json"),
        lambda req: httpx.Response(200, json={"segments": []}),
    ],
    ids=["refused", "not-json", "no-text"],
)
async def test_server_failure_is_502_without_upstream_text(client, auth_headers, voice_on, server, respond, caplog):
    _, state = server
    state["respond"] = respond
    with caplog.at_level("WARNING"):
        r = await _send(client, auth_headers)
    assert r.status_code == 502
    assert "sk-test" not in r.text and "org-123" not in r.text
    # Not in the log either: only the status goes there.
    assert "sk-test" not in caplog.text and "org-123" not in caplog.text


@pytest.mark.asyncio
async def test_unreachable_server_is_502(client, auth_headers, voice_on, server):
    _, state = server

    def boom(req):
        raise httpx.ConnectError("connection refused", request=req)

    state["respond"] = boom
    r = await _send(client, auth_headers)
    assert r.status_code == 502
    assert r.json()["detail"] == "The transcription service could not be reached."


@pytest.mark.asyncio
async def test_viewer_cannot_transcribe(client, viewer_auth_headers, voice_on, server):
    seen, _ = server
    r = await _send(client, viewer_auth_headers)
    assert r.status_code == 403
    assert seen == []


@pytest.mark.asyncio
async def test_requires_auth(client, voice_on, server):
    c = _clip()
    assert (await client.post(URL, content=c["content"], headers=c["headers"])).status_code == 401


@pytest.mark.parametrize(
    ("mime", "ext"),
    [("audio/webm;codecs=opus", "webm"), ("audio/mp4", "mp4"), ("audio/ogg; codecs=opus", "ogg"), ("AUDIO/WAV", "wav")],
)
def test_validate_audio_maps_browser_types(mime, ext):
    assert transcription.validate_audio(b"x", mime) == ext
