"""SSE chat endpoint.

POST /api/agents/{agent_id}/chat with {content, conversation_id?, channel?}.
Returns Server-Sent Events streaming text + tool-call + result events. The
client UI renders deltas as they arrive and replaces tool-call spinners
with summaries when results land.
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import asdict
from typing import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import StreamingResponse

from app.agents.runtime.executor import AgentExecutor, ExecutorEvent, uses_instance_connection
from app.agents.schemas.conversation import SendMessageRequest
from app.agents.services import agent_service, chat_attachments, conversation_service, managed_assistant
from app.core.database import get_async_session
from app.core.rate_limit import agents_chat_rate_limit
from app.core.workspace_context import WorkspaceContext, current_writable_workspace
from app.services import quota_service

router = APIRouter(prefix="/api/agents", tags=["agents"])

logger = logging.getLogger(__name__)

# Sent when the stream breaks on an error the executor did not shape. Its own
# text can carry SQL and its parameters (a failed write mid-stream), so it goes
# to the server log only (task 645).
CHAT_FAILED = "Something went wrong while answering. Try again."


def _format_event(event: ExecutorEvent) -> bytes:
    payload = {k: v for k, v in asdict(event).items() if v is not None}
    return f"event: {event.type}\ndata: {json.dumps(payload, default=str)}\n\n".encode()


# The rate limit is a route dependency so it runs before the response starts
# streaming: once bytes are flowing the status code can no longer be refused.
@router.post("/{agent_id}/chat", dependencies=[Depends(agents_chat_rate_limit)])
async def chat(
    agent_id: uuid.UUID,
    body: SendMessageRequest,
    # Write-gated for what the agent can do on the caller's behalf, not for
    # the conversation row it persists. The tool set reachable from here
    # includes `propose_create_transaction` and its siblings, which write —
    # so a read-only member chatting could create financial data the HTTP
    # API would have refused them.
    #
    # This deliberately also blocks a viewer from *asking* questions, which
    # is a real use case (a read-only accountant reading the books). The way
    # to restore it is to make the tools role-aware so a viewer's session
    # only exposes the reading ones — not to drop this gate, which would
    # bring the write path back with it.
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    agent = await agent_service.get_agent(session, agent_id, ctx.workspace.id)
    if agent is None:
        raise HTTPException(status_code=404, detail="agent not found")
    managed_assistant.refuse_other_agents_on_managed_instance(agent)

    # Files are checked before anything is written or streamed, so a refused
    # one answers with a status and leaves no half-sent message (ADR 0067).
    # Reading a PDF and rendering scanned pages is CPU work: it runs off the
    # event loop so other requests are not held up behind it.
    try:
        attachments = await asyncio.to_thread(chat_attachments.prepare, body.attachments)
    except chat_attachments.AttachmentRefused as exc:
        raise HTTPException(status_code=413 if exc.too_large else 422, detail=str(exc)) from exc

    # Before anything is written and before the stream opens, so a refusal
    # leaves no empty conversation and can still answer 403 (ADR 0053).
    instance_llm = await uses_instance_connection(session, agent)
    await quota_service.check_assistant_message(session, ctx.workspace.id, instance_llm=instance_llm)

    conv = None
    if body.conversation_id:
        conv = await conversation_service.get_conversation(session, body.conversation_id, ctx.workspace.id)
        if conv is None or conv.agent_id != agent_id:
            raise HTTPException(status_code=404, detail="conversation not found")
    if conv is None:
        conv = await conversation_service.create_conversation(
            session,
            workspace_id=ctx.workspace.id,
            user_id=ctx.user_id,
            agent_id=agent_id,
            channel=body.channel,
        )

    executor = AgentExecutor()
    # Read before the stream: once a failed write rolls the session back, the
    # loaded row expires and reading conv.id would raise again in the handler.
    conv_id = conv.id

    async def gen() -> AsyncIterator[bytes]:
        # Send the conversation id immediately so the client can update its URL.
        yield f"event: conversation\ndata: {json.dumps({'conversation_id': str(conv_id)})}\n\n".encode()
        try:
            async for ev in executor.run(
                session=session,
                agent=agent,
                user_id=ctx.user_id,
                workspace_id=ctx.workspace.id,
                conversation_id=conv_id,
                user_message=body.content,
                channel=body.channel,
                page_context=body.page_context,
                instance_llm=instance_llm,
                attachments=attachments,
            ):
                yield _format_event(ev)
        except Exception:  # noqa: BLE001
            logger.exception("Chat stream failed in conversation %s", conv_id)
            yield f"event: error\ndata: {json.dumps({'error_code': 'unknown', 'error_message': CHAT_FAILED})}\n\n".encode()

    return StreamingResponse(gen(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    })
