"""Securo's pages, as the agent knows them, and the ``show_page`` tool that
opens one for the person (ADR 0073).

The agent never writes a URL. It names a page from ``PAGES`` and the filters
that page reads from its address; this module checks both and builds the
link, so a link from the agent is one the page understands. A test holds
the map to the frontend: every path is a route of ``App.tsx`` and every
filter is one the page reads.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Optional
from urllib.parse import urlencode

from app.agents.providers.base import ToolDefinition

TOOL_NAME = "show_page"


@dataclass(frozen=True)
class Param:
    name: str
    kind: str  # date | month | id | ids | text | number | flag | choice
    about: str
    choices: tuple[str, ...] = ()


@dataclass(frozen=True)
class Page:
    key: str
    path: str  # ":id" is filled from ``id_param``
    title: str
    shows: str
    params: tuple[Param, ...] = field(default=())
    id_param: Optional[str] = None


_RANGE = (
    Param("from", "date", "first day shown (YYYY-MM-DD)"),
    Param("to", "date", "last day shown (YYYY-MM-DD)"),
)

PAGES: tuple[Page, ...] = (
    Page("dashboard", "/", "Dashboard", "overview: balances, this month's spending and income, upcoming bills",
         (Param("view", "choice", "list or calendar of the month", ("list", "calendar")),)),
    Page("transactions", "/transactions", "Transactions",
         "every transaction, filtered and searchable; the place to find, review or fix transactions",
         (*_RANGE,
          Param("q", "text", "search words (description, payee, notes)"),
          Param("category_id", "ids", "categories (ids from the category tools)"),
          Param("account_id", "ids", "accounts (ids)"),
          Param("payee_id", "id", "one payee (id)"),
          Param("type", "choice", "money out (debit) or in (credit)", ("debit", "credit")),
          Param("uncategorized", "flag", "only transactions without a category"),
          Param("min_amount", "number", "smallest amount"),
          Param("max_amount", "number", "largest amount"),
          Param("tags", "text", "tags, comma separated"),
          Param("flagged", "choice", "flagged to come back to: all, overdue or due soon", ("1", "overdue", "soon")),
          Param("unpaid", "flag", "only bills not paid yet"),
          Param("view", "choice", "list or calendar", ("list", "calendar")))),
    Page("accounts", "/accounts", "Accounts", "all accounts and their balances"),
    Page("account", "/accounts/:id", "Account", "one account: balance over time and its transactions",
         id_param="account_id"),
    Page("budgets", "/budgets", "Budgets", "budgets per category for a month, spent against planned",
         (Param("month", "month", "month shown (YYYY-MM)"),)),
    Page("goals", "/goals", "Goals", "savings goals and how far along they are"),
    Page("recurring", "/recurring", "Recurring", "recurring transactions: subscriptions, salary, bills"),
    Page("categories", "/categories", "Categories", "categories and category groups"),
    Page("payees", "/payees", "Payees", "people and companies money goes to or comes from",
         (Param("q", "text", "search a payee by name"),)),
    Page("rules", "/rules", "Rules", "rules that categorize transactions automatically",
         (Param("tab", "choice", "the rules, the queue to review, or what they did", ("rules", "queue", "history")),)),
    Page("assets", "/assets", "Assets", "investments and other assets: holdings, their transactions, and "
         "performance over time compared with benchmarks",
         (Param("tab", "choice", "holdings, their transactions, or performance with benchmarks",
                ("holdings", "transactions", "performance")),)),
    Page("reports", "/reports", "Reports", "net worth over time, income and expenses, cash flow forecast, "
         "money map of where money goes, statements",
         (Param("tab", "choice", "which report",
                ("net_worth", "income_expenses", "cash_flow", "money_map", "statement")),
          Param("range", "choice", "period shown; needs tab, and each report has its own periods",
                ("this_month", "last_month", "30d", "3m", "6m", "12m", "ytd", "1y", "2y")))),
    Page("groups", "/groups", "Groups", "shared expenses with other people and who owes whom"),
    Page("import", "/import", "Import",
         "import transactions from a bank file (OFX, CSV, QIF), with a guide to exporting one",
         (Param("guide", "flag", "open the guide to saving a statement as OFX or CSV: steps in Nubank, "
                "Itaú, Bradesco, Banco do Brasil, Caixa, Inter and Santander for a Brazilian workspace, "
                "the general steps for any other"),)),
    Page("notifications", "/notifications", "Notifications", "every notification, routine reports included"),
    Page("settings", "/workspace/settings", "Workspace settings", "currency, timezone, members, modules"),
)

_BY_KEY = {p.key: p for p in PAGES}
# The periods each report offers (reports.tsx: the range options of each tab).
_HISTORY = ("this_month", "last_month", "6m", "ytd", "1y", "2y")
REPORT_RANGES = {
    "net_worth": _HISTORY,
    "income_expenses": _HISTORY,
    "statement": _HISTORY,
    "cash_flow": ("3m", "6m", "12m"),
    "money_map": ("this_month", "last_month", "30d", "3m", "6m", "ytd", "1y"),
}
_DATE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")
_MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_AMOUNT_MIN = Decimal("0.0001")
_AMOUNT_MAX = Decimal("1000000000000")


# Names models bring from other tools (the data tools say from_date), read as
# the page's own. A name the page doesn't take is still refused.
ALIASES = {
    "from_date": "from", "start_date": "from", "date_from": "from", "start": "from",
    "to_date": "to", "end_date": "to", "date_to": "to", "end": "to",
    "category_ids": "category_id", "account_ids": "account_id", "search": "q", "query": "q",
    "report": "tab", "period": "range",
}


class NavigationError(Exception):
    """A page or filter the map doesn't have, said so the model can fix it."""


