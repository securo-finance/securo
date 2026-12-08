"""The assistant's part in the first-run conversation.

Two calls, both over the deterministic tree (`onboarding_service`):
- reading one sentence the person wrote into the tree's own ids, so the
  conversation can skip the questions it already has answers to;
- speaking first once the conversation ends: a short message about their
  first finding, saved as the opening of a chat, with the proposals the
  finding calls for as the chat's own cards.

The assistant decides nothing the tree could not: the answers it reads are
checked against the catalog, and the proposals are computed, not invented.
Neither call counts against the account's assistant messages: no message of
the person's is sent, and the opening is the app's, like a title.
"""

import json
from decimal import Decimal
import logging
import uuid
from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.models.agent import Agent
from app.agents.services import agent_service, conversation_service, first_look_service, managed_assistant
from app.core.auth import current_active_user
from app.core.database import get_async_session
from app.core.rate_limit import agents_chat_rate_limit
from app.core.workspace_context import WorkspaceContext, current_writable_workspace
from app.models.user import User
from app.models.workspace import Workspace
from app.services import onboarding_discovery_service, onboarding_service
from app.services.document_reader import ReaderError, parse_json_object

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/agents/onboarding", tags=["agents"])


async def _assistant(session: AsyncSession, ctx: WorkspaceContext) -> Optional[Agent]:
    """The workspace's assistant, as the chat panel would open it."""
    if managed_assistant.managed_assistant_enabled():
        return await managed_assistant.ensure_managed_assistant(
            session, ctx.workspace.id, ctx.workspace.created_by_user_id or ctx.user_id
        )
    return await agent_service.get_default_agent(session, ctx.workspace.id)


async def _ask(session: AsyncSession, agent: Agent, system: str, user: str, *, max_tokens: int) -> str:
    from app.agents.providers.base import ChatMessage
    from app.agents.runtime.executor import _provider_and_model_for

    provider, model = await _provider_and_model_for(session, agent)
    if not model:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "no_model"})
    response = await provider.chat(
        [ChatMessage(role="system", content=system), ChatMessage(role="user", content=user)],
        model=model,
        temperature=0.2,
        max_tokens=max_tokens,
    )
    content = (response.content or "").strip()
    for marker in ("</think>", "</reasoning>"):
        if marker in content:
            content = content.split(marker, 1)[1].strip()
    return content


def _language(user: User) -> str:
    prefs = user.preferences if isinstance(user.preferences, dict) else {}
    return str(prefs.get("language") or "en")


# --- Reading a sentence ---------------------------------------------------------


class InterpretRequest(BaseModel):
    text: str = Field(min_length=2, max_length=500)
    #: When already answered in the conversation; the sentence then only
    #: picks intents among that audience's.
    audience: Optional[str] = Field(default=None, max_length=20)


class InterpretResult(BaseModel):
    audience: Optional[str] = None
    intents: list[str] = Field(default_factory=list)
    branch: dict[str, str] = Field(default_factory=dict)


_INTERPRET_PROMPT = """You map what a person wrote about their money into a fixed list of ids.
Reply with ONE JSON object and nothing else:
{{"audience": <one of {audiences} or null>, "intents": [<at most {max_intents} ids from the audience's list, most important first>], "branch": {{<question>: <answer id>}}}}
Intents by audience: {intents}
Follow-up questions of each intent, with their answer ids: {branches}
Only answer a follow-up question of the FIRST intent, and only when the text says it. Use ids exactly as listed. When unsure, leave it out.{fixed}"""


def _clean(raw: dict, fixed_audience: Optional[str]) -> InterpretResult:
    """Keep only what the tree offers; drop anything else the model said."""
    catalog = onboarding_service
    audience = fixed_audience or raw.get("audience")
    if audience not in catalog.AUDIENCES:
        return InterpretResult()
    offered = catalog.INTENTS[audience]
    given_intents = raw.get("intents")
    strings = [i for i in given_intents if isinstance(i, str)] if isinstance(given_intents, list) else []
    intents = [i for i in dict.fromkeys(strings) if i in offered]
    intents = intents[: catalog.MAX_INTENTS]
    branch: dict[str, str] = {}
    questions = catalog.BRANCHES.get(intents[0], {}) if intents else {}
    given = raw.get("branch")
    raw_branch: dict = given if isinstance(given, dict) else {}
    for key, value in raw_branch.items():
        if key in questions and isinstance(value, str) and value in questions[key]:
            branch[key] = value
    return InterpretResult(audience=audience, intents=intents, branch=branch)


