from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.models.conversation import Conversation, Message


async def list_conversations(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    agent_id: Optional[uuid.UUID] = None,
    limit: int = 50,
) -> list[Conversation]:
    # A routine's run writes in a conversation of its own, out of the list
    # until someone asks about it (ADR 0070).
    q = select(Conversation).where(Conversation.workspace_id == workspace_id, Conversation.channel != "routine")
    if agent_id:
        q = q.where(Conversation.agent_id == agent_id)
    q = q.order_by(Conversation.updated_at.desc()).limit(limit)
    return list((await session.execute(q)).scalars().all())


async def get_conversation(
    session: AsyncSession, conversation_id: uuid.UUID, workspace_id: uuid.UUID
) -> Optional[Conversation]:
    return (await session.execute(
        select(Conversation).where(
            Conversation.id == conversation_id,
            Conversation.workspace_id == workspace_id,
        )
    )).scalar_one_or_none()


async def create_conversation(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    agent_id: uuid.UUID,
    channel: str = "web",
    title: Optional[str] = None,
) -> Conversation:
    conv = Conversation(
        workspace_id=workspace_id,
        user_id=user_id,
        agent_id=agent_id,
        channel=channel,
        title=title,
    )
    session.add(conv)
    await session.commit()
    await session.refresh(conv)
    return conv


async def delete_conversation(
    session: AsyncSession, conversation_id: uuid.UUID, workspace_id: uuid.UUID
) -> bool:
    conv = await get_conversation(session, conversation_id, workspace_id)
    if conv is None:
        return False
    await session.delete(conv)
    await session.commit()
    return True


async def list_messages(
    session: AsyncSession, conversation_id: uuid.UUID, limit: int = 200
) -> list[Message]:
    # Newest `limit` messages, returned in ascending ordinal order. Ordering
    # ascending BEFORE applying the limit pinned the window to the start of
    # the conversation: once a thread outgrew the executor's replay budget,
    # the model never received the newest user turn and kept re-answering
    # the last question inside the stale window.
    q = (
        select(Message)
        .where(Message.conversation_id == conversation_id)
        .order_by(Message.ordinal.desc())
        .limit(limit)
    )
    rows = list((await session.execute(q)).scalars().all())
    rows.reverse()
    return rows


async def append_message(
    session: AsyncSession,
    *,
    conversation_id: uuid.UUID,
    role: str,
    content: Optional[str] = None,
    tool_calls: Optional[list[Any]] = None,
    tool_result: Optional[dict[str, Any]] = None,
    citations: Optional[list[Any]] = None,
    attachments: Optional[list[Any]] = None,
    input_tokens: Optional[int] = None,
    output_tokens: Optional[int] = None,
    instance_llm: bool = False,
    commit: bool = True,
) -> Message:
    """Append a message. With `commit=False` it is only flushed, so a caller
    writing several messages and its own state can commit them together."""
    next_ord = (await session.execute(
        select(func.coalesce(func.max(Message.ordinal), 0) + 1).where(
            Message.conversation_id == conversation_id
        )
    )).scalar_one()
    msg = Message(
        conversation_id=conversation_id,
        ordinal=int(next_ord),
        role=role,
        content=content,
        tool_calls=tool_calls,
        tool_result=tool_result,
        citations=citations,
        attachments=attachments,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        instance_llm=instance_llm,
    )
    session.add(msg)
    if not commit:
        await session.flush()
        return msg
    await session.commit()
    await session.refresh(msg)
    return msg


async def update_title_if_empty(
    session: AsyncSession, conversation_id: uuid.UUID, candidate: str
) -> None:
    conv = (await session.execute(
        select(Conversation).where(Conversation.id == conversation_id)
    )).scalar_one_or_none()
    if conv is None or conv.title:
        return
    conv.title = (candidate or "").strip()[:200] or None
    await session.commit()


async def update_title(
    session: AsyncSession, conversation_id: uuid.UUID, workspace_id: uuid.UUID, title: str
) -> Optional[Conversation]:
    """Always overwrites the title (used by the rename UI and by the
    LLM-generated title endpoint). Returns the updated row, or None if
    not found / not in this workspace."""
    conv = await get_conversation(session, conversation_id, workspace_id)
    if conv is None:
        return None
    conv.title = (title or "").strip()[:200] or None
    await session.commit()
    await session.refresh(conv)
    return conv


async def unread_conversations(
    session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID,
) -> list[tuple[Conversation, datetime]]:
    """The person's conversations with an answer they have not seen: an
    assistant message with text, written after they last read it. Newest
    answer first."""
    last_answer = func.max(Message.created_at).label("last_answer")
    q = (
        select(Conversation, last_answer)
        .join(Message, Message.conversation_id == Conversation.id)
        .where(
            Conversation.workspace_id == workspace_id,
            Conversation.user_id == user_id,
            # A routine's report is told by its notification, not here.
            Conversation.channel != "routine",
            Message.role == "assistant",
            Message.content.is_not(None),
            Message.content != "",
            Message.ordinal > Conversation.last_read_ordinal,
        )
        .group_by(Conversation.id)
        .order_by(last_answer.desc())
    )
    return [(conv, at) for conv, at in (await session.execute(q)).all()]


async def mark_read(
    session: AsyncSession, conversation: Conversation, through: Optional[uuid.UUID] = None
) -> bool:
    """Mark the conversation read up to the message `through` (the last one
    the chat showed), so an answer finished since, elsewhere, stays unread.
    Without it, everything so far is read. Never moves the mark back.
    False when `through` is not a message of this conversation."""
    where = [Message.conversation_id == conversation.id]
    if through is not None:
        where.append(Message.id == through)
    mark = (await session.execute(select(func.max(Message.ordinal)).where(*where))).scalar_one_or_none()
    if mark is None:
        return through is None
    # One conditional UPDATE: overlapping receipts can only move it forward.
    await session.execute(
        update(Conversation)
        .where(Conversation.id == conversation.id, Conversation.last_read_ordinal < mark)
        .values(last_read_ordinal=mark)
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    return True
