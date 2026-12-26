"""The first-run conversation: the tree, its answers and the first finding."""

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.category import Category
from app.models.transaction import Transaction
from app.models.workspace import Workspace, WorkspaceMember
from app.services import onboarding_discovery_service, onboarding_service

URL = "/api/onboarding"


@pytest.mark.asyncio
async def test_reads_the_tree_and_no_answers_yet(client, auth_headers):
    r = await client.get(URL, headers=auth_headers)

    assert r.status_code == 200
    body = r.json()
    assert body["answers"] is None
    assert body["can_open_business"] is True
    # Agents are on, but this workspace has none to read a sentence.
    assert body["assistant"] is False
    assert body["catalog"]["intents"]["couple"][-1] == "household"
    assert body["catalog"]["branches"]["dream"] == {
        "what": ["trip", "home", "car", "other"],
        "when": ["6m", "1y", "2y"],
    }


@pytest.mark.asyncio
async def test_offers_the_assistant_only_when_the_workspace_has_one(
    client, session, test_user, test_workspace, auth_headers
):
    from app.agents.models import Agent

    assert (await client.get(URL, headers=auth_headers)).json()["assistant"] is False

    session.add(Agent(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="A",
                      provider="openai", model="gpt-4o-mini", is_default=True))
    await session.commit()
    assert (await client.get(URL, headers=auth_headers)).json()["assistant"] is True


@pytest.mark.asyncio
async def test_an_archived_agent_is_no_assistant(client, session, test_user, test_workspace, auth_headers):
    from app.agents.models import Agent

    session.add(Agent(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="A",
                      provider="openai", model="gpt-4o-mini", is_archived=True))
    await session.commit()

    assert (await client.get(URL, headers=auth_headers)).json()["assistant"] is False


@pytest.mark.asyncio
async def test_a_managed_instance_always_has_its_assistant(client, auth_headers):
    with patch("app.agents.services.managed_assistant.managed_assistant_enabled", return_value=True):
        r = await client.get(URL, headers=auth_headers)

    assert r.json()["assistant"] is True


@pytest.mark.asyncio
async def test_no_assistant_without_agents(client, auth_headers, monkeypatch):
    monkeypatch.setenv("AGENTS_ENABLED", "false")

    assert (await client.get(URL, headers=auth_headers)).json()["assistant"] is False


@pytest.mark.asyncio
async def test_keeps_the_answers_on_the_workspace(client, session, test_workspace, auth_headers):
    r = await client.post(
        URL,
        headers=auth_headers,
        json={"audience": "personal", "intents": ["reserve", "dream"], "branch": {"months": "6"}},
    )

    assert r.status_code == 200, r.text
    assert r.json() == {"workspace_id": str(test_workspace.id), "switched": False}
    await session.refresh(test_workspace)
    record = test_workspace.onboarding
    assert record["audience"] == "personal"
    assert record["intents"] == ["reserve", "dream"]
    assert record["branch"] == {"months": "6"}
    assert record["source"] == "chips"
    assert record["skipped"] is False
    assert "numbers" not in record


@pytest.mark.asyncio
async def test_keeps_where_the_numbers_come_from(client, session, test_workspace, auth_headers):
    r = await client.post(
        URL, headers=auth_headers, json={"audience": "personal", "intents": [], "numbers": "accounts"}
    )

    assert r.status_code == 200, r.text
    await session.refresh(test_workspace)
    assert test_workspace.onboarding["numbers"] == "accounts"


@pytest.mark.parametrize(
    "body, code",
    [
        ({"audience": "pets", "intents": []}, "unknown_audience"),
        ({"audience": "personal", "intents": ["get_paid"]}, "unknown_intent"),
        ({"audience": "personal", "intents": ["reserve"], "branch": {"months": "48"}}, "unknown_answer"),
        # The follow-up belongs to the first intent only.
        ({"audience": "personal", "intents": ["reserve", "dream"], "branch": {"what": "trip"}}, "unknown_answer"),
        ({"audience": "personal", "intents": [], "numbers": "spreadsheet"}, "unknown_answer"),
    ],
)
@pytest.mark.asyncio
async def test_refuses_what_the_tree_does_not_offer(client, auth_headers, body, code):
    r = await client.post(URL, headers=auth_headers, json=body)

    assert r.status_code == 422
    assert r.json()["detail"]["code"] == code


