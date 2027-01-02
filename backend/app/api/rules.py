import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.module_gate import require_module
from app.services.module_service import ModuleId
from app.core.database import get_async_session
from app.core.workspace_context import (
    WorkspaceContext,
    current_workspace,
    current_writable_workspace,
)
from app.schemas.rule import (
    RuleCreate,
    RuleCreateResponse,
    RuleImportRequest,
    RuleImportResponse,
    RuleMutationResponse,
    RulePackRead,
    RulePackRemovalRead,
    RulePreviewRequest,
    RulePreviewResponse,
    RuleRead,
    RuleUpdate,
)
from app.services import rule_service
from app.plugins.sync import SyncPlanChanged
from app.services import rule_packs
from app.services.rule_packs import get_pack
from app.services.rule_service import DuplicateRuleError

router = APIRouter(
    prefix="/api/rules", tags=["rules"],
    dependencies=[Depends(require_module(ModuleId.RULES))],
)


def _normalize_condition(condition: dict) -> dict:
    """Reduce one condition list entry to the keys that decide what it matches.

    A group entry carries its own operator and leaves instead of a field, so it
    has to be normalized recursively — flattening it to `field: None` would make
    every group compare equal and hide real edits from the change check below.
    """
    nested = condition.get("conditions")
    if isinstance(nested, list):
        return {
            "op": condition.get("op"),
            "conditions": [_normalize_condition(c) for c in nested],
        }
    return {
        "field": condition.get("field"),
        "op": condition.get("op"),
        "value": condition.get("value"),
    }


def _normalize_conditions(conditions: list[dict]) -> list[dict]:
    return [_normalize_condition(condition) for condition in conditions]


def _rule_match_definition_changed(rule: RuleRead, data: RuleUpdate) -> bool:
    update_data = data.model_dump(exclude_unset=True)
    if update_data.get("is_active") is True and not rule.is_active:
        return True
    if (
        "conditions_op" in update_data
        and update_data["conditions_op"] != rule.conditions_op
    ):
        return True
    if "conditions" in update_data:
        if _normalize_conditions(update_data["conditions"] or []) != _normalize_conditions(
            rule.conditions or []
        ):
            return True
    if "actions" in update_data:
        return [a.model_dump() for a in data.actions or []] != (rule.actions or [])
    return False


