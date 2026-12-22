"""The agent opens Securo's pages for the person (ADR 0073)."""
from __future__ import annotations

import re
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest

from app.agents.runtime import app_map
from app.agents.providers.base import ChatChunk
from app.agents.runtime.executor import AgentExecutor
from tests.test_agents_executor import _FakeMCP, _ScriptedProvider

FRONTEND = Path(__file__).resolve().parents[2] / "frontend" / "src"
# Which file renders each page of the map.
PAGE_FILES = {
    "dashboard": "pages/dashboard.tsx", "transactions": "pages/transactions.tsx", "accounts": "pages/accounts.tsx",
    "account": "pages/account-detail.tsx", "budgets": "pages/budgets.tsx", "goals": "pages/goals.tsx",
    "recurring": "pages/recurring.tsx", "categories": "pages/categories.tsx", "payees": "pages/payees.tsx",
    "rules": "pages/rules.tsx", "assets": "pages/assets.tsx", "reports": "pages/reports.tsx",
    "groups": "pages/groups.tsx", "import": "pages/import.tsx", "notifications": "pages/notifications.tsx",
    "settings": "pages/workspace-settings.tsx",
}


@pytest.mark.skipif(not FRONTEND.exists(), reason="needs the frontend sources")
def test_the_map_matches_the_app():
    """Every page is a route, and every filter is one its page reads."""
    routes = set(re.findall(r'<Route path="([^"]+)"', (FRONTEND / "App.tsx").read_text()))
    assert set(PAGE_FILES) == {p.key for p in app_map.PAGES}
    for page in app_map.PAGES:
        assert page.path in routes, page.path
        source = (FRONTEND / PAGE_FILES[page.key]).read_text()
        for param in page.params:
            assert f"'{param.name}'" in source or f'"{param.name}"' in source, (page.key, param.name)


def test_a_link_carries_exactly_the_filters_asked():
    food = str(uuid.uuid4())
    page, url, query = app_map.build("transactions", {
        "category_id": [food], "from": "2026-11-01", "to": "2026-11-30", "type": "debit", "uncategorized": False,
    })
    assert page.title == "Transactions"
    assert url == f"/transactions?category_id={food}&from=2026-11-01&to=2026-11-30&type=debit"
    assert "uncategorized" not in query


def test_a_page_of_one_thing_takes_its_id():
    account = str(uuid.uuid4())
    _, url, _ = app_map.build("account", {"account_id": account})
    assert url == f"/accounts/{account}"


@pytest.mark.parametrize("page, filters, says", [
    ("nowhere", {}, "No page"),
    ("transactions", {"from": "Nov 1"}, "YYYY-MM-DD"),
    ("transactions", {"category_id": "food"}, "id"),
    ("budgets", {"category_id": str(uuid.uuid4())}, "takes: month"),
    ("reports", {"tab": "taxes"}, "one of"),
    ("account", {}, "account_id"),
    ("transactions", {"from": "2026-02-31"}, "not a day"),
    ("transactions", {"max_amount": "1E+1000000"}, "an amount"),
    ("account", {"account_id": [str(uuid.uuid4()), str(uuid.uuid4())]}, "single"),
    ("reports", {"tab": "income_expenses", "range": "3m"}, "shows: this_month"),
    ("reports", {"range": "6m"}, "needs tab"),
])
def test_a_wrong_page_or_filter_is_said_so_the_model_can_fix_it(page, filters, says):
    result = app_map.call({"page": page, "filters": filters, "open": True})
    assert not result["ok"] and says in result["data"]["error"]


def test_the_result_says_whether_to_open_it_now():
    asked = app_map.call({"page": "assets", "filters": {"tab": "performance"}, "open": True, "label": "Performance vs CDI"})
    assert asked["data"] == {
        "kind": "navigate", "page": "assets", "title": "Assets", "url": "/assets?tab=performance",
        "filters": {"tab": "performance"}, "label": "Performance vs CDI", "open": True,
    }
    offered = app_map.call({"page": "budgets", "open": False})
    assert offered["data"]["open"] is False and offered["data"]["label"] == "Budgets"




