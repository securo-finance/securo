"""Rule packs shipped with Securo, read from `app/data/rule_packs/*.json`.

Each file is a plugin manifest (v1) that contributes only rules, and each is
installed, updated and removed by the same sync a catalog plugin goes
through (`app.plugins.sync`). They are part of the core: they work whether
or not plugins are enabled, and have no catalog entry.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any, overload

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.rule import Rule
from app.models.workspace import Workspace
from app.plugins import sync
from app.plugins.manifest import Manifest, parse_manifest
from app.plugins.manifest import Rule as PackRule
from app.services.category_defaults import DEFAULT_CATEGORIES, name_variants
from app.services.rule_service import existing_rule_names

PACKS_DIR = Path(__file__).resolve().parent.parent / "data" / "rule_packs"

#: The built-in packs, in the order they are listed. Each one is
#: `PACKS_DIR/<name>.json` with the manifest id `securo/rules-<name>`.
PACK_FILES = ("br", "us", "eu", "gb")

#: Rules a pack gained after its 1.1.0 release, with the version that added
#: each. A refresh creates one in a workspace that installed the pack before
#: that version (ADR 0079); without this record it could not tell a rule the
#: workspace never had from one the user deleted.
RULES_ADDED_IN: dict[str, dict[str, str]] = {
    "securo/rules-br": {
        "uber-viagens": "1.2.0",
        "streaming-assinaturas": "1.2.0",
        "restaurantes-lanches": "1.2.0",
        "mercados-bairro-redes": "1.2.0",
        "saude-clinicas-planos": "1.2.0",
        "lojas-online-departamento": "1.2.0",
        "transporte-publico-viagens": "1.2.0",
    },
}

#: The version an instance is taken to have applied before it ever refreshed:
#: the last release before refreshes existed.
REFRESH_BASELINE_VERSION = "1.1.0"


def version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


@dataclass(frozen=True)
class RulePack:
    code: str
    """What the API calls the pack (`BR`): its file name, upper-cased."""
    manifest: Manifest

    @property
    def source(self) -> str:
        """The manifest id, recorded on every rule the pack installs."""
        return self.manifest.id

    @property
    def names(self) -> dict[str, str]:
        """The pack's name per locale; always has `en`."""
        return self.manifest.name

    @property
    def name(self) -> str:
        return self.names["en"]

    @property
    def rules(self) -> list[PackRule]:
        return self.manifest.contributes.rules

    @property
    def flag(self) -> str:
        """The regional-indicator flag for the code (EU has one too)."""
        return "".join(chr(0x1F1E6 + ord(letter) - ord("A")) for letter in self.code)


def load_pack(path: Path) -> RulePack:
    manifest = parse_manifest(json.loads(path.read_text(encoding="utf-8")))
    if manifest.contributes.categories or manifest.contributes.category_groups:
        raise ValueError(f"{path.name}: a built-in rule pack contributes rules only")
    return RulePack(code=path.stem.upper(), manifest=manifest)


@cache
def built_in_packs() -> dict[str, RulePack]:
    packs = (load_pack(PACKS_DIR / f"{name}.json") for name in PACK_FILES)
    return {pack.code: pack for pack in packs}


def get_pack(code: str) -> RulePack | None:
    return built_in_packs().get(code)


# --- Installing, listing and removing ----------------------------------------------


@dataclass(frozen=True)
class RulePackInstallResult:
    rules: list[Rule]
    unresolved: int
    categories_created: int = 0


async def install_rule_pack(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    pack_code: str,
    lang: str = "pt-BR",
    create_missing_categories: bool = False,
) -> RulePackInstallResult:
    """Install (or bring up to date) a built-in pack in a workspace, without a preview.

    Rules the workspace already has, by key or by name, are left alone. With
    `create_missing_categories`, default categories the pack needs and the
    workspace lacks are created first, named in `lang`; otherwise rules that
    need them are skipped and counted as unresolved.
    """
    pack = get_pack(pack_code)
    if pack is None:
        return RulePackInstallResult([], 0)
    # The workspace row before the pack's rules, as a refresh takes them (ADR 0079).
    await session.get(Workspace, workspace_id, with_for_update=True)
    plan = await sync.plan_sync(
        session, workspace_id, pack.source, pack.manifest,
        lang=lang, create_default_categories=create_missing_categories,
    )
    result = await sync.apply_sync(
        session, workspace_id, user_id, pack.source, pack.manifest, plan.token,
        lang=lang, create_default_categories=create_missing_categories,
    )
    workspace = await session.get(Workspace, workspace_id)
    if workspace is not None:
        await record_applied(session, workspace, pack)
    await session.commit()
    return RulePackInstallResult(
        rules=result.created[sync.RULES],
        unresolved=len(plan.unresolved),
        categories_created=len(plan.default_categories),
    )