@pytest.mark.asyncio
async def test_refuses_more_than_two_intents(client, auth_headers):
    r = await client.post(
        URL, headers=auth_headers, json={"audience": "personal", "intents": ["debt", "reserve", "dream"]}
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_skipping_marks_it_answered(client, session, test_workspace, auth_headers):
    r = await client.post(f"{URL}/skip", headers=auth_headers)

    assert r.status_code == 204
    await session.refresh(test_workspace)
    assert test_workspace.onboarding["skipped"] is True
    assert onboarding_service.describe_for_assistant(test_workspace) is None


@pytest.mark.asyncio
async def test_a_viewer_cannot_answer(client, viewer_auth_headers):
    r = await client.post(URL, headers=viewer_auth_headers, json={"audience": "personal", "intents": []})
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_business_from_a_personal_workspace_opens_one(client, session, test_user, test_workspace, auth_headers):
    r = await client.post(
        URL,
        headers=auth_headers,
        json={
            "audience": "business",
            "intents": ["cash_flow"],
            "branch": {"receive": "invoice"},
            "business_name": "Atelier Lima",
        },
    )

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["switched"] is True
    new = await session.get(Workspace, uuid.UUID(body["workspace_id"]))
    assert new.kind == "business"
    assert new.name == "Atelier Lima"
    assert new.default_currency == test_workspace.default_currency
    assert new.onboarding["intents"] == ["cash_flow"]
    member = await session.scalar(
        select(WorkspaceMember).where(WorkspaceMember.workspace_id == new.id, WorkspaceMember.user_id == test_user.id)
    )
    assert member is not None and member.role == "owner"
    # The personal one does not ask again, and points at where the answers went.
    await session.refresh(test_workspace)
    assert test_workspace.onboarding["moved_to"] == str(new.id)


@pytest.mark.asyncio
async def test_business_is_not_offered_past_the_accounts_limit(client, auth_headers):
    refuse = HTTPException(status_code=403, detail={"code": "quota_exceeded"})
    with patch("app.services.quota_service.check_new_workspace", side_effect=refuse):
        state = await client.get(URL, headers=auth_headers)
        r = await client.post(URL, headers=auth_headers, json={"audience": "business", "intents": []})

    assert state.json()["can_open_business"] is False
    assert r.status_code == 403


def test_the_assistant_reads_what_was_said():
    workspace = Workspace(
        name="Home",
        kind="personal",
        onboarding={"audience": "couple", "intents": ["household", "reserve"], "branch": {"split": "income"}},
    )
    line = onboarding_service.describe_for_assistant(workspace)
    assert line is not None
    assert "couple" in line and "household, reserve" in line and "split=income" in line
    assert onboarding_service.describe_for_assistant(Workspace(name="x", kind="personal")) is None


# --- The first finding ------------------------------------------------------------


async def _spend(session, user, workspace, account, category, amount, on):
    session.add(
        Transaction(
            id=uuid.uuid4(),
            user_id=user.id,
            workspace_id=workspace.id,
            account_id=account.id,
            category_id=category.id,
            description=category.name,
            amount=Decimal(amount),
            date=on,
            type="debit",
            source="manual",
            currency="BRL",
            created_at=datetime.now(timezone.utc),
        )
    )


@pytest.mark.asyncio
async def test_no_finding_without_transactions(client, session, test_workspace, auth_headers):
    test_workspace.onboarding = {"audience": "personal", "intents": ["spending"], "branch": {}}
    await session.commit()

    r = await client.get(f"{URL}/discovery", headers=auth_headers)

    assert r.status_code == 200
    assert r.json() == {"intent": "spending", "state": "no_data", "finding": None}


@pytest.mark.asyncio
async def test_where_the_money_goes_names_the_top_category(session, test_user, test_workspace):
    account = Account(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Conta",
                      type="checking", balance=Decimal("0"), currency="BRL")
    delivery = Category(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Delivery",
                        icon="pizza", color="#F00")
    market = Category(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Mercado",
                      icon="cart", color="#0F0")
    session.add_all([account, delivery, market])
    await session.flush()
    today = app_today()
    await _spend(session, test_user, test_workspace, account, delivery, "420.00", today.replace(day=1))
    await _spend(session, test_user, test_workspace, account, market, "200.00", today.replace(day=1))
    test_workspace.onboarding = {"audience": "personal", "intents": ["spending"], "branch": {}}
    await session.commit()

    result = await onboarding_discovery_service.discover(session, test_workspace, test_user.id)

    assert result["state"] == "with_data"
    finding = result["finding"]
    assert finding["kind"] == "top_category"
    assert finding["category"] == "Delivery"
    assert finding["amount"] == 420.0
    assert finding["next_category"] == "Mercado"
    assert finding["ratio"] == 2.1

    proposals = onboarding_discovery_service.proposals(result, "pt-BR")
    assert len(proposals) == 1
    budget = proposals[0]
    assert budget["kind"] == "create_budget"
    assert budget["proposed"]["category_id"] == str(delivery.id)
    assert budget["proposed"]["amount"] == 378.0
    assert budget["proposed"]["is_recurring"] is True


def test_a_reserve_finding_proposes_the_goal():
    discovery = {
        "intent": "reserve",
        "state": "with_data",
        "finding": {"kind": "reserve", "average_expenses": 3000.0, "months": 6, "target": 18000.0,
                    "covered": 25, "currency": "BRL"},
    }
    [goal] = onboarding_discovery_service.proposals(discovery, "pt-BR")
    assert goal["kind"] == "create_goal"
    assert goal["proposed"]["name"] == "Reserva de emergência"
    assert goal["proposed"]["target_amount"] == 18000.0
    assert goal["proposed"]["currency"] == "BRL"
    assert onboarding_discovery_service.proposals(discovery, "de")[0]["proposed"]["name"] == "Emergency fund"
    assert onboarding_discovery_service.proposals({"finding": None}, "en") == []


@pytest.mark.asyncio
async def test_a_reserve_reads_the_full_months(session, test_user, test_workspace):
    account = Account(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Conta",
                      type="checking", balance=Decimal("1500"), currency="BRL")
    rent = Category(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Aluguel",
                    icon="home", color="#00F")
    session.add_all([account, rent])
    await session.flush()
    first = app_today().replace(day=1)
    for back in (1, 2, 3):
        month = date(first.year, first.month, 1)
        for _ in range(back):
            month = (month.replace(day=1) - __import__("datetime").timedelta(days=1)).replace(day=1)
        await _spend(session, test_user, test_workspace, account, rent, "1000.00", month.replace(day=5))
    test_workspace.onboarding = {"audience": "personal", "intents": ["reserve"], "branch": {"months": "3"}}
    await session.commit()

    result = await onboarding_discovery_service.discover(session, test_workspace, test_user.id)

    finding = result["finding"]
    assert finding["kind"] == "reserve"
    assert finding["average_expenses"] == 1000.0
    assert finding["target"] == 3000.0
    assert finding["months"] == 3


@pytest.mark.asyncio
async def test_business_answers_go_to_the_business_workspace_already_owned(
    client, session, test_user, test_workspace, auth_headers
):
    # An account the operator opened with a business workspace next to the personal one.
    studio = Workspace(id=uuid.uuid4(), name="Studio", kind="business", created_by_user_id=test_user.id,
                       default_currency="EUR")
    session.add(studio)
    await session.flush()
    session.add(WorkspaceMember(workspace_id=studio.id, user_id=test_user.id, role="owner"))
    await session.commit()

    refuse = HTTPException(status_code=403, detail={"code": "quota_exceeded"})
    with patch("app.services.quota_service.check_new_workspace", side_effect=refuse):
        # Offered even at the limit: nothing new would open.
        assert (await client.get(URL, headers=auth_headers)).json()["can_open_business"] is True
        r = await client.post(
            URL, headers=auth_headers, json={"audience": "business", "intents": ["get_paid"], "business_name": "X"}
        )

    assert r.status_code == 200, r.text
    assert r.json() == {"workspace_id": str(studio.id), "switched": True}
    await session.refresh(studio)
    assert studio.name == "Studio"
    assert studio.onboarding is not None
    assert studio.onboarding["intents"] == ["get_paid"]


@pytest.mark.asyncio
async def test_a_suspended_business_workspace_never_takes_the_answers(
    client, session, test_user, test_workspace, auth_headers
):
    held = Workspace(id=uuid.uuid4(), name="Held", kind="business", created_by_user_id=test_user.id,
                     default_currency="EUR", status="suspended")
    session.add(held)
    await session.flush()
    session.add(WorkspaceMember(workspace_id=held.id, user_id=test_user.id, role="owner"))
    await session.commit()

    r = await client.post(URL, headers=auth_headers, json={"audience": "business", "intents": []})

    assert r.status_code == 200, r.text
    assert r.json()["workspace_id"] != str(held.id)
    await session.refresh(held)
    assert held.onboarding is None


@pytest.mark.asyncio
async def test_a_full_month_with_nothing_spent_still_counts_in_the_average(session, test_user, test_workspace):
    from datetime import timedelta

    account = Account(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Conta",
                      type="checking", balance=Decimal("0"), currency="BRL")
    rent = Category(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Aluguel",
                    icon="home", color="#00F")
    session.add_all([account, rent])
    await session.flush()
    months = []
    m = app_today().replace(day=1)
    for _ in range(3):
        m = (m - timedelta(days=1)).replace(day=1)
        months.append(m)
    # Oldest and newest full months spend 100; the one between only earns.
    await _spend(session, test_user, test_workspace, account, rent, "100.00", months[2].replace(day=5))
    await _spend(session, test_user, test_workspace, account, rent, "100.00", months[0].replace(day=5))
    session.add(Transaction(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
                            account_id=account.id, description="Salário", amount=Decimal("500.00"),
                            date=months[1].replace(day=5), type="credit", source="manual", currency="BRL",
                            created_at=datetime.now(timezone.utc)))
    test_workspace.onboarding = {"audience": "personal", "intents": ["reserve"], "branch": {"months": "6"}}
    await session.commit()

    finding = (await onboarding_discovery_service.discover(session, test_workspace, test_user.id))["finding"]

    assert finding["average_expenses"] == pytest.approx(66.67, abs=0.01)
    assert finding["target"] == pytest.approx(400.0, abs=0.05)


@pytest.mark.asyncio
async def test_a_business_workspace_the_account_runs_without_joining_takes_the_answers(
    client, session, test_user, test_workspace, auth_headers
):
    # Created without self membership: the account runs it as its manager.
    managed = Workspace(id=uuid.uuid4(), name="Run", kind="business", created_by_user_id=test_user.id,
                        managed_by_user_id=test_user.id, default_currency="EUR")
    session.add(managed)
    await session.commit()

    refuse = HTTPException(status_code=403, detail={"code": "quota_exceeded"})
    with patch("app.services.quota_service.check_new_workspace", side_effect=refuse):
        assert (await client.get(URL, headers=auth_headers)).json()["can_open_business"] is True
        r = await client.post(URL, headers=auth_headers, json={"audience": "business", "intents": ["cash_flow"]})

    assert r.status_code == 200, r.text
    assert r.json() == {"workspace_id": str(managed.id), "switched": True}


def test_proposals_round_to_the_cent_half_up():
    from app.services.onboarding_discovery_service import _cents, _money

    # 2.675 as a float is 2.67499999...; read by its printed value it rounds up.
    assert _cents((_money(2.67) + _money(2.68)) / 2) == 2.68


@pytest.mark.asyncio
async def test_a_budget_is_never_proposed_on_rent_and_a_second_dream_still_gets_its_goal(
    session, test_user, test_workspace
):
    account = Account(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Conta",
                      type="checking", balance=Decimal("0"), currency="BRL")
    rent = Category(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Moradia",
                    icon="home", color="#00F")
    food = Category(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Alimentação",
                    icon="pizza", color="#F00")
    session.add_all([account, rent, food])
    await session.flush()
    today = app_today()
    await _spend(session, test_user, test_workspace, account, rent, "2200.00", today.replace(day=1))
    await _spend(session, test_user, test_workspace, account, food, "640.00", today.replace(day=1))
    # Card debt first, a trip second, priced in the follow-up.
    test_workspace.onboarding = {
        "audience": "personal", "intents": ["debt", "dream"], "branch": {"weight": "card"},
        "notes": [{"question": "Quanto custa a viagem?", "answer": "R$ 10 a 25 mil", "value": "17500"}],
    }
    await session.commit()

    discovery = await onboarding_discovery_service.discover(session, test_workspace, test_user.id)
    assert discovery["finding"]["category"] == "Alimentação"
    found = onboarding_discovery_service.proposals(discovery, "pt-BR", test_workspace.onboarding, "BRL")

    assert [p["kind"] for p in found] == ["create_budget", "create_goal"]
    assert found[0]["proposed"]["category_name"] == "Alimentação"
    assert found[0]["proposed"]["amount"] == 576.0
    # The follow-up answered the dream: a goal at that price, with no date it was not given.
    assert found[1]["proposed"]["name"] == "Meu sonho"
    assert found[1]["proposed"]["target_amount"] == 17500.0
    assert found[1]["proposed"]["deadline"] is None


def test_no_dream_goal_without_a_price():
    record = {"intents": ["dream"], "branch": {"what": "trip", "when": "1y"},
              "notes": [{"question": "Quanto custa?", "answer": "não sei"}]}
    assert onboarding_discovery_service.proposals({"finding": None}, "pt-BR", record, "BRL") == []


@pytest.mark.asyncio
async def test_a_picked_amount_is_kept_with_the_answer(client, session, test_workspace, auth_headers):
    r = await client.post(
        URL,
        headers=auth_headers,
        json={"audience": "personal", "intents": ["dream"], "branch": {},
              "notes": [{"question": "Quanto custa?", "answer": "R$ 10 a 25 mil", "value": "17500.00"},
                        {"question": "Outra?", "answer": "algo que escrevi"}]},
    )
    assert r.status_code == 200, r.text
    await session.refresh(test_workspace)
    assert test_workspace.onboarding is not None
    assert test_workspace.onboarding["notes"] == [
        {"question": "Quanto custa?", "answer": "R$ 10 a 25 mil", "value": "17500.00"},
        {"question": "Outra?", "answer": "algo que escrevi"},
    ]


@pytest.mark.asyncio
async def test_every_intent_gets_its_own_proposal(session, test_user, test_workspace):
    from datetime import timedelta

    account = Account(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Conta",
                      type="checking", balance=Decimal("0"), currency="BRL")
    food = Category(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Alimentação",
                    icon="pizza", color="#F00")
    session.add_all([account, food])
    await session.flush()
    m = app_today().replace(day=1)
    for _ in range(3):
        m = (m - timedelta(days=1)).replace(day=1)
        await _spend(session, test_user, test_workspace, account, food, "1000.00", m.replace(day=5))
    await _spend(session, test_user, test_workspace, account, food, "500.00", app_today().replace(day=1))
    # Debt first, a reserve second, a priced dream is not among them.
    test_workspace.onboarding = {"audience": "personal", "intents": ["debt", "reserve"], "branch": {"weight": "card"}}
    await session.commit()

    discovery = await onboarding_discovery_service.discover(session, test_workspace, test_user.id)
    found = onboarding_discovery_service.proposals(discovery, "pt-BR", test_workspace.onboarding, "BRL")

    assert [(p["kind"], p["proposed"].get("name") or p["proposed"].get("category_name")) for p in found] == [
        ("create_budget", "Alimentação"),
        # The second intent, at the default six months of the average.
        ("create_goal", "Reserva de emergência"),
    ]
    assert found[1]["proposed"]["target_amount"] == 6000.0


def test_a_priced_dream_is_proposed_even_with_no_transactions():
    record = {"audience": "couple", "intents": ["household", "dream"], "branch": {"split": "half"},
              "notes": [{"question": "Quanto?", "answer": "R$ 30 mil", "value": "30000"}]}
    found = onboarding_discovery_service.proposals(
        {"intent": "household", "state": "no_data", "finding": None}, "pt-BR", record, "BRL"
    )
    assert [p["proposed"]["name"] for p in found] == ["Meu sonho"]


@pytest.mark.asyncio
async def test_a_repeated_business_save_lands_on_the_same_workspace(client, session, test_workspace, auth_headers):
    body = {"audience": "business", "intents": ["cash_flow"], "business_name": "Atelier Lima"}
    first = await client.post(URL, headers=auth_headers, json=body)
    again = await client.post(URL, headers=auth_headers, json={**body, "intents": ["get_paid"]})

    assert first.status_code == again.status_code == 200, again.text
    assert again.json()["workspace_id"] == first.json()["workspace_id"]
    businesses = (await session.execute(select(Workspace).where(Workspace.kind == "business"))).scalars().all()
    assert len(businesses) == 1
    await session.refresh(businesses[0])
    assert businesses[0].onboarding["intents"] == ["get_paid"]


@pytest.mark.asyncio
async def test_a_repeated_save_is_refused_when_its_business_is_gone(client, session, test_workspace, auth_headers):
    first = await client.post(URL, headers=auth_headers, json={"audience": "business", "intents": []})
    gone = await session.get(Workspace, uuid.UUID(first.json()["workspace_id"]))
    gone.is_archived = True
    await session.commit()

    again = await client.post(URL, headers=auth_headers, json={"audience": "business", "intents": []})

    assert again.status_code == 409
    assert again.json()["detail"]["code"] == "business_unavailable"


def test_a_dream_is_priced_in_the_workspace_currency_whatever_the_finding_says():
    record = {"intents": ["dream"], "branch": {"what": "trip"},
              "notes": [{"question": "Quanto?", "answer": "R$ 10 a 25 mil", "value": "17500"}]}
    discovery = {"intent": "dream", "state": "with_data",
                 "finding": {"kind": "subscriptions", "count": 2, "monthly": 50.0, "currency": "USD"}}
    [goal] = onboarding_discovery_service.proposals(discovery, "pt-BR", record, "BRL")
    assert goal["proposed"]["currency"] == "BRL"


@pytest.mark.asyncio
async def test_no_reserve_is_called_for_when_more_came_back_than_was_spent(
    session, test_user, test_workspace
):
    """A refund above the month's spending leaves it negative (#1177)."""
    account = Account(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Conta",
                      type="checking", balance=Decimal("500"), currency="BRL")
    shop = Category(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Compras",
                    icon="home", color="#00F")
    session.add_all([account, shop])
    await session.flush()
    last_month = (app_today().replace(day=1) - timedelta(days=1)).replace(day=5)
    await _spend(session, test_user, test_workspace, account, shop, "10.00", last_month)
    for amount, category_id in (("40.00", shop.id), ("1000.00", None)):
        session.add(Transaction(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
                                account_id=account.id, description="Crédito", amount=Decimal(amount),
                                date=last_month, type="credit", source="manual", currency="BRL",
                                category_id=category_id, created_at=datetime.now(timezone.utc)))
    test_workspace.onboarding = {"audience": "personal", "intents": ["reserve"], "branch": {"months": "6"}}
    await session.commit()

    result = await onboarding_discovery_service.discover(session, test_workspace, test_user.id)

    assert (result["finding"] or {}).get("kind") != "reserve"
    assert "reserve" not in result["extra"]
    proposed = onboarding_discovery_service.proposals(result, "pt-BR", test_workspace.onboarding, "BRL")
    assert [p for p in proposed if p["intent"] == "reserve"] == []
