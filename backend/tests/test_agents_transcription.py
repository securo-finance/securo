"""Voice input: POST /api/agents/transcriptions and the service behind it."""
from __future__ import annotations

import io

import httpx
import pytest

from app.agents.config import get_agent_settings
from app.agents.services import transcription

URL = "/api/agents/transcriptions"


@pytest.fixture
def voice_on(monkeypatch):
    s = get_agent_settings()
    monkeypatch.setattr(s, "transcription_provider", "openai_compatible")
    monkeypatch.setattr(s, "transcription_base_url", "http://whisper.local/v1/")
    monkeypatch.setattr(s, "transcription_api_key", "sk-test")
    monkeypatch.setattr(s, "transcription_model", "whisper-1")
    monkeypatch.setattr(s, "transcription_max_file_size_mb", 1)
    return s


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
    return {"file": ("voice.webm", io.BytesIO(content), mime)}


@pytest.mark.asyncio
async def test_off_by_default(client, auth_headers, server):
    seen, _ = server
    info = await client.get("/api/agents/info", headers=auth_headers)
    assert info.json()["voice_input"] is False

    r = await client.post(URL, files=_clip(), headers=auth_headers)
    assert r.status_code == 404
    assert seen == []


@pytest.mark.asyncio
async def test_transcribes_and_trims(client, auth_headers, voice_on, server):
    seen, _ = server
    info = await client.get("/api/agents/info", headers=auth_headers)
    assert info.json()["voice_input"] is True

    r = await client.post(URL, files=_clip(), data={"language": "pt-BR"}, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert r.json() == {"text": "quanto gastei no mercado?"}

    [req] = seen
    assert str(req.url) == "http://whisper.local/v1/audio/transcriptions"
    assert req.headers["authorization"] == "Bearer sk-test"
    body = req.content.decode("latin-1")
    assert 'name="model"\r\n\r\nwhisper-1' in body
    assert 'name="language"\r\n\r\npt' in body
    assert 'filename="voice.webm"' in body


@pytest.mark.asyncio
async def test_no_key_sends_no_authorization(client, auth_headers, voice_on, server, monkeypatch):
    monkeypatch.setattr(voice_on, "transcription_api_key", "")
    seen, _ = server
    r = await client.post(URL, files=_clip(), headers=auth_headers)
    assert r.status_code == 200
    assert "authorization" not in seen[0].headers
    assert 'name="language"' not in seen[0].content.decode("latin-1")


@pytest.mark.asyncio
async def test_refuses_unsupported_type(client, auth_headers, voice_on, server):
    seen, _ = server
    r = await client.post(URL, files=_clip(mime="text/plain"), headers=auth_headers)
    assert r.status_code == 422
    assert r.json()["detail"] == "This audio format is not supported."
    assert seen == []


@pytest.mark.asyncio
async def test_refuses_empty_and_oversized(client, auth_headers, voice_on, server):
    seen, _ = server
    r = await client.post(URL, files=_clip(content=b""), headers=auth_headers)
    assert r.status_code == 422
    assert r.json()["detail"] == "The recording is empty."

    r = await client.post(URL, files=_clip(content=b"x" * (1024 * 1024 + 1)), headers=auth_headers)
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
async def test_server_failure_is_502_without_upstream_text(client, auth_headers, voice_on, server, respond):
    _, state = server
    state["respond"] = respond
    r = await client.post(URL, files=_clip(), headers=auth_headers)
    assert r.status_code == 502
    assert "sk-test" not in r.text and "org-123" not in r.text


@pytest.mark.asyncio
async def test_unreachable_server_is_502(client, auth_headers, voice_on, server):
    _, state = server

    def boom(req):
        raise httpx.ConnectError("connection refused", request=req)

    state["respond"] = boom
    r = await client.post(URL, files=_clip(), headers=auth_headers)
    assert r.status_code == 502
    assert r.json()["detail"] == "The transcription service could not be reached."


@pytest.mark.asyncio
async def test_viewer_is_refused(client, viewer_auth_headers, voice_on, server):
    seen, _ = server
    r = await client.post(URL, files=_clip(), headers=viewer_auth_headers)
    assert r.status_code == 403
    assert seen == []


@pytest.mark.asyncio
async def test_requires_auth(client, voice_on, server):
    r = await client.post(URL, files=_clip())
    assert r.status_code == 401


@pytest.mark.parametrize(
    ("value", "expected"),
    [("pt-BR", "pt"), ("en", "en"), ("zh_Hans", "zh"), ("", None), (None, None), ("not a language", None)],
)
def test_language_hint(value, expected):
    assert transcription.language_hint(value) == expected


@pytest.mark.parametrize(
    ("mime", "ext"),
    [("audio/webm;codecs=opus", "webm"), ("audio/mp4", "mp4"), ("audio/ogg; codecs=opus", "ogg"), ("AUDIO/WAV", "wav")],
)
def test_validate_audio_maps_browser_types(mime, ext, voice_on):
    assert transcription.validate_audio(b"x", mime) == ext
