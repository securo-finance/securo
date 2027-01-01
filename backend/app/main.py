import asyncio
import logging
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app.api.accounts import router as accounts_router
from app.api.budgets import router as budgets_router
from app.api.backups import router as backups_router
from app.api.goals import router as goals_router
from app.api.groups import router as groups_router
from app.api.categories import router as categories_router
from app.api.category_groups import router as category_groups_router
from app.api.connections import router as connections_router
from app.api.own_provider_credentials import router as own_provider_credentials_router
from app.api.custom_auth import router as custom_auth_router
from app.api.dashboard import router as dashboard_router
from app.api.import_logs import router as import_logs_router
from app.api.oidc_auth import router as oidc_auth_router
from app.api.password_reset import router as password_reset_router
from app.api.passkeys import router as passkeys_router
from app.api.forecast import router as forecast_router
from app.api.import_transactions import router as import_router
from app.api.onboarding import router as onboarding_router
from app.api.info import router as info_router
from app.api.recurring_transactions import router as recurring_router
from app.api.reconciliation import router as reconciliation_router
from app.api.rules import router as rules_router
from app.api.assets import router as assets_router
from app.api.asset_groups import router as asset_groups_router
from app.api.asset_classes import router as asset_classes_router
from app.api.asset_incomes import router as asset_incomes_router
from app.api.asset_split_suggestions import router as asset_split_suggestions_router
from app.api.price_history import router as price_history_router
from app.api.collections import router as collections_router
from app.api.reports import router as reports_router
from app.api.search import router as search_router
from app.api.setup import router as setup_router
from app.api.currencies import router as currencies_router
from app.api.export import router as export_router
from app.api.financial_months import router as financial_months_router
from app.api.fx_rates import router as fx_rates_router
from app.api.attachments import router as attachments_router
from app.api.fiscal import router as fiscal_router
from app.api.invoice_attachments import router as invoice_attachments_router
from app.api.invoice_schedules import router as invoice_schedules_router
from app.api.invoices import router as invoices_router
from app.api.mortgage_payments import router as mortgage_payments_router
from app.api.products import router as products_router
from app.api.public_invoices import router as public_invoices_router
from app.api.operator import router as operator_router
from app.api.quotas import router as quotas_router
from app.api.notifications import router as notifications_router
from app.api.payees import router as payees_router
from app.api.reimbursements import router as reimbursements_router
from app.api.settings import router as settings_router
from app.api.timezones import router as timezones_router
from app.api.transactions import router as transactions_router
from app.api.two_factor import router as two_factor_router
from app.api.user_lookup import router as user_lookup_router
from app.api.workspaces import router as workspaces_router
from app.api.invitations import router as invitations_router
from app.api.access_log import router as access_log_router
from app.api.account_email import router as account_email_router
from app.api.users_me import router as users_me_router
from app.api.access_tokens import router as access_tokens_router, token_info_router
from app.api.plugins import router as plugins_router
from app.api.ui_layouts import router as ui_layouts_router
from app.api.admin import router as admin_router, check_registration_enabled
from app.core.auth import SESSION_TOKEN_HEADER, fastapi_users
from app.core.auth_policy import require_local_auth_enabled
from app.core.config import get_settings
from app.core.nul_guard import NulGuardMiddleware
from app.core.rate_limit import login_rate_limit, register_rate_limit, password_reset_rate_limit
from app.core import redis as redis_client
from app.core.redis import close_redis
from app.schemas.user import UserCreate, UserRead, UserUpdate
from app.services.financial_month import MonthOutOfRange

logger = logging.getLogger(__name__)
settings = get_settings()


