import logging
from collections.abc import AsyncIterator

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.core.config import get_settings

settings = get_settings()
logger = logging.getLogger(__name__)

ASYNC_POSTGRES_DRIVER = "postgresql+asyncpg"


# Settings the engine sends when it opens a connection. A pooler that refuses
# one of them makes the engine connect again without any of them.
SESSION_SETTINGS = ("plan_cache_mode", "jit")


def asyncpg_connect_args(
    database_url: str, force_custom_plans: bool, jit: bool = True
) -> dict[str, object]:
    """Arguments the asyncpg driver takes for this database.

    ``plan_cache_mode`` and ``jit`` are PostgreSQL settings, so they only go to
    PostgreSQL on asyncpg: the test database is SQLite and another driver would
    reject an argument it does not know.

    force_custom_plans plans each statement with the values of its call (issue
    #584). jit=False turns JIT compilation off for the API's own connections,
    whatever the server says: the bundled database already starts with it off
    (#583), but one created before that, or one outside Compose, still has it
    on, and the transaction list with shared parts crossed its cost threshold
    and spent more time compiling than running (#663). A setting left on sends
    nothing and keeps the server's own value, which is the way out for an
    instance behind a connection pooler that refuses an unknown startup
    parameter.
    """
    if not database_url.startswith(ASYNC_POSTGRES_DRIVER):
        return {}
    server_settings: dict[str, str] = {}
    if force_custom_plans:
        server_settings["plan_cache_mode"] = "force_custom_plan"
    if not jit:
        server_settings["jit"] = "off"
    return {"server_settings": server_settings} if server_settings else {}


def refuses_session_setting(error: BaseException) -> bool:
    """Whether a connection was refused for one of the startup settings.

    PgBouncer answers "unsupported startup parameter: plan_cache_mode"; a server
    or proxy that does not know the setting answers "unrecognized configuration
    parameter". Any other failure is a real one and is raised as it is.
    """
    message = str(error).lower()
    return any(name in message for name in SESSION_SETTINGS) and (
        "unsupported startup parameter" in message
        or "unrecognized configuration parameter" in message
    )


def connect_without_refused_session_settings(engine: AsyncEngine) -> None:
    """Retry a refused connection once without the startup settings, then stop sending them.

    plan_cache_mode is on by default (issue #584) and jit goes off by default
    (#663). An instance whose database sits behind a pooler that refuses
    unknown startup parameters (PgBouncer in transaction mode) could not
    connect at all after upgrading. The first refusal logs a warning and every
    later connection of this engine goes without them, so the API stays up and
    the server's own values apply.
    """
    state = {"drop": False}

    @event.listens_for(engine.sync_engine, "do_connect")
    def _connect(dialect, conn_rec, cargs, cparams):
        if state["drop"]:
            _drop_session_settings(cparams)
            return None
        try:
            return dialect.connect(*cargs, **cparams)
        except Exception as error:
            if not refuses_session_setting(error) or not _drop_session_settings(cparams):
                raise
            state["drop"] = True
            logger.warning(
                "The database connection refused a startup parameter (%s); "
                "connecting without plan_cache_mode and jit. Set "
                "DB_FORCE_CUSTOM_PLANS=false and DB_JIT=on to silence this, or "
                "allow the parameters in the pooler (PgBouncer: "
                "ignore_startup_parameters).",
                error,
            )
            return dialect.connect(*cargs, **cparams)


def _drop_session_settings(cparams: dict) -> bool:
    server_settings = cparams.get("server_settings")
    if not server_settings or not any(name in server_settings for name in SESSION_SETTINGS):
        return False
    rest = {k: v for k, v in server_settings.items() if k not in SESSION_SETTINGS}
    if rest:
        cparams["server_settings"] = rest
    else:
        cparams.pop("server_settings")
    return True


def create_app_engine(database_url: str | None = None) -> AsyncEngine:
    """The engine that serves requests, with the settings of the instance.

    pool_pre_ping validates a pooled connection before handing it to the
    application. Without it, a PostgreSQL failover leaves dead connections in
    the pool and the first request that borrows one fails with
    "connection is closed" instead of transparently reconnecting.

    pool_size and max_overflow come from the instance settings, so a busy
    instance can raise them together with the database's max_connections
    (issue #1901).
    """
    url = database_url or settings.database_url
    connect_args = asyncpg_connect_args(url, settings.db_force_custom_plans, settings.db_jit)
    pool_options = {}
    if settings.metrics_enabled:
        from app.core.database_metrics import MeasuredAsyncPool

        if url.startswith(ASYNC_POSTGRES_DRIVER):
            pool_options["poolclass"] = MeasuredAsyncPool
    engine = create_async_engine(
        url,
        echo=settings.debug,
        pool_pre_ping=True,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        connect_args=connect_args,
        **pool_options,
    )
    if connect_args:
        connect_without_refused_session_settings(engine)
    if settings.metrics_enabled:
        from app.core.database_metrics import instrument_database

        instrument_database(engine.sync_engine)
    return engine


engine = create_app_engine()
async_session_maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


async def get_async_session() -> AsyncIterator[AsyncSession]:
    from app.core.app_clock import use_timezone

    async with async_session_maker() as session:
        async with use_timezone(session):
            yield session