@dataclass(frozen=True)
class RulePackStatus:
    pack: RulePack
    installed: bool
    """Every rule of the pack is in the workspace, by key or by name."""
    rules_from_pack: int
    """Rules in the workspace that still come from the pack."""


async def list_rule_packs(session: AsyncSession, workspace_id: uuid.UUID) -> list[RulePackStatus]:
    """The built-in packs and where the workspace stands with each.

    Rules installed before packs recorded their origin carry no key, so a
    pack rule also counts as present when a rule has its name, as it always
    did.
    """
    names = await existing_rule_names(session, workspace_id)
    rows = (
        await session.execute(
            select(Rule.source, Rule.source_key).where(Rule.workspace_id == workspace_id, Rule.source.isnot(None))
        )
    ).all()
    keys_by_source: dict[str, set[str]] = defaultdict(set)
    for source, key in rows:
        keys_by_source[source].add(key)
    count_by_source = Counter(source for source, _ in rows)
    return [
        RulePackStatus(
            pack=pack,
            installed=all(r.key in keys_by_source[pack.source] or r.name in names for r in pack.rules),
            rules_from_pack=count_by_source[pack.source],
        )
        for pack in built_in_packs().values()
    ]


@dataclass(frozen=True)
class RuleRef:
    id: uuid.UUID
    name: str


@dataclass(frozen=True)
class RulePackRemoval:
    remove: list[RuleRef]
    """Pack rules still exactly as installed: removing the pack deletes them."""
    keep: list[RuleRef]
    """Pack rules the user edited: they stay, as the user's own."""
    token: str
    """Identifies this plan; removal is refused under another."""


def _removal(plan: sync.SyncPlan) -> RulePackRemoval:
    def refs(bucket: str) -> list[RuleRef]:
        return [RuleRef(id=i.id, name=i.name) for i in plan.of(bucket, sync.RULES) if i.id is not None]

    return RulePackRemoval(remove=refs("delete"), keep=refs("release"), token=plan.token)


async def plan_rule_pack_removal(
    session: AsyncSession, workspace_id: uuid.UUID, pack_code: str
) -> RulePackRemoval | None:
    """What removing a pack would delete and what it would keep.

    Only rules that record coming from the pack are considered; a rule with
    no recorded origin is never touched.
    """
    pack = get_pack(pack_code)
    if pack is None:
        return None
    return _removal(await sync.plan_sync(session, workspace_id, pack.source, None))


async def remove_rule_pack(
    session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID, pack_code: str, token: str
) -> RulePackRemoval | None:
    """Remove a pack: delete its untouched rules and hand the edited ones over.

    `token` is the one from the plan the user confirmed; if the plan differs
    now, `sync.SyncPlanChanged` is raised and nothing is removed.
    Transactions keep the categories the rules already gave them.
    """
    pack = get_pack(pack_code)
    if pack is None:
        return None
    result = await sync.apply_sync(session, workspace_id, user_id, pack.source, None, token)
    await session.commit()
    return _removal(result.plan)


# --- Keeping installed packs up to date ----------------------------------------------


def pack_checksum(pack: RulePack) -> str:
    """A checksum of a pack's content as this version of Securo ships it."""
    return hashlib.sha256(json.dumps(pack.manifest.model_dump(mode="json"), sort_keys=True).encode()).hexdigest()


def packs_fingerprint() -> str:
    """One checksum of every built-in pack as this version of Securo ships them."""
    return hashlib.sha256("".join(pack_checksum(p) for p in built_in_packs().values()).encode()).hexdigest()


async def record_applied(session: AsyncSession, workspace: Workspace, pack: RulePack) -> None:
    """Note on the workspace the pack version and content it now has (ADR 0079).

    The record is read again under a row lock before it is merged, so two
    packs written at once (BR and US installed together) keep both entries.
    """
    await session.refresh(workspace, attribute_names=["rule_packs_applied"], with_for_update=True)
    workspace.rule_packs_applied = {
        **(workspace.rule_packs_applied or {}),
        pack.source: {"version": pack.manifest.version, "checksum": pack_checksum(pack)},
    }


@dataclass(frozen=True)
class RulePackRefresh:
    created: int = 0
    """Rules the pack added after the version the workspace last had."""
    updated: int = 0
    """Rules never edited, brought to the pack's current content."""
    deleted: int = 0
    """Rules never edited that the pack no longer has."""
    released: int = 0
    """Edited rules the pack no longer has: kept, now the user's own."""


