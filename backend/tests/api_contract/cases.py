"""Turn the OpenAPI spec into contract cases.

One operation (METHOD + path template) fans out into variants:

- ``ok``          the owner calls it with world ids and a generated body
- ``viewer``      a viewer-role member calls a mutating route (expect 403)
- ``empty``       a JSON route with required fields gets ``{}`` (expect 422)
- ``unknown_id``  every id in the path is a fresh uuid (expect 404)
- ``anon``        no credentials at all (expect 401 unless public)

Expected statuses are not written here: they live in baseline.json, so a
behaviour change shows up as a diff of that file.
"""
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from app.main import app
from app.services import reconciliation_policy
from tests.api_contract.bodies import object_for, value_for
from tests.api_contract.world import PNG_BYTES

MUTATING = {"POST", "PUT", "PATCH", "DELETE"}

VARIANT_OK = "ok"
VARIANT_VIEWER = "viewer"
VARIANT_EMPTY = "empty"
VARIANT_UNKNOWN_ID = "unknown_id"
VARIANT_ANON = "anon"
VARIANTS = (VARIANT_OK, VARIANT_VIEWER, VARIANT_EMPTY, VARIANT_UNKNOWN_ID, VARIANT_ANON)

ADMIN_PREFIXES = ("/api/admin/",)

# Path parameter -> world key, where the names differ.
PARAM_WORLD_KEYS = {
    "tx_id": "transaction_id",
    "conn_id": "agents_connection_id",
    "member_user_id": "user_id",
    "id": "user_id",
}

# Same parameter name, different resource, depending on the route prefix.
PARAM_WORLD_KEYS_BY_PREFIX = {
    "/api/asset-classes/": {"class_id": "asset_class_id"},
    "/api/asset-groups/": {"group_id": "asset_group_id"},
    "/api/category-groups/": {"group_id": "category_group_id"},
    # A payout is linked from a credit; the world's first transaction is a debit.
    "/api/assets/income-links/": {"transaction_id": "savings_transaction_id"},
    # Seeded straight into the database: no price refresh runs in the sweep.
    "/api/assets/split-suggestions/": {"suggestion_id": "split_suggestion_id"},
}

# Path parameters that are not ids.
STATIC_PARAMS = {
    "pack_code": "BR",
    "node": reconciliation_policy.MATCH_RECURRING["node"],
    "provider": "pluggy",
    "key": "registration_enabled",
    "surface": "dashboard",
    "kind": "budget_threshold",
    "channel": "in_app",
}

# Parameters that identify a row, so the unknown_id variant swaps them out.
NON_ID_PARAMS = set(STATIC_PARAMS) | {"token"}

_INVOICE_LINES = [{"description": "Consulting", "quantity": 2, "unit_price": "100.00"}]

# Routes whose generated body is not enough to reach the handler's happy
# path. Keyed by (METHOD, path); the callable gets the world. Routes left out
# on purpose answer a domain rule instead (a draft can't be voided, a sole
# owner can't leave): that answer is the contract, and the baseline pins it.
PLACEHOLDER_CHAT = "Contract test"