@pytest.mark.asyncio
@pytest.mark.parametrize("channel, offered", [("web", True), ("routine", False)])
async def test_the_agent_can_open_pages_only_where_someone_looks(
    session, test_user, test_workspace, test_agent, test_conversation, monkeypatch, channel, offered,
):
    async def nothing(*a, **k):
        return [], 0, 0

    monkeypatch.setattr("app.agents.runtime.memory_tool.learn", nothing)
    open_page = [
        ChatChunk(type="tool_call_start", tool_call_id="p1", tool_name="show_page"),
        ChatChunk(type="tool_call_args_delta", tool_call_id="p1",
                  args_delta='{"page": "transactions", "filters": {"uncategorized": true}, "open": true}'),
        ChatChunk(type="tool_call_end", tool_call_id="p1"),
        ChatChunk(type="finish", finish_reason="tool_calls"),
    ]
    provider = _ScriptedProvider([open_page, [ChatChunk(type="text_delta", text="Here."), ChatChunk(type="finish", finish_reason="stop")]])
    tools_seen: list = []
    original = provider.chat_stream

    async def spy(messages, *, model, tools=None, **kw):
        tools_seen.append([t.name for t in tools or []])
        async for c in original(messages, model=model, tools=tools, **kw):
            yield c

    provider.chat_stream = spy  # type: ignore[method-assign]
    mcp = _FakeMCP(tools=[])
    with patch("app.agents.runtime.executor._provider_for", return_value=provider):
        events = [ev async for ev in AgentExecutor(mcp=mcp).run(
            session=session, agent=test_agent, user_id=test_user.id, workspace_id=test_workspace.id,
            conversation_id=test_conversation.id, user_message="show me what's uncategorized", channel=channel,
        )]
    assert ("show_page" in tools_seen[0]) is offered
    system = "\n".join(m.content or "" for m in provider.requests[0] if m.role == "system")
    assert ("- transactions:" in system) is offered
    result = next(e for e in events if e.type == "tool_result" and e.tool_name == "show_page")
    assert result.tool_result is not None
    if offered:
        assert result.tool_result["data"]["url"] == "/transactions?uncategorized=1"
    else:
        # Not offered here: the call is answered as unavailable, not run.
        assert result.tool_result["ok"] is False
    assert mcp.calls == []  # built here, or refused here: never a server



@pytest.mark.skipif(not FRONTEND.exists(), reason="needs the frontend sources")
def test_report_periods_match_the_page():
    source = (FRONTEND / "pages/reports.tsx").read_text()

    def keys(const: str) -> tuple[str, ...]:
        block = source.split(f"const {const}")[1].split("= [", 1)[1].split("\n]", 1)[0]
        return tuple(re.findall(r"key: '([a-z0-9_]+)'", block))

    assert app_map.REPORT_RANGES["net_worth"] == keys("HISTORICAL_RANGE_OPTIONS")
    assert app_map.REPORT_RANGES["cash_flow"] == keys("FORWARD_RANGE_OPTIONS")
    assert app_map.REPORT_RANGES["money_map"] == keys("MONEY_MAP_RANGE_OPTIONS")



@pytest.mark.skipif(not FRONTEND.exists(), reason="needs the frontend sources")
def test_assets_tabs_match_the_page():
    source = (FRONTEND / "pages/assets.tsx").read_text()
    tabs = re.findall(r"'(\w+)'", source.split("const ASSETS_TABS")[1].split("= [", 1)[1].split("]", 1)[0])
    [param] = next(page for page in app_map.PAGES if page.key == "assets").params
    assert set(param.choices) == set(tabs)


def test_names_from_the_data_tools_are_read_as_the_pages_own():
    _, url, _ = app_map.build("transactions", {"from_date": "2026-11-01", "to_date": "2026-11-30", "uncategorized": True})
    assert url == "/transactions?from=2026-11-01&to=2026-11-30&uncategorized=1"


def test_the_tool_schema_names_every_filter():
    props = app_map.definition().parameters["properties"]["filters"]["properties"]
    assert {"from", "to", "category_id", "uncategorized", "tab", "range", "month", "account_id"} <= set(props)
    assert props["from"]["description"] == "first day shown (YYYY-MM-DD)"



def test_a_leap_day_and_exact_amounts_go_through():
    _, url, _ = app_map.build("transactions", {"from": "2028-02-29", "min_amount": 123456.78, "max_amount": "1E+3"})
    assert url == "/transactions?from=2028-02-29&min_amount=123456.78&max_amount=1000"


def test_an_account_given_as_a_list_of_one_opens():
    account = str(uuid.uuid4())
    _, url, _ = app_map.build("account", {"account_id": [account]})
    assert url == f"/accounts/{account}"



@pytest.mark.parametrize("amount, shown", [
    ("1000000000000", "1000000000000"), ("0.0001", "0.0001"), ("0.0000000", "0"), (0, "0"),
    ("1000000000001", "error"), ("0.00001", "error"),
])
def test_amounts_stay_within_what_anyone_filters_by(amount, shown):
    result = app_map.call({"page": "transactions", "filters": {"min_amount": amount}, "open": False})
    if shown == "error":
        assert not result["ok"] and "between" in result["data"]["error"]
    else:
        assert result["ok"] and result["data"]["filters"].get("min_amount") == shown