async def refresh_installed_pack(
    session: AsyncSession, workspace: Workspace, user_id: uuid.UUID, pack: RulePack
) -> RulePackRefresh:
    """Bring a pack the workspace installed to the pack as it ships now (ADR 0079).

    Rules the workspace still has from the pack follow it: an untouched one
    takes the new content, or is deleted once the pack drops it; an edited one
    is the user's and is never changed. A rule the pack added after the
    version the workspace last had (`Workspace.rule_packs_applied`, the last
    release before refreshes when unset) is created when the workspace has
    none by its key or name. Nothing else is created, so a rule the user
    deleted stays deleted. The workspace is then marked as having this pack.
    A workspace already at the pack's content is left alone. Flushes without
    committing; the caller commits.
    """
    applied = (workspace.rule_packs_applied or {}).get(pack.source) or {}
    if applied.get("checksum") == pack_checksum(pack):
        return RulePackRefresh()
    # Locked until commit, so a rule deleted meanwhile can't be planned back in.
    present = set(
        (
            await session.execute(
                select(Rule.source_key)
                .where(Rule.workspace_id == workspace.id, Rule.source == pack.source)
                .with_for_update()
            )
        ).scalars()
    )
    if not present:
        return RulePackRefresh()
    added_after = applied.get("version") or REFRESH_BASELINE_VERSION
    new_keys = {
        key
        for key, version in RULES_ADDED_IN.get(pack.source, {}).items()
        if version_tuple(version) > version_tuple(added_after)
    }
    contributes = pack.manifest.contributes
    manifest = pack.manifest.model_copy(
        update={
            "contributes": contributes.model_copy(
                update={"rules": [rule for rule in contributes.rules if rule.key in present | new_keys]}
            )
        }
    )
    plan = await sync.plan_sync(session, workspace.id, pack.source, manifest)
    counts = {bucket: len(plan.of(bucket, sync.RULES)) for bucket in ("create", "update", "delete", "release")}
    if any(counts.values()):
        await sync.apply_sync(session, workspace.id, user_id, pack.source, manifest, plan.token)
    await record_applied(session, workspace, pack)
    return RulePackRefresh(
        created=counts["create"], updated=counts["update"], deleted=counts["delete"], released=counts["release"]
    )


# --- Rules installed before packs recorded their origin -----------------------------


@overload
def find_pack_rule(
    *,
    name: str,
    conditions_op: str,
    conditions: Any,
    actions: Any,
    priority: int,
    category_names: Mapping[str, str],
) -> tuple[RulePack, PackRule] | None: ...


@overload
def find_pack_rule(
    *,
    name: str,
    conditions_op: str,
    conditions: Any,
    actions: Any,
    priority: int,
    category_names: Mapping[str, str],
    category_source_keys: Mapping[str, str | None] | None,
) -> tuple[RulePack, PackRule] | None: ...


def find_pack_rule(
    *,
    name: str,
    conditions_op: str,
    conditions: Any,
    actions: Any,
    priority: int,
    category_names: Mapping[str, str],
    category_source_keys: Mapping[str, str | None] | None = None,
) -> tuple[RulePack, PackRule] | None:
    """The pack rule an existing rule is an untouched copy of, if any.

    For rules installed before packs recorded their origin. A rule matches
    only when it is exactly what installing the pack produced: same name,
    conditions and priority, and the same actions with the category being
    this workspace's copy of the pack's default one. `category_names` maps
    category ids to display names; callers that know canonical default
    identities pass them separately via `category_source_keys` (mapping
    category ids to Securo default `source_key` values for `source is None`
    rows, or `None` otherwise) so a renamed default still matches while a
    custom category whose display name happens to equal a default key (e.g.
    ``"groceries"``) never does. An edited rule never matches, and neither
    does a rule two packs could equally have produced.
    """
    matches = []
    for pack in built_in_packs().values():
        for rule in pack.rules:
            template = rule.template()
            if (
                rule.name == name
                and rule.conditions_op == conditions_op
                and template["conditions"] == conditions
                and rule.priority == priority
                and _same_actions(
                    actions,
                    template["actions"],
                    category_names,
                    category_source_keys=category_source_keys,
                )
            ):
                matches.append((pack, rule))
    return matches[0] if len(matches) == 1 else None


def _same_actions(
    actions: Any,
    expected: list[dict[str, Any]],
    category_names: Mapping[str, str],
    *,
    category_source_keys: Mapping[str, str | None] | None = None,
) -> bool:
    if not isinstance(actions, list) or len(actions) != len(expected):
        return False
    for action, want in zip(actions, expected):
        if not isinstance(action, dict) or action.get("op") != want["op"]:
            return False
        if want["op"] != "set_category":
            if action != want:
                return False
            continue
        default = DEFAULT_CATEGORIES.get(want["value"])
        if default is None:
            return False
        cat_id = str(action.get("value"))
        source_key = (
            category_source_keys.get(cat_id)
            if category_source_keys is not None
            else None
        )
        if source_key is not None and source_key != "":
            if source_key != want["value"]:
                return False
            continue
        category = category_names.get(cat_id)
        if category not in name_variants(default):
            return False
    return True
