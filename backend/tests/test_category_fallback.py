"""The agent for transactions no categorization rule matched (ADR 0076)."""
from __future__ import annotations

import json
import unicodedata
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy import select, update

from app.agents.models.agent import Agent
from app.agents.providers.base import ChatChunk
from app.models.category import Category
from app.models.category_suggestion import CategoryFallbackSettings, CategorySuggestion
from app.models.transaction import Transaction
from app.services import category_fallback_service as fallback
from app.services.rule_engine import _normalize
from tests.test_agents_executor import _ScriptedProvider


def _answer(results: list[dict]) -> list[ChatChunk]:
    return [
        ChatChunk(type="text_delta", text=json.dumps({"results": results})),
        ChatChunk(type="finish", finish_reason="stop"),
    ]


async def _categories(session, workspace, user) -> dict[str, Category]:
    out = {}
    for name, extra in [
        ("Groceries", {}),
        ("Transport", {}),
        ("Old stuff", {"is_hidden": True}),
        ("Transfers", {"treat_as_transfer": True}),
    ]:
        cat = Category(user_id=user.id, workspace_id=workspace.id, name=name, **extra)
        session.add(cat)
        out[name] = cat
    await session.commit()
    return out


async def _tx(session, account, description, **over) -> Transaction:
    tx = Transaction(
        user_id=account.user_id,
        workspace_id=account.workspace_id,
        account_id=account.id,
        description=description,
        amount=Decimal(over.pop("amount", "-12.50")),
        currency="USD",
        date=over.get("date", date(2026, 12, 1)),
        effective_date=over.pop("date", date(2026, 12, 1)),
        type=over.pop("type", "debit"),
        source=over.pop("source", "manual"),
        **over,
    )
    session.add(tx)
    await session.commit()
    await session.refresh(tx)
    return tx


async def _settings(session, workspace, agent, mode="suggest", enabled_at=None) -> None:
    session.add(
        CategoryFallbackSettings(
            workspace_id=workspace.id,
            agent_id=agent.id,
            mode=mode,
            enabled_at=enabled_at or datetime.now(timezone.utc) - timedelta(days=1),
        )
    )
    await session.commit()


# --- the answer -------------------------------------------------------------


def test_the_answer_keeps_only_what_is_in_range():
    text = "```json\n" + json.dumps({"results": [
        {"t": 1, "c": 2, "confidence": 91.6},
        {"t": 2, "c": 9},           # no such category: no answer
        {"t": 3, "c": None},
        {"t": 7, "c": 1},           # no such transaction: dropped
        {"t": True, "c": 1},        # a bool is not a number
        "garbage",
    ]}) + "\n```"
    assert fallback.parse_answer(text, 3, 3) == {1: (2, 92), 2: (None, None), 3: (None, None)}


def test_an_answer_that_is_not_json_is_no_answer():
    assert fallback.parse_answer("I think groceries", 3, 3) == {}
    assert fallback.parse_answer('Sure! {"results": [{"t": 1, "c": 1}]} hope it helps', 1, 1) == {1: (1, None)}


# --- a run ------------------------------------------------------------------


async def test_suggest_mode_writes_suggestions_and_never_reads_a_row_twice(
    session, test_user, test_workspace, test_account, test_agent
):
    cats = await _categories(session, test_workspace, test_user)
    market = await _tx(session, test_account, "WHOLE FOODS 123")
    uber = await _tx(session, test_account, "UBER TRIP")
    mystery = await _tx(session, test_account, "XYZ*7781")
    done = await _tx(session, test_account, "Already set", category_id=cats["Transport"].id)
    leg = await _tx(session, test_account, "Transfer leg", transfer_pair_id=uuid.uuid4())
    opening = await _tx(session, test_account, "Opening balance", source="opening_balance", type="credit")
    ignored = await _tx(session, test_account, "Ignored one", is_ignored=True)
    await _settings(session, test_workspace, test_agent)

    # Assignable categories in name order: Groceries (1), Transport (2).
    # Transactions newest first, then in insertion order for the same date.
    provider = _ScriptedProvider([_answer([
        {"t": 1, "c": 1, "confidence": 90}, {"t": 2, "c": 2, "confidence": 80}, {"t": 3, "c": None},
    ])])
    with patch("app.agents.runtime.executor._provider_for", return_value=provider):
        result = await fallback.run(session, test_workspace.id, backfill=True)

    assert result.status == "done" and result.read == 3 and result.suggested == 2 and result.unanswered == 1
    prompt = provider.requests[0][1].content
    assert "Groceries" in prompt and "Transport" in prompt
    assert "Old stuff" not in prompt and "Transfers" not in prompt
    assert "Already set" not in prompt and "Transfer leg" not in prompt
    assert "Opening balance" not in prompt and "Ignored one" not in prompt
    # The agent's own instructions travel as the person's guidance.
    assert "You are a helpful assistant." in prompt

    rows = {s.transaction_id: s for s in (await session.execute(select(CategorySuggestion))).scalars()}
    assert set(rows) == {market.id, uber.id, mystery.id}
    assert rows[mystery.id].status == "none" and rows[mystery.id].category_id is None
    assert {rows[market.id].category_id, rows[uber.id].category_id} == {cats["Groceries"].id, cats["Transport"].id}
    assert all(r.status in ("pending", "none") for r in rows.values())
    # Suggest mode never touches the transaction itself.
    await session.refresh(market)
    assert market.category_id is None
    assert {done.id, leg.id, opening.id, ignored.id}.isdisjoint(rows)

    again = _ScriptedProvider([])
    with patch("app.agents.runtime.executor._provider_for", return_value=again):
        second = await fallback.run(session, test_workspace.id, backfill=True)
    assert second.read == 0 and again.requests == []


async def test_apply_mode_sets_the_category(session, test_user, test_workspace, test_account, test_agent):
    cats = await _categories(session, test_workspace, test_user)
    tx = await _tx(session, test_account, "UBER TRIP")
    await _settings(session, test_workspace, test_agent, mode="apply")

    provider = _ScriptedProvider([_answer([{"t": 1, "c": 2, "confidence": 95}])])
    with patch("app.agents.runtime.executor._provider_for", return_value=provider):
        result = await fallback.run(session, test_workspace.id, backfill=True)

    assert result.applied == 1
    await session.refresh(tx)
    assert tx.category_id == cats["Transport"].id
    # Applied ones are done: nothing waits for a person.
    assert await fallback.pending_suggestions(session, test_workspace.id) == []


async def test_the_background_pass_reads_only_what_came_after_the_agent(
    session, test_user, test_workspace, test_account, test_agent
):
    await _categories(session, test_workspace, test_user)
    await _tx(session, test_account, "OLD ONE")
    await _settings(session, test_workspace, test_agent, enabled_at=datetime.now(timezone.utc) + timedelta(minutes=1))

    provider = _ScriptedProvider([])
    with patch("app.agents.runtime.executor._provider_for", return_value=provider):
        result = await fallback.run(session, test_workspace.id)
    assert result.read == 0 and provider.requests == []
    assert await fallback.count_waiting(session, test_workspace.id) == 1
    settings = await fallback.get_settings_row(session, test_workspace.id)
    assert settings is not None
    assert await fallback.count_waiting(session, test_workspace.id, created_before=settings.enabled_at) == 1


async def test_a_failing_model_writes_nothing(session, test_user, test_workspace, test_account, test_agent):
    await _categories(session, test_workspace, test_user)
    await _tx(session, test_account, "UBER TRIP")
    await _settings(session, test_workspace, test_agent)

    class Broken(_ScriptedProvider):
        async def chat(self, *a, **k):
            raise RuntimeError("401 bad key")

    with patch("app.agents.runtime.executor._provider_for", return_value=Broken([])):
        result = await fallback.run(session, test_workspace.id, backfill=True)
    assert result.status == "failed" and "bad key" in (result.error or "")
    assert (await session.execute(select(CategorySuggestion))).first() is None


async def test_nothing_runs_without_an_agent(session, test_workspace):
    assert (await fallback.run(session, test_workspace.id)).status == "no_agent"


# --- the API ----------------------------------------------------------------