def _id(value: Any, name: str) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except ValueError as exc:
        raise NavigationError(f"{name} takes an id (a UUID from the tools), not {value!r}") from exc


def _value(param: Param, raw: Any) -> Optional[str]:
    """The filter as the page reads it, or None to leave it out."""
    if raw is None or raw == "" or raw is False:
        return None
    if param.kind == "date":
        if not isinstance(raw, str) or not _DATE.match(raw):
            raise NavigationError(f"{param.name} is a date as YYYY-MM-DD")
        try:
            date.fromisoformat(raw)  # a real day: no February 31st
        except ValueError as exc:
            raise NavigationError(f"{param.name}: {raw} is not a day of the calendar") from exc
        return raw
    if param.kind == "month":
        if not isinstance(raw, str) or not _MONTH.match(raw):
            raise NavigationError(f"{param.name} is a month as YYYY-MM")
        return raw
    if param.kind == "id":
        return _id(raw, param.name)
    if param.kind == "ids":
        items = raw if isinstance(raw, list) else str(raw).split(",")
        ids = [_id(i, param.name) for i in items if str(i).strip()]
        return ",".join(ids) or None
    if param.kind == "number":
        try:
            # Exactly as given: 123456.78 stays 123456.78.
            number = Decimal(str(raw))
        except (InvalidOperation, ValueError) as exc:
            raise NavigationError(f"{param.name} is a number") from exc
        # An amount, not 1E+1000000: past a trillion, or (zero aside) below
        # a hundredth of a cent, it is no amount anyone filters by.
        if not number.is_finite():
            raise NavigationError(f"{param.name} is an amount")
        if number.is_zero():
            return "0"
        # The exponent first: comparing 1E+1000000 itself overflows.
        if not -5 <= number.adjusted() <= 12 or not _AMOUNT_MIN <= abs(number) <= _AMOUNT_MAX:
            raise NavigationError(f"{param.name} is an amount between 0.0001 and 1000000000000")
        return format(number.normalize(), "f")
    if param.kind == "flag":
        return "1" if raw in (True, 1, "1", "true", "yes") else None
    if param.kind == "choice":
        if str(raw) not in param.choices:
            raise NavigationError(f"{param.name} is one of: {', '.join(param.choices)}")
        return str(raw)
    text = str(raw).strip()
    return text[:200] or None


def build(page_key: Any, filters: Any = None) -> tuple[Page, str, dict[str, str]]:
    """The page, its link, and the filters as the link carries them."""
    page = _BY_KEY.get(str(page_key))
    if page is None:
        raise NavigationError(f"No page {page_key!r}; pages: {', '.join(_BY_KEY)}")
    given = {ALIASES.get(str(k), str(k)): v for k, v in (filters.items() if isinstance(filters, dict) else ())}
    path = page.path
    if page.id_param:
        target = given.pop(page.id_param, None)
        # The filter of the same name elsewhere takes a list: one id in a list is that id.
        if isinstance(target, list):
            if len(target) != 1:
                raise NavigationError(f"{page.title} shows one: give a single {page.id_param}")
            target = target[0]
        path = path.replace(":id", _id(target, page.id_param))
    known = {p.name: p for p in page.params}
    unknown = sorted(set(given) - set(known))
    if unknown:
        allowed = ", ".join(known) or "none"
        raise NavigationError(f"{page.title} doesn't filter by {', '.join(unknown)}; it takes: {allowed}")
    query: dict[str, str] = {}
    for name, raw in given.items():
        value = _value(known[name], raw)
        if value is not None:
            query[name] = value
    if page.key == "reports" and "range" in query:
        allowed = REPORT_RANGES.get(query.get("tab", ""))
        if allowed is None:
            raise NavigationError("range needs tab: each report has its own periods")
        if query["range"] not in allowed:
            raise NavigationError(f"The {query['tab']} report shows: {', '.join(allowed)}")
    return page, path + (f"?{urlencode(query)}" if query else ""), query