BODY_OVERRIDES: dict[tuple[str, str], Callable[[dict], Any]] = {
    # A fill takes a symbol or a rate, neither required on its own.
    ("POST", "/api/price-history/assets/{asset_id}/fill"): lambda world: {"symbol": "Contract test"},
    # Layout items are library ids, which a generated string won't match.
    ("PUT", "/api/ui/layouts/{surface}"): lambda world: {"items": [{"id": "overview"}, {"id": "goals"}]},
    ("POST", "/api/budgets"): lambda w: {
        "category_id": w["second_category_id"], "amount": 300, "month": "2026-05-01",
    },
    ("POST", "/api/budgets/batch"): lambda w: {
        "month": "2026-05-01",
        "items": [{"category_id": w["second_category_id"], "amount": 300}],
    },
    ("POST", "/api/budgets/copy-month"): lambda w: {
        "source_month": "2026-04-01", "target_month": "2026-05-01",
    },
    ("POST", "/api/payees/merge"): lambda w: {
        "source_ids": [w["second_payee_id"]], "target_id": w["payee_id"],
    },
    ("POST", "/api/assets/archive"): lambda w: {
        "asset_ids": [w["asset_id"]], "is_archived": True,
    },
    ("POST", "/api/assets/{asset_id}/backfill"): lambda w: {
        "purchase_date": "2026-04-28",
        "purchase_price": 250000,
        "values": [{"date": "2026-04-28", "amount": 250000}],
    },
    ("POST", "/api/assets/{asset_id}/transactions"): lambda w: {
        "kind": "buy", "quantity": 1, "price": 100, "date": "2026-04-28",
    },
    ("POST", "/api/agents/connections"): lambda w: {
        "name": "Second LLM", "kind": "ollama", "base_url": "http://ollama:11434",
    },
    ("PUT", "/api/agents/{agent_id}/tools"): lambda w: [],
    ("POST", "/api/agents/mcp-servers"): lambda w: {"label": "Second tools", "url": "https://other.invalid/mcp"},
    ("POST", "/api/agents/memory"): lambda w: {
        "agent_id": w["agent_id"], "scope": "person", "content": "Paid on the 5th",
    },
    ("PATCH", "/api/agents/memory/{memory_id}"): lambda w: {"content": "Prefers answers with a table"},
    ("POST", "/api/agents/routines"): lambda w: {
        "agent_id": w["agent_id"], "name": "Second routine", "instructions": "Check.",
        "schedule": {"frequency": "daily", "time": "09:00"},
    },
    # The content is optional once a file is attached, so the generated body
    # (required fields only) is empty, which is refused.
    ("POST", "/api/agents/{agent_id}/chat"): lambda w: {"content": PLACEHOLDER_CHAT},
    ("PUT", "/api/asset-groups/order"): lambda w: {"group_ids": [w["asset_group_id"]]},
    ("PUT", "/api/asset-classes/order"): lambda w: {"class_ids": [w["asset_class_id"]]},
    ("PUT", "/api/assets/order"): lambda w: {"asset_ids": [w["asset_id"]]},
    ("POST", "/api/assets/{asset_id}/incomes"): lambda w: {
        "income_type": "dividend", "amount": "12.50", "tax_withheld": "1.50", "date": "2026-04-28",
    },
    ("POST", "/api/assets/{asset_id}/income-links"): lambda w: {
        "transaction_ids": [w["savings_transaction_id"]], "income_type": "dividend",
    },
    ("PATCH", "/api/assets/incomes/{income_id}"): lambda w: {"notes": "Quarterly"},
    ("PUT", "/api/assets/income-links/{transaction_id}"): lambda w: {
        "links": [{"asset_id": w["asset_id"], "income_type": "dividend"}],
    },
    ("POST", "/api/assets/benchmarks/custom"): lambda w: {
        "name": "Contract Blend",
        "components": [
            {"provider": "yahoo", "symbol": "SPY", "name": "SPDR S&P 500", "weight": "60.00"},
            {"provider": "yahoo", "symbol": "AGG", "name": "iShares Core Agg", "weight": "40.00"},
        ],
    },
    ("PATCH", "/api/assets/benchmarks/custom/{benchmark_id}"): lambda w: {
        "name": "Updated Blend",
        "components": [
            {"provider": "yahoo", "symbol": "SPY", "name": "SPDR S&P 500", "weight": "70.00"},
            {"provider": "yahoo", "symbol": "AGG", "name": "iShares Core Agg", "weight": "30.00"},
        ],
    },
    ("POST", "/api/invoices"): lambda w: {
        "payee_id": w["payee_id"], "currency": "USD", "lines": _INVOICE_LINES,
    },
    ("POST", "/api/invoice-schedules"): lambda w: {
        "name": "Second retainer", "frequency": "monthly", "payee_id": w["payee_id"],
        "lines": _INVOICE_LINES,
    },
    ("PATCH", "/api/admin/settings/{key}"): lambda w: {"value": "true"},
    ("POST", "/api/transactions/link-transfer"): lambda w: {
        "transaction_ids": [w["second_transaction_id"], w["savings_transaction_id"]],
    },
}

# Routes that read the request body themselves instead of through a model, so
# the OpenAPI spec declares no requestBody and the sweep would send none: an
# empty body answers 400 there before the case reaches what it checks.
MANUAL_JSON_BODIES: dict[tuple[str, str], Callable[[dict], Any]] = {
    ("PUT", "/api/admin/email"): lambda world: {"templates": {}, "first_access_templates": {}},
}

# Routes that need an issued (open) invoice rather than the world's draft.
_ISSUED_INVOICE = {"invoice_id": "issued_invoice_id"}
PARAM_WORLD_KEYS_BY_OPERATION: dict[tuple[str, str], dict[str, str]] = {
    (method, f"/api/invoices/{{invoice_id}}/{action}"): _ISSUED_INVOICE
    for method, action in (
        ("POST", "void"),
        ("POST", "uncollectible"),
        ("POST", "make-recurring"),
        ("POST", "allocations"),
        ("POST", "deductions"),
        ("POST", "share"),
        ("GET", "statement"),
    )
}
PARAM_WORLD_KEYS_BY_OPERATION.update({
    (method, f"/api/accounts/{{account_id}}/{route}"): {"account_id": "loan_account_id"}
    for method, route in (("GET", "loan-schedule"), ("POST", "loan-balance"))
})

@dataclass(frozen=True)
class KnownBug:
    """A bug on the baseline branch: what the route *should* answer, and why it doesn't."""

    expected: int
    reason: str


# The baseline records the correct status; the case is a strict xfail until
# the fix lands, at which point the unexpected pass forces this entry out.
KNOWN_BUGS: dict[tuple[str, str, str], KnownBug] = {}

