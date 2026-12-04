"""The first-run conversation of a workspace (`onboarding_service`)."""

from decimal import Decimal
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import current_active_user
from app.core.database import get_async_session
from app.core.feature_flags import feature_flag
from app.core.workspace_context import WorkspaceContext, current_workspace, current_writable_workspace
from app.models.user import User
from app.services import onboarding_discovery_service, onboarding_service

router = APIRouter(prefix="/api/onboarding", tags=["onboarding"])


class OnboardingState(BaseModel):
    #: The tree: audiences, the intents of each and the follow-up questions.
    catalog: dict
    #: What was answered here, or null while the conversation has not run.
    answers: Optional[dict] = None
    #: Whether the account may open a business workspace from here.
    can_open_business: bool
    #: Whether the conversation may offer to invite someone to this workspace.
    can_invite: bool
    #: Whether this deployment has the assistant at all; the workspace may
    #: still have no agent, which the assistant routes say.
    assistant: bool


class OnboardingNote(BaseModel):
    question: str = Field(min_length=1, max_length=onboarding_service.MAX_NOTE_LENGTH)
    answer: str = Field(min_length=1, max_length=onboarding_service.MAX_NOTE_LENGTH)
    #: The amount behind a suggestion the person picked, in the workspace's
    #: currency; none for an answer they wrote.
    value: Optional[Decimal] = Field(default=None, gt=0, max_digits=15, decimal_places=2)


class OnboardingAnswers(BaseModel):
    audience: str = Field(max_length=20)
    intents: list[str] = Field(default_factory=list, max_length=onboarding_service.MAX_INTENTS)
    branch: dict[str, str] = Field(default_factory=dict, max_length=3)
    #: The assistant's follow-up questions and the person's answers.
    notes: list[OnboardingNote] = Field(default_factory=list, max_length=onboarding_service.MAX_NOTES)
    #: How many people the conversation invited (the invitations themselves
    #: go through the workspace's own route).
    invited: int = Field(default=0, ge=0, le=20)
    #: For "business" from a personal workspace: the new workspace's name.
    business_name: Optional[str] = Field(default=None, max_length=100)
    source: Literal["chips", "assistant"] = "chips"


class OnboardingSaved(BaseModel):
    #: The workspace the answers landed on: a new business one, or this one.
    workspace_id: str
    switched: bool


@router.get("", response_model=OnboardingState)
async def read_onboarding(
    ctx: WorkspaceContext = Depends(current_workspace),
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_async_session),
):
    return OnboardingState(
        catalog=onboarding_service.catalog(),
        answers=ctx.workspace.onboarding,
        can_open_business=await onboarding_service.can_open_business(session, user),
        can_invite=await onboarding_service.can_invite(session, ctx.workspace, user),
        assistant=feature_flag("AGENTS_ENABLED"),
    )


@router.post("", response_model=OnboardingSaved)
async def save_onboarding(
    body: OnboardingAnswers,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_async_session),
):
    answers = onboarding_service.validate(
        body.audience,
        body.intents,
        body.branch,
        [(n.question, n.answer, n.value) for n in body.notes],
        invited=body.invited,
    )
    target = await onboarding_service.save(
        session, ctx.workspace, user, answers, source=body.source, business_name=body.business_name
    )
    return OnboardingSaved(workspace_id=str(target.id), switched=target.id != ctx.workspace.id)


@router.post("/skip", status_code=status.HTTP_204_NO_CONTENT)
async def skip_onboarding(
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    await onboarding_service.skip(session, ctx.workspace)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/discovery")
async def read_discovery(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> dict:
    """The first finding of their own, chosen by the intent put first."""
    return await onboarding_discovery_service.discover(session, ctx.workspace, ctx.user_id)
