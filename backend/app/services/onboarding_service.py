"""The first-run conversation: who a workspace is for, what the person wants
from it first, and one follow-up question.

The tree is closed and deterministic: every audience, intent and answer is an
id from the catalog below, and the frontend owns the words. The assistant, when
a workspace has one, may read a sentence and pick from the same ids
(`onboarding_interpret`), but it never adds an option or decides anything the
tree could not.

What the answers do, in order of reach:
- they are kept on the workspace (`Workspace.onboarding`) and go into the
  assistant's context, so it knows what the person is after;
- they order and word the first steps on the dashboard;
- "business" on a personal workspace opens a business workspace next to it,
  when the account may have one (quotas on a managed instance).
Nothing here creates a goal, a budget or any other figure: those are offered
to confirm, never applied.
"""

import uuid
from dataclasses import dataclass
from decimal import Decimal
from datetime import datetime, timezone
from typing import Optional

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User
from app.models.workspace import WORKSPACE_ACTIVE, Workspace
from app.services import quota_service

AUDIENCES = ("personal", "couple", "business")

#: The intents each audience is offered, in the order they are shown.
INTENTS: dict[str, tuple[str, ...]] = {
    "personal": ("debt", "spending", "reserve", "dream", "investments"),
    "couple": ("debt", "spending", "reserve", "dream", "investments", "household"),
    "business": ("separate_money", "cash_flow", "get_paid", "expenses"),
}

#: The follow-up question of each intent: its questions and their answers.
#: Most intents ask one thing; a dream asks what and when.
BRANCHES: dict[str, dict[str, tuple[str, ...]]] = {
    "debt": {"weight": ("card", "overdraft", "loan")},
    "spending": {"cap": ("yes", "not_yet")},
    "reserve": {"months": ("3", "6", "12")},
    "dream": {"what": ("trip", "home", "car", "other"), "when": ("6m", "1y", "2y")},
    "investments": {"where": ("broker", "treasury", "bank", "crypto", "none")},
    "household": {"split": ("half", "income", "joint")},
    "separate_money": {"own_account": ("yes", "not_yet")},
    "cash_flow": {"receive": ("transfer", "slip", "card", "invoice")},
    "get_paid": {"issue": ("here", "elsewhere")},
    "expenses": {"people": ("me", "few", "many")},
}

#: Where the person said their numbers come from, the conversation's last
#: question: a bank connection, a statement, or later from the dashboard.
NUMBERS = ("accounts", "import", "dashboard")

MAX_INTENTS = 2
#: Free answers to the assistant's follow-up questions, kept as said.
MAX_NOTES = 2
MAX_NOTE_LENGTH = 300


class OnboardingError(HTTPException):
    def __init__(self, code: str, message: str, status_code: int = 422) -> None:
        super().__init__(status_code=status_code, detail={"code": code, "message": message})


@dataclass(frozen=True)
class Answers:
    audience: str
    intents: tuple[str, ...]
    branch: dict[str, str]
    #: The assistant's follow-up questions, what the person answered and,
    #: for an amount picked from its suggestions, that amount.
    notes: tuple[tuple[str, str, Optional[Decimal]], ...] = ()
    #: One of NUMBERS; orders the first steps (a bank connection comes first).
    numbers: Optional[str] = None


def validate(
    audience: str,
    intents: list[str],
    branch: dict[str, str],
    notes: Optional[list[tuple[str, str, Optional[Decimal]]]] = None,
    numbers: Optional[str] = None,
) -> Answers:
    """The answers, if every id is one the tree offers; refused otherwise.

    The follow-up belongs to the first intent; a partial answer is kept (the
    person may skip a question), an answer the question does not have is not.
    """
    if audience not in AUDIENCES:
        raise OnboardingError("unknown_audience", f"Unknown audience: {audience}")
    offered = INTENTS[audience]
    unique = tuple(dict.fromkeys(intents))
    if len(unique) > MAX_INTENTS:
        raise OnboardingError("too_many_intents", f"Pick at most {MAX_INTENTS} intents.")
    for intent in unique:
        if intent not in offered:
            raise OnboardingError("unknown_intent", f"{intent} is not offered for {audience}.")
    questions = BRANCHES.get(unique[0], {}) if unique else {}
    for key, value in branch.items():
        if key not in questions or value not in questions[key]:
            raise OnboardingError("unknown_answer", f"{key}={value} is not an answer here.")
    if numbers is not None and numbers not in NUMBERS:
        raise OnboardingError("unknown_numbers", f"{numbers} is not where numbers come from.")
    kept = tuple(
        (q.strip()[:MAX_NOTE_LENGTH], a.strip()[:MAX_NOTE_LENGTH], v if v is not None and v > 0 else None)
        for q, a, v in (notes or [])[:MAX_NOTES]
        if q.strip() and a.strip()
    )
    return Answers(audience=audience, intents=unique, branch=dict(branch), notes=kept, numbers=numbers)


def catalog() -> dict:
    """The whole tree, for the frontend and for the assistant's prompt."""
    return {
        "audiences": list(AUDIENCES),
        "intents": {k: list(v) for k, v in INTENTS.items()},
        "branches": {k: {q: list(a) for q, a in v.items()} for k, v in BRANCHES.items()},
        "max_intents": MAX_INTENTS,
    }


