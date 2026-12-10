"""Speech to text for the chat's voice input (ADR 0066).

The browser records a short clip and posts it; this module sends it to the
transcription endpoint of the LLM connection the workspace owner picked in
the workspace settings, and returns the text, which the chat puts in the
message box for the person to review before sending. Nothing is stored: the
audio lives in memory for the length of one request.

Only OpenAI-shaped connections can transcribe (`POST {base}/audio/
transcriptions`, multipart `file` + `model`): the `openai` kind, and
`openai_compatible`, which covers Groq and the self-hosted servers
(speaches, LocalAI, whisper.cpp's server). A connection pointing at one on
your own network keeps the audio there.
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Optional

import httpx
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependency_metrics import observe_dependency
from app.core.app_version import securo_version
from app.core.config import get_settings
from app.models.voice_input import WorkspaceVoiceInputSettings

logger = logging.getLogger(__name__)

# Connection kinds with an OpenAI-shaped transcription endpoint. Ollama and
# Anthropic have none.
TRANSCRIBING_KINDS = frozenset({"openai", "openai_compatible"})
OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "whisper-1"

# A spoken chat message is well under 1 MB; the cap keeps a stuck recorder
# from uploading minutes of audio.
MAX_FILE_SIZE_MB = 10
TIMEOUT_SECONDS = 60.0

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


class TranscriptionNotConfigured(Exception):
    """Voice input is off in this workspace."""


class UnsupportedAudio(ValueError):
    """The clip's type or size is refused before anything is sent."""


class TranscriptionFailed(Exception):
    """The transcription server refused or could not be reached.

    The message is safe to show; the server's own answer goes to the log
    only, since it can echo request details.
    """


class ConnectionCannotTranscribe(ValueError):
    """The picked connection's provider has no transcription endpoint."""


class ModelRequired(ValueError):
    """An OpenAI-compatible server needs its transcription model named."""


@dataclass
class ResolvedTranscriber:
    base_url: str
    api_key: str
    model: str
    connection_id: uuid.UUID
    connection_name: str


def voice_input_available() -> bool:
    """Voice input is part of the agents module, and like document reading it
    reads with a connection of one's own, which a managed instance does not
    offer (ADR 0064)."""
    from app.core.feature_flags import feature_flag

    return feature_flag("AGENTS_ENABLED") and not get_settings().managed_instance


def _http_client(timeout: httpx.Timeout) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout)


def max_bytes() -> int:
    return MAX_FILE_SIZE_MB * 1024 * 1024


def base_mime(content_type: Optional[str]) -> str:
    """`audio/webm;codecs=opus` -> `audio/webm`."""
    return (content_type or "").split(";", 1)[0].strip().lower()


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


# ---------------------------------------------------------------------------
# Workspace settings
# ---------------------------------------------------------------------------


async def get_workspace_settings(
    session: AsyncSession, workspace_id: uuid.UUID
) -> Optional[WorkspaceVoiceInputSettings]:
    return (
        await session.execute(
            select(WorkspaceVoiceInputSettings).where(WorkspaceVoiceInputSettings.workspace_id == workspace_id)
        )
    ).scalar_one_or_none()


async def _connection(session: AsyncSession, connection_id: uuid.UUID):
    from app.agents.models.connection import LlmConnection

    return (
        await session.execute(select(LlmConnection).where(LlmConnection.id == connection_id))
    ).scalar_one_or_none()