async def _warm_tesouro_cache() -> None:
    """Pre-load the Tesouro Direto price cache so the first bond search is
    instant instead of waiting on the cold ~25s CSV download.

    Gated to instances that actually serve Brazilian users (a workspace with
    BRL as its default currency) so a non-Brazilian deployment never calls the
    Brazilian government endpoint just because the feature ships on by default.
    """
    try:
        if not get_settings().tesouro_direto_enabled:
            return
        from sqlalchemy import select

        from app.core.app_clock import get_timezone, use_resolved_timezone
        from app.core.database import async_session_maker
        from app.models.workspace import Workspace

        async with async_session_maker() as session:
            has_brl = await session.scalar(
                select(Workspace.id).where(Workspace.default_currency == "BRL").limit(1)
            )
            if not has_brl:
                return
            operation_timezone = await get_timezone(session)

        from app.providers.tesouro_direto import get_tesouro_direto_provider

        with use_resolved_timezone(operation_timezone):
            await get_tesouro_direto_provider().get_available_bonds()
            logger.info("Startup: warmed Tesouro Direto price cache")
    except Exception:
        logger.exception("Startup: Tesouro Direto cache warm failed")


async def _load_stored_secret_key() -> None:
    from app.core.config import load_stored_secret_key

    for _ in range(60):
        if await asyncio.to_thread(load_stored_secret_key):
            return
        await asyncio.sleep(5)


async def _check_plugin_runner() -> None:
    """Probe the configured plugin runner at startup and warn if it can't be reached."""
    try:
        from app.plugins import runner

        if not await runner.reachable(force=True):
            logger.warning(
                "Startup: plugin runner is configured (%s) but could not be reached. "
                "Plugins with code will be unavailable until the plugins service is running.",
                get_settings().plugins_runner_url,
            )
    except Exception:
        logger.exception("Startup: plugin runner reachability check failed")


STARTUP_SYNC_CLAIM_KEY = "startup:sync_all_connections"
STARTUP_SYNC_CLAIM_SECONDS = 600


