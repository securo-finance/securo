"""Voice input for the chat (ADR 0066).

`POST /api/agents/transcriptions` takes a recorded clip and answers its text.
It transcribes with the LLM connection a workspace owner picked under
Workspace settings (`/api/agents/voice-input/settings`); until one is picked
voice input is off there, the chat shows no microphone and the route answers
404 without contacting anything. Nothing is persisted: the clip is read into
memory, sent to the connection's server and dropped.
"""
from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.services import transcription
from app.core.database import get_async_session
from app.core.rate_limit import agents_transcription_rate_limit
from app.core.workspace_context import WorkspaceContext, current_workspace, current_writable_workspace

router = APIRouter(prefix="/api/agents", tags=["agents"])

VOICE_INPUT_OFF = "Voice input is not enabled in this workspace"


class VoiceInputStatus(BaseModel):
    enabled: bool
    connection_name: Optional[str] = None
    model: Optional[str] = None


class VoiceInputSettingsRead(BaseModel):
    connection_id: Optional[uuid.UUID] = None
    model: Optional[str] = None


class VoiceInputSettingsUpdate(BaseModel):
    connection_id: Optional[uuid.UUID] = None
    model: Optional[str] = Field(default=None, max_length=120)


def _require_available() -> None:
    if not transcription.voice_input_available():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=VOICE_INPUT_OFF)


@router.get("/voice-input/status", response_model=VoiceInputStatus)
async def voice_input_status(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Whether the chat shows the microphone in this workspace."""
    target = await transcription.resolve(session, ctx.workspace.id)
    if target is None:
        return VoiceInputStatus(enabled=False)
    return VoiceInputStatus(enabled=True, connection_name=target.connection_name, model=target.model)


@router.get("/voice-input/settings", response_model=VoiceInputSettingsRead)
async def get_voice_input_settings(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    _require_available()
    ctx.require_owner()
    row = await transcription.get_workspace_settings(session, ctx.workspace.id)
    return VoiceInputSettingsRead(
        connection_id=row.connection_id if row else None,
        model=row.model if row else None,
    )


@router.put("/voice-input/settings", response_model=VoiceInputSettingsRead)
async def update_voice_input_settings(
    data: VoiceInputSettingsUpdate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    _require_available()
    ctx.require_owner()
    try:
        row = await transcription.save_workspace_settings(
            session, ctx.workspace.id, ctx.user_id, connection_id=data.connection_id, model=data.model,
        )
    except LookupError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Connection not found") from None
    except (transcription.ConnectionCannotTranscribe, transcription.ModelRequired) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None
    return VoiceInputSettingsRead(connection_id=row.connection_id, model=row.model)


@router.post("/transcriptions", dependencies=[Depends(agents_transcription_rate_limit)])
async def transcribe_clip(
    request: Request,
    # The transcript only ever feeds the chat, which is write-gated (see
    # chat.py), so the same gate applies: a viewer has nowhere to send it.
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    # The clip is the raw request body, typed by Content-Type. It is read from
    # the stream into memory and nowhere else (a multipart upload would roll
    # over to a temporary file on disk past a size), stopping one byte past
    # the cap so an oversized clip is refused without reading the rest.
    cap = transcription.max_bytes()
    buf = bytearray()
    async for chunk in request.stream():
        # Only what still fits under cap + 1: a large chunk is not kept whole.
        buf.extend(chunk[: cap + 1 - len(buf)])
        if len(buf) > cap:
            break
    payload = bytes(buf)
    try:
        text = await transcription.transcribe(session, ctx.workspace.id, payload, request.headers.get("content-type"))
    except transcription.TranscriptionNotConfigured as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=VOICE_INPUT_OFF) from exc
    except transcription.UnsupportedAudio as exc:
        code = (
            status.HTTP_413_CONTENT_TOO_LARGE
            if len(payload) > transcription.max_bytes()
            else status.HTTP_422_UNPROCESSABLE_CONTENT
        )
        raise HTTPException(status_code=code, detail=str(exc)) from exc
    except transcription.TranscriptionFailed as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    return {"text": text}
