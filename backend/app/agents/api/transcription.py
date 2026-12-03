"""Voice input for the chat: POST a recorded clip, get its text back.

Mounted with the rest of the agents module. It answers 404 while
`AGENTS_TRANSCRIPTION_PROVIDER` is unset, so an instance that never turned
voice input on has no route doing any work. Nothing is persisted: the clip
is read into memory, sent to the configured server and dropped.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status

from app.agents.services import transcription
from app.core.rate_limit import agents_transcription_rate_limit
from app.core.workspace_context import WorkspaceContext, current_writable_workspace

router = APIRouter(prefix="/api/agents", tags=["agents"])

VOICE_INPUT_OFF = "Voice input is not enabled on this instance"


@router.post("/transcriptions", dependencies=[Depends(agents_transcription_rate_limit)])
async def transcribe_clip(
    file: UploadFile = File(...),
    language: Optional[str] = Form(None),
    # The transcript only ever feeds the chat, which is write-gated (see
    # chat.py), so the same gate applies: a viewer has nowhere to send it.
    ctx: WorkspaceContext = Depends(current_writable_workspace),
):
    if not transcription.is_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=VOICE_INPUT_OFF)

    # Read one byte past the cap so an oversized clip is refused without
    # pulling all of it into memory.
    payload = await file.read(transcription.max_bytes() + 1)
    try:
        text = await transcription.transcribe(payload, file.content_type, language=language)
    except transcription.UnsupportedAudio as exc:
        code = (
            status.HTTP_413_CONTENT_TOO_LARGE
            if len(payload) > transcription.max_bytes()
            else status.HTTP_422_UNPROCESSABLE_CONTENT
        )
        raise HTTPException(status_code=code, detail=str(exc)) from exc
    except transcription.TranscriptionNotConfigured as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=VOICE_INPUT_OFF) from exc
    except transcription.TranscriptionFailed as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    return {"text": text}