def _process_start_ticks(pid: int) -> str | None:
    """When the process started, in clock ticks since boot (Linux), or None."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            stat = f.read()
    except OSError:
        return None
    # The command name sits in parentheses and may hold spaces; the start
    # time is field 22, the 20th after the closing parenthesis.
    fields = stat.rsplit(")", 1)[-1].split()
    return fields[19] if len(fields) > 19 else None


def _startup_generation() -> str | None:
    """One id per start of the API, shared by the processes of that start.

    The processes of `uvicorn --workers N` are children of one supervisor, so
    they share its pid and start time; a restart brings a new supervisor and
    a new id. A single process (no supervisor) names itself. None when it
    can't be told, and then each process dispatches as before.
    """
    import multiprocessing

    parent = multiprocessing.parent_process()
    pid = parent.pid if parent is not None and parent.pid else os.getpid()
    if pid is None:
        return None
    started = _process_start_ticks(pid)
    if started is None:
        return None
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            boot = f.read().strip()
    except OSError:
        boot = "noboot"
    return f"{boot}:{pid}:{started}"


async def _claim_startup_sync() -> str | None:
    """The claimed key for the one API process that dispatches the startup sync.

    With WEB_CONCURRENCY above 1 every process runs the lifespan. Two
    sync runs started together can both pick the same stale connection and
    call the bank twice, so the first process of a start to set the key
    dispatches and its siblings skip (None). The key is scoped to that start,
    so a restart within the expiry still sweeps. "" means dispatch without a
    claim: Redis can't be reached, or the start can't be told apart.
    """
    generation = _startup_generation()
    if generation is None:
        return ""
    key = f"{STARTUP_SYNC_CLAIM_KEY}:{generation}"
    try:
        client = await redis_client.get_redis()
        claimed = await client.set(key, "1", nx=True, ex=STARTUP_SYNC_CLAIM_SECONDS)
    except Exception:
        logger.warning("Startup: could not claim the sync dispatch; dispatching anyway")
        return ""
    return key if claimed else None


async def _release_startup_sync(key: str) -> None:
    """Give the claim back after a failed dispatch, so a sibling still starting can send it."""
    if not key:
        return
    try:
        client = await redis_client.get_redis()
        await client.delete(key)
    except Exception:
        logger.warning("Startup: could not release the sync dispatch claim")


async def _dispatch_startup_sync() -> None:
    """Dispatch a sync of every stale bank connection, once per startup."""
    key = await _claim_startup_sync()
    if key is None:
        logger.info("Startup: another API process already dispatched sync_all_connections")
        return
    try:
        from app.worker import celery_app  # noqa: F811

        celery_app.send_task("app.tasks.sync_tasks.sync_all_connections")
        logger.info("Startup: dispatched sync_all_connections task to Celery")
    except Exception:
        logger.exception("Startup: failed to dispatch sync task")
        await _release_startup_sync(key)


def _dispatch_rule_pack_refresh() -> None:
    """Bring installed built-in rule packs up to date (ADR 0079).

    Every API process may send it: the task does nothing once the packs this
    version ships were applied, and a refresh that loses a race to another
    changes nothing.
    """
    try:
        from app.worker import celery_app  # noqa: F811

        celery_app.send_task("app.tasks.rule_pack_tasks.refresh_installed_rule_packs")
    except Exception:
        logger.exception("Startup: failed to dispatch the rule pack refresh")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Agents on means the API mints MCP tokens and the MCP server accepts
    # them. Refuse to start when the signing key is a public default: every
    # token would be forgeable, and the failure is otherwise silent until
    # someone uses it (issue #1174).
    if os.getenv("AGENTS_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on"):
        from app.agents.mcp.keys import resolve_mcp_jwt_secret

        resolve_mcp_jwt_secret()

    if settings.row_security_enabled:
        from app.core.database import async_session_maker
        from app.core.row_security import check_connection

        async with async_session_maker() as session:
            await check_connection(session)

    # Old credentials may need the instance key as a fallback; read it off
    # the event loop, and keep trying while the database comes up.
    app.state.stored_key_task = asyncio.create_task(_load_stored_secret_key())

    await _dispatch_startup_sync()
    _dispatch_rule_pack_refresh()
    # Background pre-warm of the Tesouro cache (non-blocking; gated to BRL
    # instances inside the helper). Kept on app.state so it isn't GC'd.
    app.state.tesouro_warm_task = asyncio.create_task(_warm_tesouro_cache())

    from app.core.feature_flags import feature_flag
    from app.plugins import runner

    if feature_flag("PLUGINS_ENABLED") and runner.configured():
        app.state.plugin_runner_check_task = asyncio.create_task(_check_plugin_runner())
    yield
    # Shutdown
    task = getattr(app.state, "plugin_runner_check_task", None)
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    await close_redis()


app = FastAPI(
    title=settings.app_name,
    openapi_url="/api/openapi.json",
    docs_url="/api/docs",
    lifespan=lifespan,
)

# Text holding U+0000 is refused before any route runs; Postgres would fail
# on it with a 500. Added before CORS, so CORS stays outermost and the 422
# still carries its headers.
app.add_middleware(NulGuardMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.frontend_url],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # A frontend on another origin reads the session handed back after a
    # password change (ADR 0063).
    # `X-Files-Missing` says what an archive of fiscal documents left out.
    expose_headers=[SESSION_TOKEN_HEADER, "X-Files-Missing"],
)


# A request that finds no free connection waits for one and then fails with
# SQLAlchemy's pool timeout. That is the instance being busy, not a bad
# request, so it answers 503 with a sentence that says so, and the client knows
# to retry. Without this it surfaced as a 500 carrying "QueuePool limit of size
# 5 overflow 10 reached" (issue #1901).
@app.exception_handler(MonthOutOfRange)
async def month_out_of_range(request: Request, exc: MonthOutOfRange) -> JSONResponse:
    return JSONResponse(status_code=422, content={"detail": str(exc)})


@app.exception_handler(PoolTimeoutError)
async def database_pool_exhausted(request: Request, exc: PoolTimeoutError) -> JSONResponse:
    logger.warning("Database pool exhausted on %s %s: %s", request.method, request.url.path, exc)
    return JSONResponse(
        status_code=503,
        content={"detail": "The instance is at its database connection limit. Try again in a moment."},
        headers={"Retry-After": "5"},
    )

# Auth routes — custom login/logout with 2FA support (mounted first to take precedence)
app.include_router(
    custom_auth_router,
    prefix="/api/auth",
    tags=["auth"],
    dependencies=[Depends(login_rate_limit)],
)
app.include_router(
    two_factor_router,
    prefix="/api/auth",
    tags=["auth"],
)
app.include_router(
    passkeys_router,
    prefix="/api/auth",
    tags=["auth"],
)
app.include_router(oidc_auth_router)
app.include_router(
    fastapi_users.get_register_router(UserRead, UserCreate),
    prefix="/api/auth",
    tags=["auth"],
    dependencies=[
        Depends(require_local_auth_enabled),
        Depends(check_registration_enabled),
        Depends(register_rate_limit),
    ],
)
app.include_router(
    password_reset_router,
    prefix="/api/auth",
    tags=["auth"],
    dependencies=[Depends(require_local_auth_enabled), Depends(password_reset_rate_limit)],
)
app.include_router(user_lookup_router)
app.include_router(account_email_router)
# fastapi-users mounts superuser-only `GET`, `PATCH` and `DELETE /{id}` beside
# `/me`. Through `PATCH /{id}` an administrator could set another account's
# address, password or flags in one request, with no reason and no entry in the
# access log: the second door around ADR 0042 (#556). Only the `/me` routes are
# kept; every administrative change goes through `/api/admin/users/{id}`, which
# asks for a reason and records it.
#
# Of those two, only the `GET` comes from the library: `PATCH /me` is
# `app/api/users_me.py`, which takes the account's row before writing it so a
# concurrent deletion cannot make the edit fail with a 500 (#567).
users_router = fastapi_users.get_users_router(UserRead, UserUpdate)
users_router.routes = [
    route
    for route in users_router.routes
    if isinstance(route, APIRoute)
    and route.path == "/me"
    and route.methods == {"GET"}
]
app.include_router(users_me_router)
app.include_router(
    users_router,
    prefix="/api/users",
    tags=["users"],
)

# Domain routes
app.include_router(categories_router)
app.include_router(category_groups_router)
app.include_router(rules_router)
app.include_router(reconciliation_router)
app.include_router(transactions_router)
app.include_router(reimbursements_router)
app.include_router(mortgage_payments_router)
app.include_router(import_router)
app.include_router(import_logs_router)
app.include_router(accounts_router)
app.include_router(connections_router)
app.include_router(own_provider_credentials_router)
app.include_router(recurring_router)
app.include_router(forecast_router)
app.include_router(budgets_router)

app.include_router(goals_router)
app.include_router(groups_router)
# Before assets_router: its GET /{asset_id} would take /split-suggestions.
app.include_router(asset_split_suggestions_router)
app.include_router(assets_router)
app.include_router(asset_groups_router)
app.include_router(asset_classes_router)
app.include_router(asset_incomes_router)
app.include_router(price_history_router)
app.include_router(collections_router)
app.include_router(dashboard_router)
app.include_router(reports_router)
app.include_router(search_router)
app.include_router(setup_router)
app.include_router(currencies_router)
app.include_router(timezones_router)
app.include_router(financial_months_router)
app.include_router(fx_rates_router)
app.include_router(export_router)
app.include_router(backups_router)
app.include_router(attachments_router)
app.include_router(fiscal_router)
app.include_router(notifications_router)
app.include_router(payees_router)
app.include_router(invoices_router)
app.include_router(invoice_attachments_router)
app.include_router(invoice_schedules_router)
app.include_router(public_invoices_router)
app.include_router(operator_router)
app.include_router(quotas_router)
app.include_router(products_router)
app.include_router(settings_router)
app.include_router(workspaces_router)
app.include_router(invitations_router)
app.include_router(access_tokens_router)
app.include_router(token_info_router)
app.include_router(plugins_router)
app.include_router(ui_layouts_router)
app.include_router(admin_router)
app.include_router(access_log_router)
app.include_router(info_router)
app.include_router(onboarding_router)

# Pluggy's webhook (issue #2210): only an instance with a signing secret from
# a licensed Pluggy account has it. Empty, nothing is imported or mounted and
# connections sync on the hourly schedule alone (ADR 0004).
if settings.pluggy_webhook_enabled:
    from app.api.webhooks import router as webhooks_router

    app.include_router(webhooks_router)

# Fiscal documents issued from invoices (ADR 0109).
if settings.fiscal_documents_enabled:
    from app.api.fiscal_documents import router as fiscal_documents_router

    app.include_router(fiscal_documents_router)




# Optional agents/MCP/LLM module — fully gated by AGENTS_ENABLED so users
# who don't want this feature pay zero cost (no imports, no routes, no
# background tasks). The module itself is self-contained in app/agents/.
if os.getenv("AGENTS_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on"):
    try:
        from app.agents.api.info import router as agents_info_router
        from app.agents.api.agents import router as agents_router
        from app.agents.api.connections import router as agents_connections_router
        from app.agents.api.conversations import router as agents_conversations_router
        from app.agents.api.chat import router as agents_chat_router
        from app.agents.api.runs import router as agents_runs_router
        from app.agents.api.knowledge import router as agents_knowledge_router
        from app.agents.api.mcp_tokens import router as agents_mcp_tokens_router
        from app.agents.api.mcp_servers import router as agents_mcp_servers_router
        from app.agents.api.routines import router as agents_routines_router
        from app.agents.api.memory import router as agents_memory_router
        from app.agents.api.transcription import router as agents_transcription_router
        from app.agents.api.onboarding import router as agents_onboarding_router
        # Document reading is part of the agents module (ADR 0037): with
        # agents off, none of its code is even imported.
        from app.api.document_extractions import router as document_ai_router
        # The agent for what the rules leave uncategorized (ADR 0076).
        from app.api.category_fallback import router as category_fallback_router

        # Mount literal-prefix routers (conversations, connections,
        # mcp-tokens) BEFORE the generic agents router so paths like
        # /api/agents/connections don't get captured by /api/agents/{agent_id}.
        app.include_router(agents_info_router)
        app.include_router(agents_connections_router)
        app.include_router(agents_conversations_router)
        app.include_router(agents_runs_router)
        app.include_router(agents_mcp_tokens_router)
        app.include_router(agents_mcp_servers_router)
        app.include_router(agents_routines_router)
        app.include_router(agents_memory_router)
        app.include_router(agents_transcription_router)
        app.include_router(agents_onboarding_router)
        app.include_router(agents_router)
        app.include_router(agents_chat_router)
        app.include_router(agents_knowledge_router)
        app.include_router(document_ai_router)
        app.include_router(category_fallback_router)
        logger.info("Agents feature enabled — mounted /api/agents routes")
    except Exception:
        logger.exception("Agents feature flag is on but import failed; routes not mounted")


@app.get("/api/health")
async def health_check():
    return {"status": "healthy"}


# Serve the built SPA from this process. Inert unless FRONTEND_DIST_PATH
# points at a real directory, so the published backend image, which contains
# no frontend build, behaves exactly as before.
#
# `app.frontend()` rather than mounting StaticFiles at "/": a Mount at the
# root matches every path, so an unknown /api/... would be answered with
# index.html and HTTP 200 instead of a JSON 404, and the trailing-slash
# redirect would never be reached. The frontend route is low-priority (it is
# consulted after every real route, after 405 handling, and after the
# redirect) and its index.html fallback only fires for requests that accept
# text/html. A caveat worth knowing: that makes `curl /transactions` a 404,
# because curl sends `Accept: */*`. Health checks should use /api/health.
_frontend_dist = settings.frontend_dist_path.strip()
if _frontend_dist and os.path.isdir(_frontend_dist):
    from app.core.spa import FrontendCacheHeadersMiddleware

    app.add_middleware(FrontendCacheHeadersMiddleware)
    # The isdir() above is the check; check_dir would only re-run it and
    # raise at import time on a race.
    app.frontend("/", directory=_frontend_dist, check_dir=False)
    logger.info("Serving the frontend in-process from %s", _frontend_dist)
elif _frontend_dist:
    logger.warning(
        "FRONTEND_DIST_PATH=%s is not a directory; the frontend is not served",
        _frontend_dist,
    )