async def test_settings_offer_only_the_persons_own_agents(
    client, session, auth_headers, viewer_auth_headers, test_user, test_workspace, test_agent
):
    r = await client.get("/api/category-fallback", headers=auth_headers)
    assert r.status_code == 200
    assert [a["id"] for a in r.json()["agents"]] == [str(test_agent.id)]
    assert r.json()["agent_id"] is None and r.json()["mode"] == "suggest"

    r = await client.put(
        "/api/category-fallback", json={"agent_id": str(test_agent.id), "mode": "apply"}, headers=auth_headers
    )
    assert r.status_code == 200 and r.json()["agent_id"] == str(test_agent.id) and r.json()["mode"] == "apply"

    # A viewer sees the choice but cannot change it.
    seen = await client.get("/api/category-fallback", headers=viewer_auth_headers)
    assert seen.json()["agent_name"] == "Test Agent" and seen.json()["agent_is_mine"] is False
    r = await client.put("/api/category-fallback", json={"agent_id": None}, headers=viewer_auth_headers)
    assert r.status_code == 403

    # Someone else's agent, or an unknown one, is not offered.
    other = Agent(user_id=uuid.uuid4(), workspace_id=test_workspace.id, name="Theirs")
    session.add(other)
    await session.commit()
    r = await client.put("/api/category-fallback", json={"agent_id": str(other.id)}, headers=auth_headers)
    assert r.status_code == 404


async def test_run_now_needs_an_agent_and_queues_a_task(client, auth_headers, test_agent):
    assert (await client.post("/api/category-fallback/run", headers=auth_headers)).status_code == 409
    await client.put("/api/category-fallback", json={"agent_id": str(test_agent.id)}, headers=auth_headers)
    with patch("app.tasks.category_fallback_tasks.categorize_workspace.delay") as delay:
        r = await client.post("/api/category-fallback/run", headers=auth_headers)
    assert r.status_code == 200 and r.json() == {"queued": True}
    assert delay.call_args.args[1] is True


async def test_accepting_sets_the_category_and_offers_a_rule_on_the_third(
    client, session, auth_headers, test_user, test_workspace, test_account, test_agent
):
    cats = await _categories(session, test_workspace, test_user)
    txs = [await _tx(session, test_account, f"UBER TRIP {i}", payee="Uber") for i in range(4)]
    for tx in txs:
        session.add(CategorySuggestion(
            workspace_id=test_workspace.id, transaction_id=tx.id,
            category_id=cats["Transport"].id, status="pending", confidence=88,
        ))
    await session.commit()

    r = await client.get("/api/category-fallback/suggestions", headers=auth_headers)
    waiting = r.json()
    assert {w["transaction_id"] for w in waiting} == {str(t.id) for t in txs}
    assert waiting[0]["category_name"] == "Transport" and waiting[0]["confidence"] == 88
    assert waiting[0]["description"].startswith("UBER TRIP")
    # The waiting list shows a debit as negative: it needs the direction.
    assert {w["type"] for w in waiting} == {"debit"}

    r = await client.post(
        "/api/category-fallback/suggestions/accept",
        json={"transaction_ids": [str(txs[0].id), str(txs[1].id)]}, headers=auth_headers,
    )
    assert r.json()["changed"] == 2 and r.json()["rule_hints"] == []

    r = await client.post(
        "/api/category-fallback/suggestions/accept", json={"transaction_ids": [str(txs[2].id)]}, headers=auth_headers
    )
    hints = r.json()["rule_hints"]
    assert len(hints) == 1 and hints[0]["field"] == "payee" and hints[0]["value"] == "Uber" and hints[0]["count"] == 3
    assert hints[0]["category_name"] == "Transport"

    r = await client.post(
        "/api/category-fallback/suggestions/reject", json={"transaction_ids": [str(txs[3].id)]}, headers=auth_headers
    )
    assert r.json() == {"rejected": 1}
    for tx in txs:
        await session.refresh(tx)
    assert [t.category_id for t in txs] == [cats["Transport"].id] * 3 + [None]


async def test_a_viewer_cannot_decide(client, viewer_auth_headers):
    r = await client.post(
        "/api/category-fallback/suggestions/accept",
        json={"transaction_ids": [str(uuid.uuid4())]}, headers=viewer_auth_headers,
    )
    assert r.status_code == 403


async def test_off_on_a_managed_instance_unless_the_operator_turns_it_on(client, auth_headers, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "managed_instance", True)
    monkeypatch.setattr(get_settings(), "managed_category_fallback", "off")
    assert not fallback.available()
    assert (await client.get("/api/category-fallback/suggestions", headers=auth_headers)).status_code == 404


async def test_on_a_managed_instance_nobody_configures_it_but_suggestions_wait(
    client, session, auth_headers, test_user, test_workspace, test_account, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "managed_instance", True)
    monkeypatch.setattr(get_settings(), "managed_category_fallback", "suggest")
    monkeypatch.setattr(get_settings(), "managed_category_fallback_provider", "openai_compatible")
    monkeypatch.setattr(get_settings(), "managed_category_fallback_model", "classifier-model")
    assert fallback.available() and not fallback.configurable()
    # The settings are the operator's: hidden here.
    assert (await client.get("/api/category-fallback", headers=auth_headers)).status_code == 404
    r = await client.put("/api/category-fallback", json={"agent_id": None}, headers=auth_headers)
    assert r.status_code == 404
    assert (await client.post("/api/category-fallback/run", headers=auth_headers)).status_code == 404

    await _categories(session, test_workspace, test_user)
    old = await _tx(session, test_account, "BEFORE IT WAS ON")

    built: list[tuple] = []

    def instance_provider(name, model):
        built.append((name, model))
        return provider

    # The first pass only notes when it started: history never goes out.
    provider = _ScriptedProvider([])
    with patch("app.agents.runtime.executor.instance_provider", side_effect=instance_provider):
        first = await fallback.run(session, test_workspace.id)
    assert first.read == 0 and provider.requests == []

    new = await _tx(session, test_account, "UBER TRIP")
    provider = _ScriptedProvider([_answer([{"t": 1, "c": 2, "confidence": 70}])])
    with patch("app.agents.runtime.executor.instance_provider", side_effect=instance_provider):
        second = await fallback.run(session, test_workspace.id)
    assert second.read == 1 and second.suggested == 1
    # The operator's model answered, and no agent exists for it: nothing in
    # the chat or the agents list.
    assert built == [("openai_compatible", "classifier-model")]
    agents = (await session.execute(select(Agent).where(Agent.workspace_id == test_workspace.id))).scalars().all()
    assert agents == []

    waiting = (await client.get("/api/category-fallback/suggestions", headers=auth_headers)).json()
    assert [w["transaction_id"] for w in waiting] == [str(new.id)]
    assert old.id != new.id


@pytest.mark.parametrize("mode", ["suggest", "apply"])
async def test_save_refuses_an_unknown_mode(session, test_user, test_workspace, mode):
    row = await fallback.save_settings(session, test_workspace.id, test_user.id, agent_id=None, mode=mode)
    assert row.mode == mode
    with pytest.raises(ValueError):
        await fallback.save_settings(session, test_workspace.id, test_user.id, agent_id=None, mode="guess")


# --- the background pass ------------------------------------------------------


def test_the_background_pass_is_scheduled_with_agents_on():
    # The suite runs with AGENTS_ENABLED on: the sweep must be on the beat,
    # whatever other optional schedules are set up.
    from app.worker import celery_app

    entry = celery_app.conf.beat_schedule.get("category-fallback-sweep")
    assert entry is not None and entry["task"] == "app.tasks.category_fallback_tasks.sweep"


def test_the_sweep_hands_each_workspace_its_own_task(monkeypatch):
    from app.tasks import category_fallback_tasks as tasks

    async def two() -> list[str]:
        return ["w1", "w2"]

    sent: list[tuple] = []
    monkeypatch.setattr(tasks, "_workspaces", two)
    monkeypatch.setattr(tasks.categorize_workspace, "delay", lambda *a: sent.append(a))
    assert tasks.sweep() == {"workspaces": 2}
    assert sent == [("w1", False), ("w2", False)]


# --- the notification ---------------------------------------------------------


