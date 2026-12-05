"""SSE chat endpoint.

POST /api/agents/{agent_id}/chat with {content, conversation_id?, channel?}.
Returns Server-Sent Events streaming text + tool-call + result events. The
client UI renders deltas as they arrive and replaces tool-call spinners
with summaries when results land.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from typing import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import StreamingResponse

from app.agents.runtime import runs
from app.agents.runtime.executor import uses_instance_connection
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
CHAT_FAILED = runs.CHAT_FAILED
STILL_ANSWERING = "The agent is still answering in this conversation"


# The rate limit is a route dependency so it runs before the response starts
# streaming: once bytes are flowing the status code can no longer be refused.
@router.post("/{agent_id}/chat", dependencies=[Depends(agents_chat_rate_limit)])
async def chat(
    agent_id: uuid.UUID,
    body: SendMessageRequest,
    request: Request,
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
        if conv.channel == "routine":
            # Asking about a routine's report: from now on an ordinary
            # conversation, in the chat list (ADR 0070).
            conv.channel = body.channel or "web"
            await session.commit()
    if conv is None:
        conv = await conversation_service.create_conversation(
            session,
            workspace_id=ctx.workspace.id,
            user_id=ctx.user_id,
            agent_id=agent_id,
            channel=body.channel,
        )

    # Read before anything else can expire it.
    conv_id = conv.id

    # The answer runs on its own (ADR 0068): this request only follows it,
    # so a browser that goes away no longer stops the agent.
    try:
        run_id = await runs.start_run(
            conversation_id=conv_id,
            workspace_id=ctx.workspace.id,
            user_id=ctx.user_id,
            trigger="chat",
            agent_id=agent_id,
            label=body.content.strip() or ", ".join(m["name"] for m in attachments.meta),
            execute=runs.chat_executor(
                agent_id=agent_id,
                workspace_id=ctx.workspace.id,
                user_id=ctx.user_id,
                conversation_id=conv_id,
                user_message=body.content,
                channel=body.channel,
                page_context=body.page_context,
                instance_llm=instance_llm,
                attachments=attachments,
                # The request's row-security scope, carried to the run's session.
                bind_user_id=None if getattr(request.state, "access_token", None) else ctx.user_id,
            ),
        )
    except runs.RunAlreadyGoing as exc:
        raise HTTPException(status_code=409, detail=STILL_ANSWERING) from exc

    async def gen() -> AsyncIterator[bytes]:
        async for entry_id, payload in runs.follow(run_id):
            yield runs.sse(entry_id, payload)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    })