@router.post("/interpret", response_model=InterpretResult, dependencies=[Depends(agents_chat_rate_limit)])
async def interpret(
    body: InterpretRequest,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """The tree's ids for a sentence. Empty when nothing in it maps; 404 when
    the workspace has no assistant, 502 when its model does not answer."""
    agent = await _assistant(session, ctx)
    if agent is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "no_assistant"})
    fixed = body.audience if body.audience in onboarding_service.AUDIENCES else None
    catalog = onboarding_service.catalog()
    system = _INTERPRET_PROMPT.format(
        audiences=json.dumps(catalog["audiences"]),
        max_intents=catalog["max_intents"],
        intents=json.dumps(catalog["intents"]),
        branches=json.dumps(catalog["branches"]),
        fixed=f'\nThe audience is already known: "{fixed}".' if fixed else "",
    )
    try:
        content = await _ask(session, agent, system, body.text, max_tokens=200)
        raw = parse_json_object(content)
    except HTTPException:
        raise
    except ReaderError:
        return InterpretResult(audience=fixed)
    except Exception as exc:  # noqa: BLE001 (any provider failure reads as "not now")
        logger.warning("onboarding interpret failed: %s", exc)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail={"code": "assistant_unavailable"}) from exc
    return _clean(raw if isinstance(raw, dict) else {}, fixed)


# --- One follow-up question ----------------------------------------------------


def _suggestion(raw: object) -> Optional["FollowUpSuggestion"]:
    """One tappable answer, as the model gave it (a label, or a label and an
    amount); anything malformed or an amount that is not a positive number
    keeps the label alone or is dropped."""
    if isinstance(raw, str):
        label, value = raw, None
    elif isinstance(raw, dict) and isinstance(raw.get("label"), str):
        label, value = raw["label"], raw.get("value")
    else:
        return None
    label = label.strip()[:60]
    if not label:
        return None
    amount: Optional[Decimal] = None
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < 1_000_000_000:
        amount = Decimal(str(value)).quantize(Decimal("0.01"))
    return FollowUpSuggestion(label=label, value=amount)


class FollowUpRequest(BaseModel):
    audience: str = Field(max_length=20)
    intents: list[str] = Field(default_factory=list, max_length=onboarding_service.MAX_INTENTS)
    branch: dict[str, str] = Field(default_factory=dict, max_length=3)


class FollowUpSuggestion(BaseModel):
    label: str
    #: For an amount question, the amount this answer stands for, in the
    #: workspace's currency.
    value: Optional[Decimal] = None


class FollowUpRead(BaseModel):
    #: Null when the answers already say enough: no question then.
    question: Optional[str] = None
    #: Short answers to offer as taps; the person may also write their own.
    suggestions: list[FollowUpSuggestion] = Field(default_factory=list)


_FOLLOW_UP_PROMPT = """You help set up a personal finance app for someone who just said what they want.
Decide whether ONE more short question would clearly help tailor their setup (an amount, a date, what matters most). If what they said is enough, do not ask.
Reply with ONE JSON object and nothing else, in the language "{language}":
{{"question": <one short question, or null>, "suggestions": [<2 to 4 answers they could tap: {{"label": <under 40 characters>, "value": <for a question about an amount, one representative number in {currency} (the middle of a range), else null>}}>]}}
When they want to save for something, the useful question is usually what it costs.
Never ask for passwords, bank details, documents or anyone else's data. Never ask something already answered.
What they said: {said}"""


@router.post("/follow-up", response_model=FollowUpRead, dependencies=[Depends(agents_chat_rate_limit)])
async def follow_up(
    body: FollowUpRequest,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_async_session),
):
    """At most one question the assistant would ask next, with answers to tap.

    Never required: an empty answer (no question) when the answers say enough,
    when the model's reply is not usable, or when it fails.
    """
    answers = onboarding_service.validate(body.audience, body.intents, body.branch)
    if not answers.intents:
        return FollowUpRead()
    agent = await _assistant(session, ctx)
    if agent is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "no_assistant"})
    said = {"audience": answers.audience, "intents": list(answers.intents), "answers": answers.branch}
    system = _FOLLOW_UP_PROMPT.format(
        language=_language(user), currency=ctx.workspace.default_currency, said=json.dumps(said)
    )
    try:
        raw = parse_json_object(await _ask(session, agent, system, "Your JSON:", max_tokens=200))
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 (a follow-up is optional: any failure means none)
        logger.warning("onboarding follow-up failed: %s", exc)
        return FollowUpRead()
    question = raw.get("question") if isinstance(raw, dict) else None
    if not isinstance(question, str) or not question.strip():
        return FollowUpRead()
    given = raw.get("suggestions") if isinstance(raw, dict) else None
    suggestions = [s for s in (_suggestion(g) for g in given) if s][:4] if isinstance(given, list) else []
    return FollowUpRead(question=question.strip()[:200], suggestions=suggestions)


# --- Speaking first -------------------------------------------------------------


class GreetingRead(BaseModel):
    agent_id: uuid.UUID
    conversation_id: uuid.UUID


_GREETING_PROMPT = """You are the person's finance assistant in Securo, speaking FIRST, right after they told you what they want.
Write 2 to 4 short sentences in the language "{language}", plain text, no headings, no lists.
- Start from what they want ({intents}{branch}).
- Who it is for: {audience}. For a couple or family, speak to both of them and suggest inviting the partner so they share the same numbers, each with their own login (the first steps on the dashboard have it). For a business where several people spend, suggest inviting them the same way.
- If there is a finding, state its number exactly as given and what it means for them. Never invent a number.
- If there is no data yet, say what you will tell them once their accounts or a statement are in.
- If proposals are listed, end by offering them in one question; the app shows a button for each.
Facts: {facts}"""


