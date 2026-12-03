"""Speech to text for the chat's voice input.

The browser records a short clip and posts it; this module sends it to the
configured transcription endpoint and returns the text, which the chat puts
in the message box for the person to review before sending. Nothing is
stored: the audio lives in memory for the length of one request.

Only OpenAI-shaped servers are supported (`POST {base}/audio/transcriptions`,
multipart `file` + `model`). That one API covers OpenAI, Groq and the
self-hosted servers (speaches, LocalAI, whisper.cpp's server), so pointing
the base URL at one on your own network keeps the audio there.
"""
from __future__ import annotations

import logging
import re
from typing import Optional

import httpx

from app.agents.config import get_agent_settings
from app.core.app_version import securo_version

logger = logging.getLogger(__name__)

SUPPORTED_PROVIDERS = frozenset({"openai_compatible"})

# What browsers' MediaRecorder produces (Chrome/Firefox: webm or ogg with
# Opus; Safari: mp4/AAC), plus the common file formats. The servers infer the
# format from the file name, so each type maps to the extension sent along.
_EXTENSIONS: dict[str, str] = {
    "audio/webm": "webm",
    "audio/ogg": "ogg",
    "audio/mp4": "mp4",
    "audio/x-m4a": "m4a",
    "audio/m4a": "m4a",
    "audio/aac": "m4a",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/flac": "flac",
}

# ISO 639-1 (or -3) with an optional region, as i18next names languages.
_LANGUAGE = re.compile(r"^([a-z]{2,3})(?:[-_][A-Za-z0-9]{2,8})?$")


class TranscriptionNotConfigured(Exception):
    """Voice input is off on this instance."""


class UnsupportedAudio(ValueError):
    """The clip's type or size is refused before anything is sent."""


class TranscriptionFailed(Exception):
    """The transcription server refused or could not be reached.

    The message is safe to show; the server's own answer goes to the log
    only, since it can echo request details.
    """


def _http_client(timeout: httpx.Timeout) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout)


def is_enabled() -> bool:
    s = get_agent_settings()
    return s.transcription_provider.strip() in SUPPORTED_PROVIDERS


def max_bytes() -> int:
    return get_agent_settings().transcription_max_file_size_mb * 1024 * 1024


def base_mime(content_type: Optional[str]) -> str:
    """`audio/webm;codecs=opus` -> `audio/webm`."""
    return (content_type or "").split(";", 1)[0].strip().lower()


def language_hint(value: Optional[str]) -> Optional[str]:
    """`pt-BR` -> `pt`. Anything unrecognized is dropped, letting the server
    detect the language itself rather than failing the request."""
    if not value:
        return None
    m = _LANGUAGE.match(value.strip())
    return m.group(1).lower() if m else None


def validate_audio(payload: bytes, content_type: Optional[str]) -> str:
    """Returns the file extension for the clip, or raises UnsupportedAudio."""
    if not payload:
        raise UnsupportedAudio("The recording is empty.")
    if len(payload) > max_bytes():
        raise UnsupportedAudio("The recording is too long.")
    ext = _EXTENSIONS.get(base_mime(content_type))
    if ext is None:
        raise UnsupportedAudio("This audio format is not supported.")
    return ext


async def transcribe(
    payload: bytes,
    content_type: Optional[str],
    *,
    language: Optional[str] = None,
) -> str:
    if not is_enabled():
        raise TranscriptionNotConfigured()
    ext = validate_audio(payload, content_type)
    s = get_agent_settings()

    url = s.transcription_base_url.rstrip("/") + "/audio/transcriptions"
    version = securo_version()
    headers = {"User-Agent": f"securo/{version}" if version else "securo"}
    key = s.transcription_api_key.strip()
    if key:
        headers["Authorization"] = f"Bearer {key}"

    data = {"model": s.transcription_model, "response_format": "json"}
    hint = language_hint(language)
    if hint:
        data["language"] = hint
    files = {"file": (f"voice.{ext}", payload, base_mime(content_type))}

    try:
        async with _http_client(httpx.Timeout(s.transcription_timeout_seconds, connect=10.0)) as client:
            resp = await client.post(url, headers=headers, data=data, files=files)
    except httpx.HTTPError as exc:
        logger.warning("transcription request failed: %s", exc)
        raise TranscriptionFailed("The transcription service could not be reached.") from exc

    if resp.status_code >= 400:
        logger.warning("transcription server answered %s: %s", resp.status_code, resp.text[:500])
        raise TranscriptionFailed("The transcription service refused the recording.")

    try:
        body = resp.json()
    except ValueError as exc:
        logger.warning("transcription server answered non-JSON: %s", resp.text[:500])
        raise TranscriptionFailed("The transcription service returned an invalid answer.") from exc

    text = body.get("text") if isinstance(body, dict) else None
    if not isinstance(text, str):
        logger.warning("transcription answer has no text field: %s", str(body)[:500])
        raise TranscriptionFailed("The transcription service returned an invalid answer.")
    return text.strip()
