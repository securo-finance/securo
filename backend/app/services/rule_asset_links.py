"""The `link_to_asset` rule action: a matching credit becomes income from a
holding (issue #2457, ADR 0099).

The action links the whole credit to the holding it names; the rule's
conditions decide which credits those are. It runs once the rows are settled,
after transfer detection, the way `add_to_group` shares a row, and only on a
posted credit with no links yet: a link made by hand or by an earlier rule is
never replaced, and a pending row may still be changed or dropped by the bank.

The link itself goes through `asset_income_service.link_whole_credit`, so a
rule is refused everything a link made in the dialog is refused.
"""

import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.asset import Asset
from app.models.transaction import Transaction
from app.models.workspace import Workspace
from app.schemas.rule import RuleAssetLink
from app.services import asset_income_service
from app.services.module_service import ModuleId, resolve_modules

logger = logging.getLogger(__name__)

LINK_OP = "link_to_asset"

# Why a matching credit is left unlinked, as the rule preview reports it.
SKIP_ALREADY_LINKED = "already_linked"
SKIP_PENDING = "pending"
SKIP_NOT_ELIGIBLE = "not_eligible"
SKIP_HOLDING_NOT_FOUND = "holding_not_found"

# Kept on a row by a rules pass, for `link_rows`: the link action of
# each matching rule, in priority order.
PENDING_LINKS = "_asset_links"


def _value(action: Any, key: str) -> Any:
    return action.get(key) if isinstance(action, dict) else getattr(action, key, None)


def link_action(actions: Iterable[Any] | None) -> RuleAssetLink | None:
    """A rule's `link_to_asset` action, parsed, or None (also when the stored
    value no longer parses: the rule's other actions still run)."""
    for action in actions or []:
        if _value(action, "op") != LINK_OP:
            continue
        try:
            return RuleAssetLink.model_validate(_value(action, "value"))
        except ValidationError:
            return None
    return None


async def assets_enabled(session: AsyncSession, workspace_id: uuid.UUID) -> bool:
    workspace = await session.get(Workspace, workspace_id)
    return workspace is not None and ModuleId.ASSETS.value in resolve_modules(workspace)


async def validate(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    actions: list,
    *,
    restoring: bool = False,
) -> None:
    """Refuse a `link_to_asset` action the rule cannot run (ValueError).

    `restoring` checks only its shape: a backup may hold a rule whose holding
    was deleted since, or none of the holdings, and still has to restore."""
    found = [a for a in actions or [] if _value(a, "op") == LINK_OP]
    if not found:
        return
    if len(found) > 1:
        raise ValueError("A rule can link to a holding only once")
    link = RuleAssetLink.model_validate(_value(found[0], "value"))
    if restoring:
        return
    if not await assets_enabled(session, workspace_id):
        raise ValueError("Assets are not enabled in this workspace")
    exists = await session.scalar(
        select(Asset.id).where(Asset.id == link.asset_id, Asset.workspace_id == workspace_id)
    )
    if exists is None:
        raise ValueError("Asset not found")


@dataclass(frozen=True)
class LinkContext:
    """What the action reads of a workspace, loaded once for a batch."""

    holdings: dict[uuid.UUID, Asset]
    linked: set[uuid.UUID]


async def load_context(session: AsyncSession, workspace_id: uuid.UUID) -> LinkContext | None:
    """None when the workspace has the assets module off: nothing is linked."""
    if not await assets_enabled(session, workspace_id):
        return None
    assets = await session.scalars(select(Asset).where(Asset.workspace_id == workspace_id))
    return LinkContext(
        holdings={asset.id: asset for asset in assets},
        linked=await asset_income_service.linked_ids(session, workspace_id),
    )


def _row_skip(tx: Transaction, context: LinkContext) -> str | None:
    """Why no link could take `tx`, by what is already loaded."""
    if tx.type != "credit" or tx.transfer_pair_id is not None:
        return SKIP_NOT_ELIGIBLE
    if tx.id in context.linked:
        return SKIP_ALREADY_LINKED
    if tx.status != "posted":
        return SKIP_PENDING
    return None


def plan(
    tx: Transaction,
    link: RuleAssetLink,
    context: LinkContext,
    blockers: asset_income_service.LinkBlockers,
) -> tuple[Asset | None, str | None]:
    """What linking `tx` would do, without writing: the holding, or why not.
    For the rule preview; the write path checks again under the lock."""
    skip = _row_skip(tx, context)
    if skip is None and blockers.reason(tx) is not None:
        skip = SKIP_NOT_ELIGIBLE
    if skip is not None:
        return None, skip
    asset = context.holdings.get(link.asset_id)
    return (asset, None) if asset is not None else (None, SKIP_HOLDING_NOT_FOUND)


def keep_pending(tx: Transaction, actions: Iterable[Any] | None) -> None:
    """Keep a matching rule's link action, if it has one, for `link_rows`."""
    link = link_action(actions)
    if link is not None:
        setattr(tx, PENDING_LINKS, [*pending(tx), link])


def pending(tx: Any) -> list[RuleAssetLink]:
    return list(getattr(tx, PENDING_LINKS, None) or [])


async def link_rows(session: AsyncSession, rows: Iterable[Transaction]) -> set[uuid.UUID]:
    """Link each row by the first of the actions kept on it whose holding is
    there and is not refused. Returns the ids of the rows linked.

    The holdings of the whole batch are locked first, in id order like every
    write that locks several (FOR KEY SHARE, so only a delete or a write that
    locks the holding waits); one at a time in the rows' order, a batch and a
    price refresh could each hold a holding the other needs.
    """
    by_workspace: dict[uuid.UUID, dict[uuid.UUID, tuple[Transaction, list[RuleAssetLink]]]] = {}
    for tx in rows:
        candidates = pending(tx)
        setattr(tx, PENDING_LINKS, None)
        if candidates and tx.type == "credit":
            by_workspace.setdefault(tx.workspace_id, {})[tx.id] = (tx, candidates)

    linked: set[uuid.UUID] = set()
    for workspace_id, batch in by_workspace.items():
        context = await load_context(session, workspace_id)
        if context is None:
            continue
        targets: list[tuple[Transaction, list[RuleAssetLink]]] = []
        for tx, candidates in batch.values():
            if _row_skip(tx, context) is not None:
                continue
            links = [link for link in candidates if link.asset_id in context.holdings]
            if links:
                targets.append((tx, links))
        await asset_income_service.hold_holdings(
            session, workspace_id, {link.asset_id for _tx, links in targets for link in links}
        )
        for tx, links in targets:
            if await _link(session, workspace_id, tx, links):
                linked.add(tx.id)
    return linked


async def _link(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    tx: Transaction,
    links: list[RuleAssetLink],
) -> bool:
    for link in links:
        try:
            await asset_income_service.link_whole_credit(
                session, workspace_id, tx, link.asset_id, link.income_type,
                link.withholding_rate, link.cash_basis,
            )
            return True
        # Refused links (IncomeLinkError), figures no column holds and a
        # holding deleted meanwhile: the row stays unlinked, the batch goes on.
        except (ValueError, LookupError) as exc:
            logger.debug("Rule did not link transaction %s: %s", tx.id, exc)
    return False