class GreetingRequest(BaseModel):
    #: The conversation's last words, in the person's language, kept as the
    #: chat's first message: where to find the assistant from now on. Written
    #: by the app, not by the model.
    sign_off: Optional[str] = Field(default=None, max_length=500)
    #: The chat's name in the conversations list, in the person's language;
    #: written by the app, like the sign-off.
    title: Optional[str] = Field(default=None, max_length=200)


async def _opening(session: AsyncSession, ctx: WorkspaceContext, user: User, agent: Agent, record: dict):
    """The model's opening about the first finding, and the proposals it offers;
    no text when the model does not answer."""
    language = _language(user)
    discovery = await onboarding_discovery_service.discover(session, ctx.workspace, ctx.user_id)
    proposals = onboarding_discovery_service.proposals(
        discovery, language, record, currency=ctx.workspace.default_currency
    )
    facts: dict = {
        "state": discovery["state"],
        "finding": {k: v for k, v in (discovery.get("finding") or {}).items() if k != "category_id"} or None,
        "proposals": [p["proposed"] | {"kind": p["kind"]} for p in proposals],
    }
    branch = record.get("branch") or {}
    notes = [n for n in record.get("notes") or [] if isinstance(n, dict)]
    if notes:
        facts["they_also_said"] = [{"question": n.get("question"), "answer": n.get("answer")} for n in notes]
    people = (record.get("branch") or {}).get("people")
    audience = record.get("audience") or "personal"
    system = _GREETING_PROMPT.format(
        audience=f"{audience}" + (f" (people spending: {people})" if people else ""),
        language=language,
        intents=", ".join(record["intents"]),
        branch=f"; {', '.join(f'{k}: {v}' for k, v in branch.items())}" if branch else "",
        facts=json.dumps(facts, ensure_ascii=False, default=str),
    )
    try:
        # Room for a model that reasons before it writes; the prompt keeps the
        # text itself to a few sentences.
        text = await _ask(session, agent, system, "Write the opening message now.", max_tokens=2000)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 (the opening is a bonus: any failure means none)
        logger.warning("onboarding greeting failed: %s", exc)
        return None, []
    return (text or None), proposals


@router.post("/greeting", response_model=GreetingRead, dependencies=[Depends(agents_chat_rate_limit)])
async def greeting(
    body: GreetingRequest = Body(default_factory=GreetingRequest),
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Open the chat the conversation hands over to: its sign-off, then the
    assistant's own opening about their finding, with the proposals it calls for.

    Without intents, or when the model does not answer, the chat opens with the
    sign-off alone; with no sign-off either there is nothing to open: 404 when
    nothing was answered or the workspace has no assistant, 502 when the model
    did not answer.
    """
    record = ctx.workspace.onboarding if isinstance(ctx.workspace.onboarding, dict) else None
    has_intents = bool(record and record.get("intents"))
    sign_off = (body.sign_off or "").strip()
    if not has_intents and not sign_off:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "no_answers"})
    agent = await _assistant(session, ctx)
    if agent is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "no_assistant"})

    text, proposals = await _opening(session, ctx, user, agent, record) if has_intents and record else (None, [])
    if not text and not sign_off:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail={"code": "assistant_unavailable"})

    conversation = await conversation_service.create_conversation(
        session,
        workspace_id=ctx.workspace.id,
        user_id=ctx.user_id,
        agent_id=agent.id,
        title=(body.title or "").strip() or None,
    )
    if sign_off:
        await conversation_service.append_message(
            session, conversation_id=conversation.id, role="assistant", content=sign_off
        )
    if text:
        calls = [
            # Unique per conversation: the chat remembers an applied card by this id.
            {"id": f"onboarding_{conversation.id.hex}_{i}", "name": f"propose_{p['kind']}", "arguments": {}}
            for i, p in enumerate(proposals)
        ]
        await conversation_service.append_message(
            session, conversation_id=conversation.id, role="assistant", content=text, tool_calls=calls or None
        )
        for call, proposal in zip(calls, proposals):
            await conversation_service.append_message(
                session,
                conversation_id=conversation.id,
                role="tool",
                content=json.dumps(proposal, default=str),
                tool_result={"tool_call_id": call["id"], "name": call["name"], "data": proposal, "ok": True},
            )
    # The chat the assistant comes back to with its first look at their
    # numbers, once they land (ADR 0078).
    # Merged into the record as it is now, under a row lock: a first look that
    # finished meanwhile keeps its done mark.
    if record is not None:
        current = await session.scalar(
            select(Workspace).where(Workspace.id == ctx.workspace.id).with_for_update()
            .execution_options(populate_existing=True)
        )
        if current is not None:
            now = current.onboarding if isinstance(current.onboarding, dict) else {}
            current.onboarding = {**now, first_look_service.CONVERSATION_KEY: str(conversation.id)}
    await session.commit()
    return GreetingRead(agent_id=agent.id, conversation_id=conversation.id)