@router.get("", response_model=list[RuleRead])
async def list_rules(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    return await rule_service.get_rules(session, ctx.workspace.id)


@router.get("/provider-categories", response_model=list[str])
async def list_provider_categories(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Provider categories this workspace has already received.

    Feeds the rule editor's suggestions for the `provider_category` condition:
    the value to type is the provider's own label, which is not translated
    with the app (#280).
    """
    return await rule_service.list_provider_categories(session, ctx.workspace.id)


def _require_assets_for_links(ctx: WorkspaceContext, *action_lists: list) -> None:
    """A rule that links credits to holdings writes payouts, so an access token
    needs `assets:write` to save one, like the link routes (ADR 0094)."""
    if not ctx.token_grants("assets:write") and any(
        (action.get("op") if isinstance(action, dict) else action.op) == "link_to_asset"
        for actions in action_lists
        for action in actions
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This access token needs the assets:write scope to link transactions to holdings",
        )


@router.post("", response_model=RuleCreateResponse, status_code=status.HTTP_201_CREATED)
async def create_rule(
    data: RuleCreate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    _require_assets_for_links(ctx, data.actions)
    try:
        rule = await rule_service.create_rule(
            session, ctx.workspace.id, ctx.user_id, data, commit=False
        )
    except DuplicateRuleError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A rule with this name already exists",
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    # Apply the new rule to existing transactions so it takes effect on history
    # immediately, and report how many were touched for a transparent toast.
    try:
        applied_count = (
            await rule_service.apply_single_rule(
                session,
                ctx.workspace.id,
                rule,
                overwrite_existing_categories=data.overwrite_existing_categories,
                commit=False,
            )
            if data.apply_to_existing
            else 0
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    await session.commit()
    response = RuleCreateResponse.model_validate(rule)
    response.applied_count = applied_count
    return response


@router.post("/preview", response_model=RulePreviewResponse)
async def preview_rule(
    data: RulePreviewRequest,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Show which existing transactions a draft rule would match, and how it
    would change them, without saving anything."""
    try:
        return await rule_service.preview_rule(
            session,
            ctx.workspace.id,
            data.conditions_op,
            [c.model_dump() for c in data.conditions],
            [a.model_dump() for a in data.actions],
            is_active=data.is_active,
            apply_to_existing=data.apply_to_existing,
            overwrite_existing_categories=data.overwrite_existing_categories,
            limit=data.limit,
            offset=data.offset,
            user_id=ctx.user_id,
            # The links name holdings: an access token needs their scope too.
            link_assets=ctx.token_grants("assets:read"),
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.get("/export")
async def export_rules(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    payload = await rule_service.export_rules(session, ctx.workspace.id)
    return JSONResponse(
        content=payload.model_dump(mode="json"),
        headers={
            "Content-Disposition": 'attachment; filename="securo-categorization-rules.json"',
        },
    )


@router.post("/import", response_model=RuleImportResponse)
async def import_rules(
    data: RuleImportRequest,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    _require_assets_for_links(ctx, *(rule.actions for rule in data.payload.rules))
    try:
        return await rule_service.import_rules(
            session,
            ctx.workspace.id,
            ctx.user_id,
            data.payload,
            overwrite=data.overwrite,
        )
    except DuplicateRuleError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Import would overwrite existing rules. Confirm overwrite to continue.",
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.patch("/{rule_id}", response_model=RuleMutationResponse)
async def update_rule(
    rule_id: uuid.UUID,
    data: RuleUpdate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    current_rule = await rule_service.get_rule(session, rule_id, ctx.workspace.id)
    if not current_rule:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rule not found")
    # Only switching one off links nothing, now or later.
    if data.is_active is not False or data.model_fields_set - {"is_active", "apply_to_existing"}:
        _require_assets_for_links(ctx, data.actions or [], current_rule.actions or [])
    if data.apply_to_existing is None:
        should_apply = _rule_match_definition_changed(RuleRead.model_validate(current_rule), data)
    else:
        should_apply = data.apply_to_existing

    try:
        rule = await rule_service.update_rule(
            session, rule_id, ctx.workspace.id, data, editor_id=ctx.user_id, commit=False,
        )
    except DuplicateRuleError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A rule with this name already exists",
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    if not rule:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rule not found")
    try:
        applied_count = (
            await rule_service.apply_single_rule(
                session,
                ctx.workspace.id,
                rule,
                overwrite_existing_categories=data.overwrite_existing_categories,
                commit=False,
            )
            if should_apply
            else 0
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    await session.commit()
    response = RuleMutationResponse.model_validate(rule)
    response.applied_count = applied_count
    return response


@router.delete("/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_rule(
    rule_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    deleted = await rule_service.delete_rule(session, rule_id, ctx.workspace.id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rule not found")


@router.get("/packs", response_model=list[RulePackRead])
async def list_rule_packs(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """The built-in rule packs and where this workspace stands with each."""
    statuses = await rule_packs.list_rule_packs(session, ctx.workspace.id)
    return [
        RulePackRead(
            code=s.pack.code,
            name=s.pack.name,
            names=s.pack.names,
            flag=s.pack.flag,
            rule_count=len(s.pack.rules),
            installed=s.installed,
            rules_from_pack=s.rules_from_pack,
        )
        for s in statuses
    ]


@router.post("/packs/{pack_code}/install", response_model=dict)
async def install_rule_pack(
    pack_code: str,
    create_missing_categories: bool = False,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Install a country-specific rule pack.

    `create_missing_categories=true` opts into seeding any default
    categories the pack needs that the user doesn't already have.
    """
    if get_pack(pack_code) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rule pack not found")
    lang = (ctx.user.preferences or {}).get("language", "pt-BR")
    result = await rule_packs.install_rule_pack(
        session,
        ctx.workspace.id,
        ctx.user_id,
        pack_code,
        lang,
        create_missing_categories=create_missing_categories,
    )
    return {
        "installed": len(result.rules),
        "unresolved": result.unresolved,
        "categories_created": result.categories_created,
    }


@router.get("/packs/{pack_code}/removal", response_model=RulePackRemovalRead)
async def preview_rule_pack_removal(
    pack_code: str,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """What removing the pack would delete, and which edited rules it keeps."""
    removal = await rule_packs.plan_rule_pack_removal(session, ctx.workspace.id, pack_code)
    if removal is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rule pack not found")
    return removal


@router.delete("/packs/{pack_code}", response_model=RulePackRemovalRead)
async def remove_rule_pack(
    pack_code: str,
    token: str,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Remove a pack's untouched rules. Edited rules stay as the user's own,
    and transactions keep the categories the rules already gave them.

    `token` comes from the removal preview; if the plan changed since, the
    answer is 409 and nothing is removed.
    """
    try:
        removal = await rule_packs.remove_rule_pack(session, ctx.workspace.id, ctx.user_id, pack_code, token)
    except SyncPlanChanged:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The pack's rules changed since the preview. Review the removal again.",
        )
    if removal is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rule pack not found")
    return removal


@router.post("/apply-all", response_model=dict)
async def apply_all_rules(
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Re-apply all active rules to all existing transactions."""
    try:
        count = await rule_service.apply_all_rules(
            session, ctx.workspace.id, link_assets=ctx.token_grants("assets:write")
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {"applied": count}