async def test_one_notification_counts_every_suggestion_and_goes_when_none_wait(
    client, session, auth_headers, test_user, test_workspace, test_account, test_agent
):
    from app.models.notification import Notification

    async def told() -> list[Notification]:
        rows = (
            await session.execute(
                select(Notification).where(
                    Notification.workspace_id == test_workspace.id,
                    Notification.kind == "category_suggestions",
                    Notification.resolved_at.is_(None),
                )
            )
        ).scalars().all()
        for row in rows:
            await session.refresh(row)
        return list(rows)

    await _categories(session, test_workspace, test_user)
    for i in range(2):
        await _tx(session, test_account, f"COFFEE {i}")
    await _settings(session, test_workspace, test_agent)
    provider = _ScriptedProvider([_answer([{"t": 1, "c": 1}, {"t": 2, "c": 1}])])
    with patch("app.agents.runtime.executor._provider_for", return_value=provider):
        await fallback.run(session, test_workspace.id, backfill=True)
    [row] = await told()
    assert row.data["count"] == 2
    # The person read it an hour ago.
    asked_at = datetime.now(timezone.utc) - timedelta(hours=1)
    row.notified_at, row.read_at = asked_at, asked_at
    await session.commit()

    # More arrive: the same notification counts them and asks again, unread.
    await _tx(session, test_account, "COFFEE 3")
    provider = _ScriptedProvider([_answer([{"t": 1, "c": 1}])])
    with patch("app.agents.runtime.executor._provider_for", return_value=provider):
        await fallback.run(session, test_workspace.id, backfill=True)
    [row] = await told()
    assert row.data["count"] == 3
    notified = row.notified_at if row.notified_at.tzinfo else row.notified_at.replace(tzinfo=timezone.utc)
    assert row.read_at is None and notified > asked_at

    # Fewer is not news: the count drops and it stays read.
    row.read_at = datetime.now(timezone.utc)
    await session.commit()
    pending = [s.transaction_id for s in await fallback.pending_suggestions(session, test_workspace.id)]
    await fallback.reject(session, test_workspace.id, pending[:1])
    [row] = await told()
    assert row.data["count"] == 2 and row.read_at is not None

    # Deciding them all resolves it.
    await fallback.accept(session, test_workspace.id, pending[1:])
    assert await told() == []


# --- what changes while it runs, and the decisions -------------------------------


async def _pending(session, workspace, tx, category, **over):
    session.add(CategorySuggestion(
        workspace_id=workspace.id, transaction_id=tx.id, category_id=category.id,
        status=over.pop("status", "pending"), confidence=80, **over,
    ))
    await session.commit()


async def test_a_managed_run_starts_its_own_cutoff_on_a_row_without_one(
    session, test_user, test_workspace, test_account, monkeypatch
):
    from app.core.config import get_settings

    # A row left by the self-hosted settings, with no agent and no cutoff.
    session.add(CategoryFallbackSettings(workspace_id=test_workspace.id, agent_id=None, enabled_at=None))
    await session.commit()
    await _categories(session, test_workspace, test_user)
    await _tx(session, test_account, "HISTORY")
    monkeypatch.setattr(get_settings(), "managed_instance", True)
    monkeypatch.setattr(get_settings(), "managed_category_fallback", "suggest")

    provider = _ScriptedProvider([])
    with patch("app.agents.runtime.executor.instance_provider", return_value=provider):
        result = await fallback.run(session, test_workspace.id)
    assert result.read == 0 and provider.requests == []


async def test_nothing_is_sent_when_the_rules_module_is_off(
    session, test_user, test_workspace, test_account, monkeypatch
):
    from app.core.config import get_settings

    # A module allowlist only applies on a managed instance.
    monkeypatch.setattr(get_settings(), "managed_instance", True)
    monkeypatch.setattr(get_settings(), "managed_category_fallback", "suggest")
    workspace_id = test_workspace.id
    await _categories(session, test_workspace, test_user)
    test_workspace.module_allowlist = ["transactions"]
    await session.commit()

    provider = _ScriptedProvider([])
    with patch("app.agents.runtime.executor.instance_provider", return_value=provider):
        await fallback.run(session, workspace_id)  # notes the cutoff
        await _tx(session, test_account, "UBER TRIP")
        result = await fallback.run(session, workspace_id)
    assert result.status == "cannot_run" and provider.requests == []


async def test_a_run_stops_when_the_agent_is_removed_between_batches(
    session, test_user, test_workspace, test_account, test_agent, monkeypatch
):
    await _categories(session, test_workspace, test_user)
    for i in range(3):
        await _tx(session, test_account, f"SHOP {i}")
    await _settings(session, test_workspace, test_agent)
    monkeypatch.setattr(fallback, "BATCH_SIZE", 2)

    class TurnsItOff(_ScriptedProvider):
        async def chat(self, messages, **kwargs):
            # Someone picks "Leave uncategorized" while the model answers.
            await session.execute(
                update(CategoryFallbackSettings)
                .where(CategoryFallbackSettings.workspace_id == test_workspace.id)
                .values(agent_id=None)
            )
            await session.commit()
            return await super().chat(messages, **kwargs)

    provider = TurnsItOff([_answer([{"t": 1, "c": 1}, {"t": 2, "c": 1}])])
    with patch("app.agents.runtime.executor._provider_for", return_value=provider):
        result = await fallback.run(session, test_workspace.id, backfill=True)
    # The first answer is dropped and the third transaction never goes out.
    assert result.status == "stopped" and len(provider.requests) == 1
    assert (await session.execute(select(CategorySuggestion))).first() is None


async def test_accept_never_replaces_a_category_or_writes_a_transfer_leg(
    session, test_user, test_workspace, test_account
):
    cats = await _categories(session, test_workspace, test_user)
    chosen = await _tx(session, test_account, "PICKED BY A PERSON")
    leg = await _tx(session, test_account, "NOW A TRANSFER")
    plain = await _tx(session, test_account, "STILL OPEN")
    for tx in (chosen, leg, plain):
        await _pending(session, test_workspace, tx, cats["Transport"])
    chosen.category_id = cats["Groceries"].id
    leg.transfer_pair_id = uuid.uuid4()
    await session.commit()

    waiting = await fallback.pending_suggestions(session, test_workspace.id)
    assert [w.transaction_id for w in waiting] == [plain.id]

    changed, _ = await fallback.accept(session, test_workspace.id, [chosen.id, leg.id, plain.id])
    assert changed == 1
    for tx in (chosen, leg, plain):
        await session.refresh(tx)
    assert chosen.category_id == cats["Groceries"].id
    assert leg.category_id is None
    assert plain.category_id == cats["Transport"].id


async def test_a_rejected_suggestion_cannot_be_accepted_after(
    session, test_user, test_workspace, test_account
):
    cats = await _categories(session, test_workspace, test_user)
    tx = await _tx(session, test_account, "COFFEE")
    await _pending(session, test_workspace, tx, cats["Groceries"])
    assert await fallback.reject(session, test_workspace.id, [tx.id]) == 1
    changed, _ = await fallback.accept(session, test_workspace.id, [tx.id])
    await session.refresh(tx)
    assert changed == 0 and tx.category_id is None
    row = (await session.execute(select(CategorySuggestion))).scalar_one()
    assert row.status == "rejected"