# Routes that answer 500 on purpose, by an explicit HTTPException. The 500
# guard skips these; each one is a design choice worth revisiting, not a crash.
DELIBERATE_500: dict[tuple[str, str], str] = {
    ("GET", "/api/auth/oidc/login"):
        "raises HTTPException(500) when OIDC_CLIENT_ID is unset (server misconfiguration)",
}

# Routes whose SQL only runs on Postgres. The SQLite sweep skips them; the
# live probe against a running stack covers them.
POSTGRES_ONLY: dict[tuple[str, str], str] = {
    ("GET", "/api/reports/income-expenses"): "to_char() is Postgres-only",
    ("GET", "/api/dashboard/monthly-trend"): "to_char() is Postgres-only",
}


@dataclass(frozen=True)
class Operation:
    method: str
    path: str
    params: tuple[dict, ...]
    content_type: str | None
    body_schema: dict | None

    @property
    def key(self) -> str:
        return f"{self.method} {self.path}"

    @property
    def path_params(self) -> list[str]:
        return [p["name"] for p in self.params if p["in"] == "path"]

    @property
    def has_id_param(self) -> bool:
        return any(name not in NON_ID_PARAMS for name in self.path_params)


SPEC = app.openapi()
COMPONENTS = SPEC.get("components", {})


def _operations() -> list[Operation]:
    ops = []
    for path, methods in SPEC["paths"].items():
        for method, op in methods.items():
            content = op.get("requestBody", {}).get("content", {})
            ctype = next(iter(content), None)
            ops.append(
                Operation(
                    method=method.upper(),
                    path=path,
                    params=tuple(op.get("parameters", [])),
                    content_type=ctype,
                    body_schema=content.get(ctype, {}).get("schema") if ctype else None,
                )
            )
    return ops


OPERATIONS = _operations()


def _requires_fields(op: Operation) -> bool:
    if op.content_type != "application/json" or not op.body_schema:
        return False
    schema = op.body_schema
    while "$ref" in schema:
        schema = COMPONENTS["schemas"][schema["$ref"].rsplit("/", 1)[-1]]
    return bool(schema.get("required"))


def variants_for(op: Operation) -> list[str]:
    out = [VARIANT_OK, VARIANT_ANON]
    if op.method in MUTATING and not op.path.startswith(ADMIN_PREFIXES):
        out.append(VARIANT_VIEWER)
    if _requires_fields(op):
        out.append(VARIANT_EMPTY)
    if op.has_id_param:
        out.append(VARIANT_UNKNOWN_ID)
    return out


def _world_key(op: Operation, name: str) -> str:
    per_operation = PARAM_WORLD_KEYS_BY_OPERATION.get((op.method, op.path), {})
    if name in per_operation:
        return per_operation[name]
    for prefix, mapping in PARAM_WORLD_KEYS_BY_PREFIX.items():
        if op.path.startswith(prefix) and name in mapping:
            return mapping[name]
    return PARAM_WORLD_KEYS.get(name, name)


def fill_path(op: Operation, world: dict, unknown_ids: bool = False) -> str:
    values = {}
    for name in op.path_params:
        if name in STATIC_PARAMS:
            values[name] = STATIC_PARAMS[name]
        elif unknown_ids:
            values[name] = str(uuid.uuid4())
        else:
            values[name] = world.get(_world_key(op, name)) or str(uuid.uuid4())
    return op.path.format(**values)


def query_for(op: Operation, world: dict) -> dict:
    query = {}
    for param in op.params:
        if param["in"] == "query" and param.get("required"):
            query[param["name"]] = value_for(param["name"], param.get("schema", {}), COMPONENTS, world)
    return query


def _body(op: Operation, world: dict) -> Any:
    override = BODY_OVERRIDES.get((op.method, op.path))
    if override is not None:
        try:
            return override(world)
        except KeyError:
            # Cases without a seeded world: the generated body is enough,
            # since the request is refused before the body matters.
            pass
    return object_for(op.body_schema or {}, COMPONENTS, world)


def request_kwargs(op: Operation, world: dict, empty_body: bool = False) -> dict:
    kwargs: dict = {}
    query = query_for(op, world)
    if query:
        kwargs["params"] = query
    manual = MANUAL_JSON_BODIES.get((op.method, op.path))
    if manual is not None:
        if not empty_body:
            kwargs["json"] = manual(world)
    elif op.content_type == "application/json":
        if empty_body:
            kwargs["json"] = {}
        else:
            kwargs["json"] = _body(op, world)
    elif op.content_type == "multipart/form-data":
        kwargs["files"] = {"file": ("upload.png", PNG_BYTES, "image/png")}
    elif op.content_type == "application/x-www-form-urlencoded":
        kwargs["data"] = {"username": "test@example.com", "password": "testpass123"}
    return kwargs