async def resolve(session: AsyncSession, workspace_id: uuid.UUID) -> Optional[ResolvedTranscriber]:
    """The connection and model this workspace transcribes with, or None."""
    if not voice_input_available():
        return None
    row = await get_workspace_settings(session, workspace_id)
    if row is None or row.connection_id is None:
        return None
    conn = await _connection(session, row.connection_id)
    if conn is None or conn.kind not in TRANSCRIBING_KINDS:
        return None
    # A connection whose owner left the workspace no longer serves it: the
    # key is theirs, not the workspace's. Same rule as document reading.
    from app.services.document_ai_settings_service import _is_member

    if not await _is_member(session, workspace_id, conn.user_id):
        return None
    base = (conn.base_url or "").strip() or (OPENAI_BASE_URL if conn.kind == "openai" else "")
    if not base:
        return None
    from app.agents.providers.openai import normalize_openai_base_url
    from app.agents.services.crypto import decrypt

    return ResolvedTranscriber(
        base_url=normalize_openai_base_url(base),
        api_key=decrypt(conn.api_key_encrypted) or "",
        model=(row.model or "").strip() or DEFAULT_MODEL,
        connection_id=conn.id,
        connection_name=conn.name,
    )


async def save_workspace_settings(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    connection_id: Optional[uuid.UUID],
    model: Optional[str],
) -> WorkspaceVoiceInputSettings:
    """Pick one of the user's own connections for the workspace (None: off)."""
    if connection_id is not None:
        conn = await _connection(session, connection_id)
        if conn is None or conn.user_id != user_id:
            raise LookupError("Connection not found")
        if conn.kind not in TRANSCRIBING_KINDS:
            raise ConnectionCannotTranscribe("This connection cannot transcribe audio")
        # `whisper-1` is a safe default on OpenAI only; a self-hosted server
        # names its models its own way.
        if conn.kind == "openai_compatible" and not (model or "").strip():
            raise ModelRequired("Name the transcription model this provider serves")
    row = await get_workspace_settings(session, workspace_id)
    if row is None:
        row = WorkspaceVoiceInputSettings(workspace_id=workspace_id)
        session.add(row)
    row.connection_id = connection_id
    row.model = (model or "").strip() or None
    row.updated_by_user_id = user_id
    await session.commit()
    await session.refresh(row)
    return row


async def delete_workspace_settings(session: AsyncSession, workspace_id: uuid.UUID) -> None:
    await session.execute(
        delete(WorkspaceVoiceInputSettings).where(WorkspaceVoiceInputSettings.workspace_id == workspace_id)
    )
    await session.commit()


# ---------------------------------------------------------------------------
# Transcription
# ---------------------------------------------------------------------------


@observe_dependency("audio", "transcribe")
async def transcribe(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    payload: bytes,
    content_type: Optional[str],
) -> str:
    target = await resolve(session, workspace_id)
    if target is None:
        raise TranscriptionNotConfigured()
    ext = validate_audio(payload, content_type)

    url = target.base_url.rstrip("/") + "/audio/transcriptions"
    version = securo_version()
    headers = {"User-Agent": f"securo/{version}" if version else "securo"}
    if target.api_key:
        headers["Authorization"] = f"Bearer {target.api_key}"

    # No `language`: the server detects it. The person's interface language is
    # no hint of the one they speak, and Whisper told the wrong one translates
    # into it instead of transcribing.
    data = {"model": target.model, "response_format": "json"}
    files = {"file": (f"voice.{ext}", payload, base_mime(content_type))}

    try:
        async with _http_client(httpx.Timeout(TIMEOUT_SECONDS, connect=10.0)) as client:
            resp = await client.post(url, headers=headers, data=data, files=files)
    except httpx.HTTPError as exc:
        # The exception's type only: its text can carry the request.
        logger.warning("transcription request failed: %s", type(exc).__name__)
        raise TranscriptionFailed("The transcription service could not be reached.") from exc

    if resp.status_code >= 400:
        # Status only: a provider's error body can echo the key or account details.
        logger.warning("transcription server answered %s", resp.status_code)
        raise TranscriptionFailed("The transcription service refused the recording.")

    try:
        body = resp.json()
    except ValueError as exc:
        logger.warning("transcription server answered %s with a body that is not JSON", resp.status_code)
        raise TranscriptionFailed("The transcription service returned an invalid answer.") from exc

    text = body.get("text") if isinstance(body, dict) else None
    if not isinstance(text, str):
        logger.warning("transcription server answered %s with no text field", resp.status_code)
        raise TranscriptionFailed("The transcription service returned an invalid answer.")
    return text.strip()