async def test_accept_all_writes_everything_or_nothing(
    session, test_user, test_workspace, test_account, monkeypatch
):
    from app.services import transaction_service

    cats = await _categories(session, test_workspace, test_user)
    first = await _tx(session, test_account, "ONE")
    second = await _tx(session, test_account, "TWO")
    await _pending(session, test_workspace, first, cats["Groceries"])
    await _pending(session, test_workspace, second, cats["Transport"])

    real = transaction_service.bulk_update_category
    calls = 0

    async def second_fails(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ValueError("Category not found")
        return await real(*args, **kwargs)

    monkeypatch.setattr(transaction_service, "bulk_update_category", second_fails)
    with pytest.raises(ValueError):
        await fallback.accept(session, test_workspace.id, [first.id, second.id])
    for tx in (first, second):
        await session.refresh(tx)
        assert tx.category_id is None
    statuses = {s.status for s in (await session.execute(select(CategorySuggestion))).scalars()}
    assert statuses == {"pending"}


async def test_an_applied_category_that_cannot_be_written_is_read_again(
    session, test_user, test_workspace, test_account, test_agent, monkeypatch
):
    from app.services import transaction_service

    await _categories(session, test_workspace, test_user)
    tx = await _tx(session, test_account, "UBER TRIP")
    await _settings(session, test_workspace, test_agent, mode="apply")

    async def gone(*args, **kwargs):
        raise ValueError("Category not found")

    monkeypatch.setattr(transaction_service, "bulk_update_category", gone)
    workspace_id = test_workspace.id
    provider = _ScriptedProvider([_answer([{"t": 1, "c": 2}])])
    with patch("app.agents.runtime.executor._provider_for", return_value=provider):
        result = await fallback.run(session, workspace_id, backfill=True)
    assert result.applied == 0
    # No record of an answer that never landed: the row is read again later.
    assert (await session.execute(select(CategorySuggestion))).first() is None
    assert await fallback.count_waiting(session, workspace_id) == 1
    await session.refresh(tx)
    assert tx.category_id is None


def test_older_ones_wait_for_a_running_pass_and_a_scheduled_one_skips(monkeypatch):
    from app.tasks import category_fallback_tasks as tasks

    async def busy(workspace_id, backfill):
        return {"status": "busy"}

    later: list[tuple] = []
    monkeypatch.setattr(tasks, "_categorize", busy)
    monkeypatch.setattr(
        tasks.categorize_workspace, "apply_async", lambda args, countdown: later.append((args, countdown))
    )
    workspace = str(uuid.uuid4())
    assert tasks.categorize_workspace(workspace, True) == {"status": "retrying"}
    # It waits for the running pass instead of spending its retries at once.
    assert later == [((workspace, True, 1), tasks._BUSY_RETRY_SECONDS)] and tasks._BUSY_RETRY_SECONDS > 0
    assert tasks.categorize_workspace(workspace, False) == {"status": "busy"}
    assert tasks.categorize_workspace(workspace, True, tasks._BUSY_RETRIES) == {"status": "busy"}
    assert len(later) == 1


async def test_a_run_stops_when_the_mode_changes_between_batches(
    session, test_user, test_workspace, test_account, test_agent, monkeypatch
):
    await _categories(session, test_workspace, test_user)
    for i in range(3):
        await _tx(session, test_account, f"SHOP {i}")
    await _settings(session, test_workspace, test_agent, mode="apply")
    workspace_id = test_workspace.id
    monkeypatch.setattr(fallback, "BATCH_SIZE", 2)

    class SwitchesToSuggest(_ScriptedProvider):
        async def chat(self, messages, **kwargs):
            await session.execute(
                update(CategoryFallbackSettings)
                .where(CategoryFallbackSettings.workspace_id == workspace_id)
                .values(mode="suggest")
            )
            await session.commit()
            return await super().chat(messages, **kwargs)

    provider = SwitchesToSuggest([_answer([{"t": 1, "c": 1}, {"t": 2, "c": 1}])])
    with patch("app.agents.runtime.executor._provider_for", return_value=provider):
        result = await fallback.run(session, workspace_id, backfill=True)
    # Nothing is applied without review once the person asked for review.
    assert result.status == "stopped" and result.applied == 0
    assert (await session.execute(select(CategorySuggestion))).first() is None


async def test_a_row_ignored_during_a_run_is_not_sent_in_a_later_batch(
    session, test_user, test_workspace, test_account, test_agent, monkeypatch
):
    await _categories(session, test_workspace, test_user)
    await _tx(session, test_account, "FIRST", date=date(2026, 12, 3))
    later = await _tx(session, test_account, "IGNORED MEANWHILE", date=date(2026, 12, 1))
    await _settings(session, test_workspace, test_agent)
    workspace_id, later_id = test_workspace.id, later.id
    monkeypatch.setattr(fallback, "BATCH_SIZE", 1)

    class IgnoresTheSecond(_ScriptedProvider):
        async def chat(self, messages, **kwargs):
            await session.execute(
                update(Transaction).where(Transaction.id == later_id).values(is_ignored=True)
            )
            await session.commit()
            return await super().chat(messages, **kwargs)

    provider = IgnoresTheSecond([_answer([{"t": 1, "c": 1}])])
    with patch("app.agents.runtime.executor._provider_for", return_value=provider):
        result = await fallback.run(session, workspace_id, backfill=True)
    assert result.read == 1 and len(provider.requests) == 1
    assert "IGNORED MEANWHILE" not in provider.requests[0][1].content


async def test_a_run_stops_when_its_lease_is_lost(
    session, test_user, test_workspace, test_account, test_agent
):
    await _categories(session, test_workspace, test_user)
    await _tx(session, test_account, "UBER TRIP")
    await _settings(session, test_workspace, test_agent)

    async def lost() -> bool:
        return False

    provider = _ScriptedProvider([])
    with patch("app.agents.runtime.executor._provider_for", return_value=provider):
        result = await fallback.run(session, test_workspace.id, backfill=True, heartbeat=lost)
    assert result.status == "stopped" and provider.requests == []


async def test_user_cleared_synced_rows_are_excluded_before_run_limit(
    session, test_user, test_workspace, test_account, test_agent, monkeypatch
):
    """Explicitly cleared synced rows (via `USER_EDITED_CATEGORY_KEY` or a
    legacy non-empty `SYNC_CATEGORY_KEY` snapshot) must be skipped before
    applying `RUN_LIMIT` so older untouched transactions still reach the model."""
    from app.models.transaction import (
        SYNC_CATEGORY_KEY,
        USER_EDITED_CATEGORY_KEY,
        USER_EDITED_KEY,
    )

    cats = await _categories(session, test_workspace, test_user)
    cleared_new = await _tx(
        session,
        test_account,
        "CLEARED NEW",
        date=date(2026, 12, 10),
        source="sync",
        raw_data={SYNC_CATEGORY_KEY: "", USER_EDITED_KEY: True, USER_EDITED_CATEGORY_KEY: True},
    )
    cleared_legacy = await _tx(
        session,
        test_account,
        "CLEARED LEGACY",
        date=date(2026, 12, 9),
        source="sync",
        raw_data={SYNC_CATEGORY_KEY: str(cats["Groceries"].id), USER_EDITED_KEY: True},
    )
    older_eligible = await _tx(
        session,
        test_account,
        "ELIGIBLE OLDER",
        date=date(2026, 12, 1),
        source="sync",
        raw_data={SYNC_CATEGORY_KEY: ""},
    )
    await _settings(session, test_workspace, test_agent, mode="apply")
    monkeypatch.setattr(fallback, "RUN_LIMIT", 2)

    assert await fallback.count_waiting(session, test_workspace.id) == 1

    provider = _ScriptedProvider([_answer([{"t": 1, "c": 1}])])
    with patch("app.agents.runtime.executor._provider_for", return_value=provider):
        result = await fallback.run(session, test_workspace.id, backfill=True)

    assert result.status == "done"
    assert result.read == 1
    assert result.applied == 1
    assert "ELIGIBLE OLDER" in provider.requests[0][1].content
    assert "CLEARED NEW" not in provider.requests[0][1].content
    assert "CLEARED LEGACY" not in provider.requests[0][1].content

    reloaded_older = await session.get(Transaction, older_eligible.id, populate_existing=True)
    reloaded_new = await session.get(Transaction, cleared_new.id, populate_existing=True)
    reloaded_legacy = await session.get(Transaction, cleared_legacy.id, populate_existing=True)
    assert reloaded_older is not None and reloaded_older.category_id == cats["Groceries"].id
    assert reloaded_new is not None and reloaded_new.category_id is None
    assert reloaded_legacy is not None and reloaded_legacy.category_id is None


async def test_pages_of_one_date_are_read_in_a_total_order(
    session, test_user, test_workspace, test_account, test_agent, monkeypatch
):
    """Rows sharing a date and a creation time can come back in any order from
    one page to the next, so one is read twice and another never."""
    from sqlalchemy import event

    from app.models.transaction import USER_EDITED_CATEGORY_KEY, USER_EDITED_KEY

    await _categories(session, test_workspace, test_user)
    cleared = {USER_EDITED_KEY: True, USER_EDITED_CATEGORY_KEY: True}
    same_moment = datetime(2026, 12, 1, tzinfo=timezone.utc)
    for n in range(6):
        await _tx(
            session, test_account, f"SHOP {'ABCDEF'[n]}", source="sync", created_at=same_moment,
            # Inserted in the opposite order of their ids.
            id=uuid.UUID(int=6 - n), raw_data=cleared if n % 2 else {},
        )
    await _settings(session, test_workspace, test_agent)
    monkeypatch.setattr(fallback, "RUN_LIMIT", 2)

    pages: list[str] = []

    def record(_conn, _cursor, statement, *_):
        if "LIMIT" in statement and "FROM transactions" in statement:
            pages.append(statement)

    sync_engine = session.get_bind()
    event.listen(sync_engine, "before_cursor_execute", record)
    try:
        provider = _ScriptedProvider([_answer([{"t": 1, "c": 1}, {"t": 2, "c": 1}])])
        with patch("app.agents.runtime.executor._provider_for", return_value=provider):
            result = await fallback.run(session, test_workspace.id, backfill=True)
    finally:
        event.remove(sync_engine, "before_cursor_execute", record)

    assert result.read == 2
    asked = provider.requests[0][1].content
    assert [shop for shop in "ABCDEF" if f"SHOP {shop}" in asked] == ["C", "E"]
    assert len(pages) > 1
    for statement in pages:
        order = statement.rsplit("ORDER BY", 1)[1].split("LIMIT")[0]
        assert order.strip().endswith("transactions.id")


async def test_a_row_added_between_pages_does_not_repeat_another(
    session, test_user, test_workspace, test_account, test_agent, monkeypatch
):
    """A newer row landing while the pages are read pushes the others down; the
    next page still starts after the last row read."""
    from app.models.transaction import USER_EDITED_CATEGORY_KEY, USER_EDITED_KEY

    await _categories(session, test_workspace, test_user)
    cleared = {USER_EDITED_KEY: True, USER_EDITED_CATEGORY_KEY: True}
    for n, shop in enumerate("ABCD"):
        await _tx(
            session, test_account, f"SHOP {shop}", source="sync",
            date=date(2026, 12, 8 - n), raw_data=cleared if shop == "A" else {},
        )
    await _settings(session, test_workspace, test_agent)
    monkeypatch.setattr(fallback, "RUN_LIMIT", 2)

    execute = session.execute
    pages = 0

    async def execute_then_add(statement, *args, **kwargs):
        nonlocal pages
        result = await execute(statement, *args, **kwargs)
        if getattr(statement, "_limit", None) == 2:
            pages += 1
            if pages == 1:
                await _tx(session, test_account, "SHOP NEW", source="sync", date=date(2026, 12, 9))
        return result

    monkeypatch.setattr(session, "execute", execute_then_add)
    provider = _ScriptedProvider([_answer([{"t": 1, "c": 1}, {"t": 2, "c": 1}])])
    with patch("app.agents.runtime.executor._provider_for", return_value=provider):
        result = await fallback.run(session, test_workspace.id, backfill=True)

    assert pages == 2
    assert (result.status, result.read) == ("done", 2)
    asked = provider.requests[0][1].content
    assert [asked.count(f"SHOP {shop}") for shop in "BCD"] == [1, 1, 0]


async def test_a_row_moved_back_between_pages_does_not_hold_the_cursor(
    session, test_user, test_workspace, test_account, test_agent, monkeypatch
):
    """The next page starts after the date the last row has now, not the one the
    session kept from an earlier page: with the kept date, a page whose last row
    moved back came again and again."""
    from app.models.transaction import USER_EDITED_CATEGORY_KEY, USER_EDITED_KEY

    await _categories(session, test_workspace, test_user)
    cleared = {USER_EDITED_KEY: True, USER_EDITED_CATEGORY_KEY: True}
    rows = {}
    for shop, day in (("A", 9), ("B", 8), ("Y", 5)):
        rows[shop] = await _tx(
            session, test_account, f"SHOP {shop}", source="sync", date=date(2026, 12, day), raw_data=cleared
        )
    await _tx(session, test_account, "SHOP C", source="sync", date=date(2026, 11, 30))
    await _settings(session, test_workspace, test_agent)
    monkeypatch.setattr(fallback, "RUN_LIMIT", 2)

    execute = session.execute
    pages = 0

    async def execute_then_move(statement, *args, **kwargs):
        nonlocal pages
        result = await execute(statement, *args, **kwargs)
        if getattr(statement, "_limit", None) == 2:
            pages += 1
            assert pages < 10, "the same page keeps coming back"
            if pages == 1:
                # B, already read on the first page, moves back past Y; the session keeps the old date.
                await execute(
                    update(Transaction)
                    .where(Transaction.id == rows["B"].id)
                    .values(date=date(2026, 12, 4))
                    .execution_options(synchronize_session=False)
                )
        return result

    monkeypatch.setattr(session, "execute", execute_then_move)
    provider = _ScriptedProvider([_answer([{"t": 1, "c": 1}])])
    with patch("app.agents.runtime.executor._provider_for", return_value=provider):
        result = await fallback.run(session, test_workspace.id, backfill=True)

    assert (result.status, result.read) == ("done", 1)
    assert "SHOP C" in provider.requests[0][1].content
    assert pages == 3


# --- correcting, filing similar ones, learning -------------------------------



@pytest.mark.parametrize(
    ("first", "second"),
    [
        # Debit purchases at different shops are not one place.
        ("COMPRA CARTAO - No estabelecimento PADARIA EXEMPLO SALVADOR", "COMPRA CARTAO - No estabelecimento POSTO EXEMPLO"),
        ("Compra no débito - MERCADO EXEMPLO", "Compra no débito - FARMACIA EXEMPLO"),
        # Pix to two people who share a first name are not one person.
        ("PIX ENVIADO - Cp :12345678-Ana Ribeiro Alves", "PIX ENVIADO - Cp :12345678-Ana Souza Lima"),
        ("PIX ENVIADO INTERNO - 00001 123456789 MARTA PEREIRA", "PIX ENVIADO INTERNO - 00001 987654321 MARTA LIMA"),
        ("Transferência enviada pelo Pix|Ana Ribeiro", "Transferência enviada pelo Pix|Ana Souza"),
    ],
)
def test_the_similarity_key_looks_past_how_the_money_moved(first, second):
    assert fallback.similarity_key(first) != fallback.similarity_key(second)


def test_the_similarity_key_still_groups_one_merchant_across_payment_leads():
    assert (
        fallback.similarity_key("PIX ENVIADO - Cp :12345678-IFOODCOM AGENCIA DE RESTAURANTES")
        == fallback.similarity_key("PIX ENVIADO - Cp :87654321-IFOODCOM AGENCIA DE RESTAURANTES ONLINE")
        == "ifoodcom agencia de restaurantes"
    )
    assert fallback.similarity_key("COMPRA CARTAO - No estabelecimento PADARIA EXEMPLO") == "padaria exemplo"


def test_the_prompt_says_the_payment_method_is_not_the_purpose():
    assert "how the money moved" in fallback._SYSTEM
    assert "answer null" in fallback._SYSTEM

def test_the_similarity_key_ignores_numbers_case_and_accents():
    assert fallback.similarity_key("UBER *TRIP 1234") == fallback.similarity_key("Uber trip 5678") == "uber trip"
    assert fallback.similarity_key("Padaria São João 12/03") == fallback.similarity_key("PADARIA SAO JOAO 15/04")
    assert fallback.similarity_key("PIX ENVIADO JOAO") != fallback.similarity_key("PIX ENVIADO MARIA")
    assert fallback.similarity_key("12345 / 67") == ""


@pytest.mark.parametrize(
    ("first", "second", "key"),
    [
        ("Пятёрочка 1", "ПЯТЁРОЧКА 5", "пятёрочка"),
        ("Сільпо 12/03", "СІЛЬПО 15/04", "сільпо"),
        ("セブンイレブン 1", "セブンイレブン 3", "セブンイレブン"),
        ("ファミリーマート店 0012", "ファミリーマート店 0345", "ファミリーマート店"),
        ("美团外卖 12345", "美团外卖 67890", "美团外卖"),
        ("ΣΚΛΑΒΕΝΙΤΗΣ 12", "Σκλαβενίτης 34", "σκλαβενιτησ"),
        ("שופרסל דיל 123", "שופרסל דיל 456", "שופרסל דיל"),
        ("बिग बाज़ार 01", "बिग बाज़ार 02", "बिग बाज़ार"),
    ],
)
def test_the_similarity_key_keeps_letters_of_every_alphabet(first, second, key):
    # Only digits, punctuation, case and (Greek) accents set them apart:
    # they name one place.
    expected = unicodedata.normalize("NFC", key)
    assert fallback.similarity_key(first) == fallback.similarity_key(second) == expected


def test_the_similarity_key_is_the_same_for_a_greek_description_in_either_case():
    # "ᾀ" uppercases to two letters, "ἈΙ": case has to go before the accents.
    assert fallback.similarity_key("ᾀBC 1") == fallback.similarity_key("ἈΙBC 1") == "αιbc"


def test_the_similarity_key_lowercases_letters_written_in_another_form():
    # Mathematical bold "𝐀𝐁𝐂" is "ABC" once its form goes.
    assert fallback.similarity_key("𝐀𝐁𝐂 1") == fallback.similarity_key("ABC 2") == "abc"


def test_the_similarity_key_keeps_the_marks_that_change_a_letter_outside_latin():
    # A Latin accent goes ("SAO" is "São"), but a mark that makes another
    # letter in its own script stays: "ブ" is not "フ".
    assert fallback.similarity_key("ブック 1") != fallback.similarity_key("フック 1")
    assert fallback.similarity_key("Padaria São João") == "padaria sao joao"


async def test_a_person_corrects_the_suggestion_and_files_similar_ones_with_it(
    client, session, auth_headers, test_user, test_workspace, test_account
):
    cats = await _categories(session, test_workspace, test_user)
    first = await _tx(session, test_account, "PADARIA SAO JOAO 12/03")
    queued = await _tx(session, test_account, "Padaria São João 15/04")
    unread = await _tx(session, test_account, "PADARIA SAO JOAO 02/05")
    done = await _tx(session, test_account, "PADARIA SAO JOAO 09/05", category_id=cats["Transport"].id)
    other = await _tx(session, test_account, "UBER TRIP")
    for tx in (first, queued):
        session.add(CategorySuggestion(
            workspace_id=test_workspace.id, transaction_id=tx.id, category_id=cats["Transport"].id, status="pending",
        ))
    await session.commit()

    r = await client.get(f"/api/category-fallback/suggestions/{first.id}/similar", headers=auth_headers)
    assert r.status_code == 200 and r.json()["total"] == 2
    similar = {s["transaction_id"]: s for s in r.json()["transactions"]}
    # Uncategorized ones only, read by the agent or not; never the row itself.
    assert set(similar) == {str(queued.id), str(unread.id)}
    assert similar[str(queued.id)]["suggested_category_id"] == str(cats["Transport"].id)
    assert similar[str(queued.id)]["type"] == "debit"
    assert similar[str(unread.id)]["suggested_category_id"] is None

    groceries = str(cats["Groceries"].id)
    r = await client.post(
        "/api/category-fallback/suggestions/decide",
        json={"decisions": [
            {"transaction_id": str(t.id), "category_id": groceries} for t in (first, queued, unread, done)
        ]},
        headers=auth_headers,
    )
    assert r.status_code == 200 and r.json()["changed"] == 3
    for tx in (first, queued, unread, done, other):
        await session.refresh(tx)
    assert [t.category_id for t in (first, queued, unread)] == [cats["Groceries"].id] * 3
    # A category set before is never replaced, and an unrelated row is untouched.
    assert done.category_id == cats["Transport"].id and other.category_id is None

    rows = {s.transaction_id: s for s in (await session.execute(select(CategorySuggestion))).scalars()}
    assert rows[first.id].status == "corrected" and rows[first.id].category_id == cats["Transport"].id
    assert rows[first.id].final_category_id == cats["Groceries"].id
    # Filed along with it, though the agent never read it: no second read later.
    assert rows[unread.id].status == "corrected" and rows[unread.id].category_id is None
    assert done.id not in rows
    assert await fallback.pending_suggestions(session, test_workspace.id) == []

    # Keeping the agent's category is an acceptance, and corrections count
    # towards the rule offer.
    more = [await _tx(session, test_account, f"PADARIA SAO JOAO {d}/06") for d in (1, 2)]
    session.add(CategorySuggestion(
        workspace_id=test_workspace.id, transaction_id=more[0].id, category_id=cats["Groceries"].id, status="pending",
    ))
    await session.commit()
    r = await client.post(
        "/api/category-fallback/suggestions/decide",
        json={"decisions": [{"transaction_id": str(more[0].id), "category_id": groceries}]},
        headers=auth_headers,
    )
    assert r.json()["changed"] == 1
    hints = r.json()["rule_hints"]
    assert len(hints) == 1 and hints[0]["category_name"] == "Groceries" and hints[0]["count"] == 4
    # The rule matches every one of them: what they all contain, dates left out.
    assert hints[0]["field"] == "description" and hints[0]["value"] == "PADARIA SAO JOAO"
    row = (await session.execute(
        select(CategorySuggestion).where(CategorySuggestion.transaction_id == more[0].id)
    )).scalar_one()
    assert row.status == "accepted" and row.final_category_id == cats["Groceries"].id


async def test_deciding_a_category_from_another_workspace_is_refused(client, session, auth_headers, test_account):
    tx = await _tx(session, test_account, "UBER TRIP")
    r = await client.post(
        "/api/category-fallback/suggestions/decide",
        json={"decisions": [{"transaction_id": str(tx.id), "category_id": str(uuid.uuid4())}]},
        headers=auth_headers,
    )
    assert r.status_code == 409
    await session.refresh(tx)
    assert tx.category_id is None


async def test_a_viewer_cannot_correct(client, viewer_auth_headers):
    r = await client.post(
        "/api/category-fallback/suggestions/decide",
        json={"decisions": [{"transaction_id": str(uuid.uuid4()), "category_id": str(uuid.uuid4())}]},
        headers=viewer_auth_headers,
    )
    assert r.status_code == 403


async def test_similar_is_scoped_to_the_workspace(client, auth_headers):
    r = await client.get(f"/api/category-fallback/suggestions/{uuid.uuid4()}/similar", headers=auth_headers)
    assert r.status_code == 404


async def test_the_agent_reads_back_what_the_person_decided(
    session, test_user, test_workspace, test_account, test_agent
):
    cats = await _categories(session, test_workspace, test_user)
    corrected = await _tx(session, test_account, "PADARIA SAO JOAO 12/03")
    rejected = await _tx(session, test_account, "XYZ*7781")
    session.add_all([
        CategorySuggestion(
            workspace_id=test_workspace.id, transaction_id=corrected.id, category_id=cats["Transport"].id,
            final_category_id=cats["Groceries"].id, status="corrected", decided_at=datetime.now(timezone.utc),
        ),
        CategorySuggestion(
            workspace_id=test_workspace.id, transaction_id=rejected.id, category_id=cats["Transport"].id,
            status="rejected", decided_at=datetime.now(timezone.utc),
        ),
    ])
    await session.commit()
    await _tx(session, test_account, "PADARIA SAO JOAO 20/06")
    await _settings(session, test_workspace, test_agent)

    provider = _ScriptedProvider([_answer([{"t": 1, "c": 1, "confidence": 95}])])
    with patch("app.agents.runtime.executor._provider_for", return_value=provider):
        await fallback.run(session, test_workspace.id, backfill=True)

    prompt = provider.requests[0][1].content
    # Groceries is 1, Transport 2, in name order.
    assert '"PADARIA SAO JOAO 12/03" (expense) is 1. Groceries' in prompt
    assert '"XYZ*7781" (expense) is not 2. Transport' in prompt




async def test_each_transaction_of_a_batch_gets_its_own_past_decision_first(
    session, test_user, test_workspace, test_account
):
    cats = await _categories(session, test_workspace, test_user)
    extra = [Category(user_id=test_user.id, workspace_id=test_workspace.id, name=f"Cat {i}") for i in range(4)]
    session.add_all(extra)
    await session.commit()
    now = datetime.now(timezone.utc)
    # The padaria was filed under many categories, all newer than the one
    # decision on the gas station.
    old = await _tx(session, test_account, "SHELL OIL 57410")
    session.add(CategorySuggestion(
        workspace_id=test_workspace.id, transaction_id=old.id, category_id=cats["Transport"].id,
        final_category_id=cats["Transport"].id, status="accepted", decided_at=now - timedelta(days=30),
    ))
    for i, cat in enumerate(extra):
        tx = await _tx(session, test_account, f"PADARIA SAO JOAO {i}/06")
        session.add(CategorySuggestion(
            workspace_id=test_workspace.id, transaction_id=tx.id, category_id=cat.id,
            final_category_id=cat.id, status="corrected", decided_at=now - timedelta(minutes=i),
        ))
    await session.commit()

    batch = [fallback._Row(uuid.uuid4(), d, None, "debit", Decimal("-5"), "USD", date(2026, 12, 1))
             for d in ("PADARIA SAO JOAO 20/06", "SHELL OIL 99999")]
    past = await fallback.past_decisions(session, test_workspace.id, batch, limit=2)
    # Two slots: one for each transaction of the batch, not both for the padaria.
    assert {fallback.similarity_key(d.description) for d in past} == {"padaria sao joao", "shell oil"}


async def test_similar_keeps_income_and_expenses_apart(session, test_workspace, test_account):
    """A Pix sent to someone and one received from them share a key."""
    sent = await _tx(session, test_account, "PIX ENVIADO - Cp :12345678-Ana Ribeiro Alves")
    await _tx(session, test_account, "PIX ENVIADO - Cp :87654321-Ana Ribeiro Alves")
    await _tx(session, test_account, "PIX RECEBIDO - Cp :12345678-Ana Ribeiro Alves", type="credit", amount="40")
    listed, total = await fallback.similar(session, test_workspace.id, sent.id)
    assert total == 1
    assert [row.description for row in listed] == ["PIX ENVIADO - Cp :87654321-Ana Ribeiro Alves"]


async def test_similar_reports_the_total_when_more_than_listed(session, test_workspace, test_account):
    first = await _tx(session, test_account, "UBER TRIP 1")
    for i in range(3):
        await _tx(session, test_account, f"UBER TRIP {i + 2}")
    listed, total = await fallback.similar(session, test_workspace.id, first.id, limit=2)
    assert len(listed) == 2 and total == 3


async def test_deciding_skips_a_row_already_filed_under_the_same_category(
    session, test_user, test_workspace, test_account
):
    cats = await _categories(session, test_workspace, test_user)
    filed = await _tx(session, test_account, "UBER TRIP", category_id=cats["Transport"].id)
    session.add(CategorySuggestion(
        workspace_id=test_workspace.id, transaction_id=filed.id, category_id=cats["Groceries"].id, status="rejected",
    ))
    await session.commit()
    changed, _ = await fallback.decide(session, test_workspace.id, [(filed.id, cats["Transport"].id)])
    assert changed == 0
    row = (await session.execute(
        select(CategorySuggestion).where(CategorySuggestion.transaction_id == filed.id)
    )).scalar_one()
    assert row.status == "rejected" and row.final_category_id is None


async def test_history_for_a_transaction_is_its_own_direction_first(
    session, test_user, test_workspace, test_account
):
    """A received Pix from Ana says nothing about one sent to her."""
    cats = await _categories(session, test_workspace, test_user)
    now = datetime.now(timezone.utc)
    received = await _tx(session, test_account, "PIX RECEBIDO - Cp :1-Ana Ribeiro Alves", type="credit", amount="40")
    sent = await _tx(session, test_account, "PIX ENVIADO - Cp :1-Ana Ribeiro Alves")
    session.add_all([
        CategorySuggestion(
            workspace_id=test_workspace.id, transaction_id=received.id, category_id=cats["Groceries"].id,
            final_category_id=cats["Groceries"].id, status="accepted", decided_at=now,
        ),
        CategorySuggestion(
            workspace_id=test_workspace.id, transaction_id=sent.id, category_id=cats["Transport"].id,
            final_category_id=cats["Transport"].id, status="accepted", decided_at=now - timedelta(minutes=1),
        ),
    ])
    await session.commit()
    batch = [fallback._Row(uuid.uuid4(), "PIX ENVIADO - Cp :2-Ana Ribeiro Alves", None, "debit",
                           Decimal("-5"), "USD", date(2026, 12, 1))]

    past = await fallback.past_decisions(session, test_workspace.id, batch, limit=1)

    assert [(d.category_id, d.type) for d in past] == [(cats["Transport"].id, "debit")]
    prompt = fallback._prompt(list(cats.values()), batch, "", past)
    assert "(expense)" in prompt


async def test_history_the_other_way_round_is_left_out(session, test_user, test_workspace, test_account):
    """The only decision is on a received Pix: a sent one to the same person gets none."""
    cats = await _categories(session, test_workspace, test_user)
    received = await _tx(session, test_account, "PIX RECEBIDO - Cp :1-Ana Ribeiro Alves", type="credit", amount="40")
    session.add(CategorySuggestion(
        workspace_id=test_workspace.id, transaction_id=received.id, category_id=cats["Groceries"].id,
        final_category_id=cats["Groceries"].id, status="accepted", decided_at=datetime.now(timezone.utc),
    ))
    await session.commit()
    batch = [fallback._Row(uuid.uuid4(), "PIX ENVIADO - Cp :2-Ana Ribeiro Alves", None, "debit",
                           Decimal("-5"), "USD", date(2026, 12, 1))]
    assert await fallback.past_decisions(session, test_workspace.id, batch) == []


def test_a_rule_offer_never_stops_at_the_payment_lead():
    assert fallback._shared_start([
        "PIX ENVIADO - Cp :11111111-IFOODCOM AGENCIA DE RESTAURANTES",
        "PIX ENVIADO - Cp :22222222-IFOODCOM AGENCIA DE RESTAURANTES ONLINE",
        "Transferência enviada pelo Pix|IFOODCOM AGENCIA",
    ]) == "IFOODCOM AGENCIA"
    # Nothing past the lead in common: no rule to offer.
    assert fallback._shared_start([
        "PIX ENVIADO - Cp :11111111-IFOODCOM",
        "PIX ENVIADO - Cp :22222222-RAPPI",
    ]) == ""


async def test_a_decision_whose_category_is_gone_teaches_nothing(session, test_user, test_workspace, test_account):
    cats = await _categories(session, test_workspace, test_user)
    tx = await _tx(session, test_account, "SHELL OIL 1")
    # Corrected from Transport to a category deleted since: the agent's
    # Transport must not come back as the person's choice.
    session.add(CategorySuggestion(
        workspace_id=test_workspace.id, transaction_id=tx.id, category_id=cats["Transport"].id,
        final_category_id=None, status="corrected", decided_at=datetime.now(timezone.utc),
    ))
    await session.commit()
    batch = [fallback._Row(uuid.uuid4(), "SHELL OIL 2", None, "debit", Decimal("-5"), "USD", date(2026, 12, 1))]
    assert await fallback.past_decisions(session, test_workspace.id, batch) == []


async def test_a_row_filed_while_the_model_answers_keeps_the_persons_record(
    session, test_user, test_workspace, test_account, test_agent
):
    cats = await _categories(session, test_workspace, test_user)
    filed = await _tx(session, test_account, "WHOLE FOODS 1")
    other = await _tx(session, test_account, "UBER TRIP")
    await _settings(session, test_workspace, test_agent)

    class _PersonFilesDuringTheCall(_ScriptedProvider):
        async def chat_stream(self, messages, **kw):  # type: ignore[override]
            session.add(CategorySuggestion(
                workspace_id=test_workspace.id, transaction_id=filed.id,
                final_category_id=cats["Groceries"].id, status="corrected",
            ))
            await session.commit()
            async for chunk in super().chat_stream(messages, **kw):
                yield chunk

    provider = _PersonFilesDuringTheCall([_answer([
        {"t": 1, "c": 2, "confidence": 90}, {"t": 2, "c": 2, "confidence": 90},
    ])])
    with patch("app.agents.runtime.executor._provider_for", return_value=provider):
        result = await fallback.run(session, test_workspace.id, backfill=True)

    assert result.status == "done" and result.suggested == 1
    rows = {s.transaction_id: s for s in (await session.execute(select(CategorySuggestion))).scalars()}
    assert rows[filed.id].status == "corrected" and rows[filed.id].final_category_id == cats["Groceries"].id
    assert rows[other.id].status == "pending" and rows[other.id].category_id == cats["Transport"].id


@pytest.mark.parametrize("name", ["Пятёрочка", "セブンイレブン"])
async def test_similar_finds_the_others_in_another_alphabet(session, test_workspace, test_account, name):
    first = await _tx(session, test_account, f"{name} 1")
    others = {(await _tx(session, test_account, f"{name} {i}")).id for i in range(2, 5)}
    await _tx(session, test_account, "UBER TRIP 1")
    listed, total = await fallback.similar(session, test_workspace.id, first.id)
    assert total == 3 and {t.transaction_id for t in listed} == others


async def _accept_three(client, session, auth_headers, test_user, test_workspace, test_account, name):
    cats = await _categories(session, test_workspace, test_user)
    txs = [await _tx(session, test_account, f"{name} {i}") for i in range(1, 4)]
    r = await client.post(
        "/api/category-fallback/suggestions/decide",
        json={"decisions": [{"transaction_id": str(t.id), "category_id": str(cats["Groceries"].id)} for t in txs]},
        headers=auth_headers,
    )
    assert r.json()["changed"] == 3
    return r.json()["rule_hints"]


@pytest.mark.parametrize("name", ["Сільпо", "ファミリーマート"])
async def test_a_rule_is_offered_for_descriptions_in_another_alphabet(
    client, session, auth_headers, test_user, test_workspace, test_account, name
):
    hints = await _accept_three(client, session, auth_headers, test_user, test_workspace, test_account, name)
    assert len(hints) == 1 and hints[0]["field"] == "description" and hints[0]["count"] == 3
    assert hints[0]["value"] == name.upper()


@pytest.mark.parametrize(("name", "other"), [("ブック", "フック 9"), ("Пятёрочка", "ПЯТЕРОЧКА 9")])
async def test_no_rule_is_offered_when_the_rule_would_drop_a_mark_that_tells_them_apart(
    client, session, auth_headers, test_user, test_workspace, test_account, name, other
):
    # Rules read without any combining mark, so a rule on "ブック" would also
    # file "フック 9", which the grouping keeps apart.
    assert _normalize(name.upper()) in _normalize(other)
    assert fallback.similarity_key(f"{name} 1") != fallback.similarity_key(other)
    hints = await _accept_three(client, session, auth_headers, test_user, test_workspace, test_account, name)
    assert hints == []


async def test_the_offered_rule_matches_its_own_descriptions_with_greek_marks(
    client, session, auth_headers, test_user, test_workspace, test_account
):
    # The rule engine uppercases before it drops accents, and "ᾀ" uppercases
    # to "ἈΙ": the offer has to read it the same way to match its rows.
    hints = await _accept_three(client, session, auth_headers, test_user, test_workspace, test_account, "ᾀBC")
    assert len(hints) == 1 and hints[0]["value"] == "ΑΙBC"
    assert all(hints[0]["value"] in _normalize(f"ᾀBC {i}") for i in range(1, 4))


async def test_no_rule_is_offered_for_descriptions_that_share_no_start(
    client, session, auth_headers, test_user, test_workspace, test_account
):
    cats = await _categories(session, test_workspace, test_user)
    txs = [await _tx(session, test_account, f"{n} PADARIA 0{i}") for i, n in enumerate(("123", "456", "789"))]
    r = await client.post(
        "/api/category-fallback/suggestions/decide",
        json={"decisions": [{"transaction_id": str(t.id), "category_id": str(cats["Groceries"].id)} for t in txs]},
        headers=auth_headers,
    )
    assert r.json()["changed"] == 3 and r.json()["rule_hints"] == []


async def test_deciding_keeps_the_filing_when_the_model_answers_at_the_same_moment(
    session, test_user, test_workspace, test_account
):
    cats = await _categories(session, test_workspace, test_user)
    tx = await _tx(session, test_account, "UBER TRIP")
    # The model's answer, recorded after `decide` read none for this row.
    session.add(CategorySuggestion(
        workspace_id=test_workspace.id, transaction_id=tx.id, category_id=cats["Transport"].id, status="pending",
    ))
    await session.commit()
    real = fallback._suggestions_for
    reads = []

    async def stale_first(*args, **kwargs):
        reads.append(1)
        return {} if len(reads) == 1 else await real(*args, **kwargs)

    with patch.object(fallback, "_suggestions_for", side_effect=stale_first):
        changed, _ = await fallback.decide(session, test_workspace.id, [(tx.id, cats["Groceries"].id)])
    assert len(reads) == 2
    assert changed == 1
    await session.refresh(tx)
    assert tx.category_id == cats["Groceries"].id
    row = (await session.execute(
        select(CategorySuggestion).where(CategorySuggestion.transaction_id == tx.id)
    )).scalar_one()
    await session.refresh(row)
    assert row.status == "corrected" and row.category_id == cats["Transport"].id
    assert row.final_category_id == cats["Groceries"].id


async def test_no_description_rule_is_offered_past_a_pix_lead(
    client, session, auth_headers, test_user, test_workspace, test_account
):
    """A rule on the name alone would also file Pix received from that person."""
    hints = await _accept_three(
        client, session, auth_headers, test_user, test_workspace, test_account,
        "PIX ENVIADO - Cp :12345678-Ana Ribeiro Alves",
    )
    assert hints == []


async def test_a_debit_purchase_rule_is_offered_on_the_shop_past_the_lead(
    client, session, auth_headers, test_user, test_workspace, test_account
):
    hints = await _accept_three(
        client, session, auth_headers, test_user, test_workspace, test_account,
        "COMPRA CARTAO - No estabelecimento PADARIA EXEMPLO",
    )
    assert [(h["field"], h["value"]) for h in hints] == [("description", "PADARIA EXEMPLO")]


async def test_a_row_whose_date_moves_back_between_pages_is_read_once(
    session, test_user, test_workspace, test_account, test_agent, monkeypatch
):
    """A row read on one page and moved to an earlier date before the next comes
    again after the cursor: the run sends it once, and suggest mode records it."""
    from sqlalchemy import event

    from app.models.transaction import USER_EDITED_CATEGORY_KEY, USER_EDITED_KEY

    await _categories(session, test_workspace, test_user)
    moved = await _tx(session, test_account, "MOVED BACK", date=date(2026, 12, 5))
    await _tx(
        session, test_account, "CLEARED", date=date(2026, 12, 4), source="sync",
        raw_data={USER_EDITED_KEY: True, USER_EDITED_CATEGORY_KEY: True},
    )
    await _settings(session, test_workspace, test_agent)
    monkeypatch.setattr(fallback, "RUN_LIMIT", 2)
    moved_id = moved.id
    pages = 0

    def move_before_second_page(conn, _cursor, statement, *_):
        nonlocal pages
        if "LIMIT" in statement and "FROM transactions" in statement and "ORDER BY" in statement:
            pages += 1
            if pages == 2:
                conn.execute(update(Transaction).where(Transaction.id == moved_id).values(date=date(2026, 11, 1)))

    sync_engine = session.get_bind()
    event.listen(sync_engine, "before_cursor_execute", move_before_second_page)
    try:
        provider = _ScriptedProvider([_answer([{"t": 1, "c": 1}])])
        with patch("app.agents.runtime.executor._provider_for", return_value=provider):
            result = await fallback.run(session, test_workspace.id, backfill=True)
    finally:
        event.remove(sync_engine, "before_cursor_execute", move_before_second_page)

    assert pages >= 2
    assert result.status == "done" and result.read == 1 and result.suggested == 1
    assert provider.requests[0][1].content.count("MOVED BACK") == 1


async def test_a_row_cleared_while_the_model_answers_gets_no_suggestion(
    session, test_user, test_workspace, test_account, test_agent
):
    from app.models.transaction import SYNC_CATEGORY_KEY, USER_EDITED_CATEGORY_KEY, USER_EDITED_KEY

    await _categories(session, test_workspace, test_user)
    row = await _tx(session, test_account, "CLEARED MEANWHILE", source="sync", raw_data={SYNC_CATEGORY_KEY: ""})
    await _settings(session, test_workspace, test_agent)
    row_id = row.id

    class ClearsIt(_ScriptedProvider):
        async def chat(self, messages, **kwargs):
            await session.execute(
                update(Transaction).where(Transaction.id == row_id).values(
                    raw_data={SYNC_CATEGORY_KEY: "", USER_EDITED_KEY: True, USER_EDITED_CATEGORY_KEY: True}
                )
            )
            await session.commit()
            return await super().chat(messages, **kwargs)

    with patch("app.agents.runtime.executor._provider_for", return_value=ClearsIt([_answer([{"t": 1, "c": 1}])])):
        result = await fallback.run(session, test_workspace.id, backfill=True)

    assert result.suggested == 0
    assert (await session.execute(select(CategorySuggestion))).first() is None