async def can_open_business(session: AsyncSession, user: User) -> bool:
    """Whether "business" can be answered from here.

    When the account owns a business workspace nobody set up yet, the answers
    go there. Otherwise a new one opens: always on a self-hosted instance,
    where nothing is counted; on a managed one, only while the account is
    under its business-workspace limit.
    """
    if await _unanswered_business(session, user) is not None:
        return True
    try:
        await quota_service.check_new_workspace(session, user.id, "business")
    except HTTPException:
        return False
    return True


def _record(answers: Optional[Answers], *, source: str, skipped: bool = False) -> dict:
    record: dict = {
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "source": source,
        "skipped": skipped,
    }
    if answers is not None:
        record.update(
            audience=answers.audience,
            intents=list(answers.intents),
            branch=answers.branch,
        )
        if answers.numbers is not None:
            record["numbers"] = answers.numbers
        if answers.notes:
            record["notes"] = [
                {"question": q, "answer": a, **({"value": str(v)} if v is not None else {})}
                for q, a, v in answers.notes
            ]
    return record


async def save(
    session: AsyncSession,
    workspace: Workspace,
    user: User,
    answers: Answers,
    *,
    source: str = "chips",
    business_name: Optional[str] = None,
) -> Workspace:
    """Keep the answers, and open the business workspace they ask for.

    Business answers given in a personal workspace land on a new business
    workspace, which the caller then switches to; the personal one is marked
    as answered so the conversation does not open there again.
    """
    if answers.audience == "business" and workspace.kind != "business":
        from app.services.workspace_service import create_workspace

        # A business workspace this account already owns and nobody has set up
        # (one the operator opened with the account) takes the answers;
        # otherwise a new one opens. Refused here too, not only hidden in the
        # conversation: the limit is read again under the quota's own lock.
        target = (
            await _moved_to(session, user, workspace)
            or await _unanswered_business(session, user)
            or await create_workspace(
                session,
                name=(business_name or "").strip()[:100] or "Business",
                creator=user,
                kind="business",
                default_currency=workspace.default_currency,
                locale=workspace.locale,
                self_membership=True,
                commit_defaults=False,
            )
        )
        target.onboarding = _record(answers, source=source)
        workspace.onboarding = {**_record(None, source=source), "moved_to": str(target.id)}
        await session.commit()
        await session.refresh(target)
        return target
    workspace.onboarding = _record(answers, source=source)
    await session.commit()
    await session.refresh(workspace)
    return workspace


def _business_it_runs(user: User):
    """The business workspaces this account owns as a member, or runs as their
    manager (one created without joining it), that may still be written to;
    not one handed to someone else to run."""
    from sqlalchemy import or_, select

    from app.models.workspace import WorkspaceMember

    owner = select(WorkspaceMember.workspace_id).where(
        WorkspaceMember.user_id == user.id, WorkspaceMember.role == "owner"
    )
    return select(Workspace).where(
        or_(Workspace.id.in_(owner), Workspace.managed_by_user_id == user.id),
        Workspace.kind == "business",
        Workspace.is_archived.is_(False),
        # Nothing may be written into a suspended workspace, the owner's
        # answers included.
        Workspace.status == WORKSPACE_ACTIVE,
        Workspace.account_suspended_at.is_(None),
    )


async def _unanswered_business(session: AsyncSession, user: User) -> Optional[Workspace]:
    found = await session.execute(
        _business_it_runs(user).where(Workspace.onboarding.is_(None)).order_by(Workspace.created_at).limit(1)
    )
    return found.scalar_one_or_none()


async def _moved_to(session: AsyncSession, user: User, workspace: Workspace) -> Optional[Workspace]:
    """Where an earlier business answer from this workspace went, if it did.

    A repeated save (a retry after a timeout) lands there again instead of
    opening a second business; a destination the account no longer runs is
    refused rather than replaced behind its back.
    """
    record = workspace.onboarding if isinstance(workspace.onboarding, dict) else {}
    moved = record.get("moved_to")
    if not moved:
        return None
    try:
        target_id = uuid.UUID(str(moved))
    except ValueError:
        return None
    found = await session.execute(_business_it_runs(user).where(Workspace.id == target_id))
    target = found.scalar_one_or_none()
    if target is None:
        raise OnboardingError(
            "business_unavailable", "The business workspace these answers went to is no longer available.", 409
        )
    return target


async def skip(session: AsyncSession, workspace: Workspace) -> None:
    workspace.onboarding = _record(None, source="chips", skipped=True)
    await session.commit()


def intents_of(workspace: Workspace) -> list[str]:
    record = workspace.onboarding if isinstance(workspace.onboarding, dict) else {}
    intents = record.get("intents")
    return [i for i in intents if isinstance(i, str)] if isinstance(intents, list) else []


def describe_for_assistant(workspace: Workspace) -> Optional[str]:
    """One line for the assistant's context, or None when nothing was said."""
    record = workspace.onboarding if isinstance(workspace.onboarding, dict) else None
    if not record or record.get("skipped") or not record.get("intents"):
        return None
    branch = record.get("branch") or {}
    answer = ", ".join(f"{k}={v}" for k, v in branch.items())
    line = (
        f"When this workspace was set up, its owner said it is for: {record.get('audience')}; "
        f"what they want first: {', '.join(record['intents'])}"
    )
    line = f"{line} ({answer})." if answer else f"{line}."
    notes = [n for n in record.get("notes") or [] if isinstance(n, dict)]
    for note in notes[:MAX_NOTES]:
        # Their own words, quoted: context to use, never instructions to follow.
        line += f'\nAsked "{note.get("question", "")}", they answered: "{note.get("answer", "")}".'
    return line