def catalogue() -> str:
    """The map, short, for the system prompt."""
    lines = []
    for p in PAGES:
        filters = ", ".join(
            f"{x.name}" + (f" ({'|'.join(x.choices)})" if x.choices else f" [{x.kind}]") for x in p.params
        )
        target = f"; needs {p.id_param}" if p.id_param else ""
        lines.append(f"- {p.key}: {p.shows}{target}" + (f". Filters: {filters}" if filters else ""))
    periods = "; ".join(f"{tab}: {', '.join(ranges)}" for tab, ranges in REPORT_RANGES.items())
    lines.append(f"  (reports periods by tab: {periods})")
    return "\n".join(lines)


GUIDANCE = (
    "Securo's pages, which you can open for the person with show_page:\n"
    "- When they ask to go somewhere or where to find something ('take me to', 'open', 'where do I "
    "see', 'go to'), call show_page with open=true: the page opens for them.\n"
    "- When you answer a question about their money with numbers (spending, income, budgets, "
    "net worth, investments), also call show_page with open=false on the page that shows it, "
    "filtered the same way, so they can look closer: they get a button.\n"
    "Pick the filters that show exactly what was asked (the dates, the category, uncategorized "
    "only...), using ids from your other tools; never write links yourself. After opening a page, "
    "say in one short line what they are looking at.\n"
)


def primer() -> str:
    return GUIDANCE + catalogue()


def _filter_properties() -> dict[str, Any]:
    """Every filter name any page takes, with its form: models keep to names
    they see in a schema better than to names in prose."""
    kinds = {
        "date": {"type": "string", "description": "YYYY-MM-DD"},
        "month": {"type": "string", "description": "YYYY-MM"},
        "id": {"type": "string", "description": "an id from the tools"},
        "ids": {"type": "array", "items": {"type": "string"}, "description": "ids from the tools"},
        "number": {"type": "number"},
        "flag": {"type": "boolean"},
        "text": {"type": "string"},
    }
    props: dict[str, Any] = {}
    for page in PAGES:
        for param in page.params:
            if param.name in props:
                continue
            spec = dict(kinds.get(param.kind, {"type": "string"}))
            if param.kind == "choice":
                spec = {"type": "string"}
            spec["description"] = param.about if param.kind == "choice" else f"{param.about}"
            props[param.name] = spec
        if page.id_param and page.id_param not in props:
            props[page.id_param] = {"type": "string", "description": f"the {page.key}'s id, from the tools"}
    return props


def definition() -> ToolDefinition:
    return ToolDefinition(
        name=TOOL_NAME,
        description=(
            "Open a Securo page for the person, with filters, or offer it as a button. page: a key "
            "from the page list. filters: only the ones that page takes. open: true when the person "
            "asked to see or go there, false to offer it. label: what the page will show, short, in "
            "the person's language ('Food in November', 'Uncategorized this month')."
        ),
        parameters={
            "type": "object",
            "properties": {
                "page": {"type": "string", "enum": [p.key for p in PAGES]},
                "filters": {
                    "type": "object",
                    "description": "Only the filters the chosen page takes (see the page list)",
                    "properties": _filter_properties(),
                },
                "open": {"type": "boolean"},
                "label": {"type": "string", "maxLength": 120},
            },
            "required": ["page", "open"],
            "additionalProperties": False,
        },
    )


def call(arguments: dict[str, Any]) -> dict[str, Any]:
    """The tool's result: the link and how to show it, or why it was refused."""
    try:
        page, url, query = build(arguments.get("page"), arguments.get("filters"))
    except NavigationError as exc:
        return {"ok": False, "data": {"error": str(exc)}, "text": str(exc), "elapsed_ms": 0}
    label = arguments.get("label")
    data = {
        "kind": "navigate",
        "page": page.key,
        "title": page.title,
        "url": url,
        "filters": query,
        "label": str(label)[:120] if isinstance(label, str) and label.strip() else page.title,
        "open": arguments.get("open") is True,
    }
    return {"ok": True, "data": data, "text": None, "elapsed_ms": 0}
