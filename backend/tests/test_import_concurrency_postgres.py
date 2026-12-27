"""Two imports into the same account at once, against real PostgreSQL (#613).

SQLite runs one write at a time, so it cannot show the deadlock: the import
log's foreign key takes a key-share lock on the account row, and two imports
that both held it and then asked for the update lock deadlocked, with
Postgres aborting one of them (a 500 at the API). The account is now locked
before the log is written, so the second import waits for the first.
"""
import asyncio
from collections import Counter
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app.models.import_log import ImportLog
from app.models.transaction import Transaction
from app.schemas.transaction import TransactionImport
from app.services import import_service


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """Each test starts in a fresh per-test PostgreSQL schema."""


def _batch(tag: str, rows: int = 3) -> list[TransactionImport]:
    return [
        TransactionImport(
            description=f"Batch {tag} row {i}",
            amount=Decimal(f"{10 + i}.{len(tag):02d}"),
            date=date(2026, 3, 1 + i),
            type="debit",
        )
        for i in range(rows)
    ]


def _meet_before_writing(monkeypatch, parties: int) -> None:
    """Hold every import at its first step until `parties` of them got there.

    The category check runs before anything is locked or written, so the
    imports leave it together and race for the account from the same point:
    the interleaving that deadlocked every time, without relying on timing.
    """
    arrived = 0
    everyone = asyncio.Event()
    real_check = import_service._ensure_categories_in_workspace

    async def meet(*args, **kwargs):
        nonlocal arrived
        await real_check(*args, **kwargs)
        arrived += 1
        if arrived >= parties:
            everyone.set()
        await asyncio.wait_for(everyone.wait(), timeout=30)

    monkeypatch.setattr(import_service, "_ensure_categories_in_workspace", meet)


async def _import(postgres_sessions, workspace_id, user_id, account_id, tag):
    async with postgres_sessions() as own:
        return await import_service.import_transactions(
            own, workspace_id, user_id, account_id, _batch(tag), "import",
            filename=f"{tag}.csv", detected_format="csv",
        )


async def _counts(postgres_sessions, account_id) -> tuple[int, int]:
    async with postgres_sessions() as fresh:
        rows = await fresh.scalar(
            select(func.count()).select_from(Transaction).where(Transaction.account_id == account_id)
        )
        logs = await fresh.scalar(
            select(func.count()).select_from(ImportLog).where(ImportLog.account_id == account_id)
        )
    return rows or 0, logs or 0


@pytest.mark.asyncio
async def test_two_imports_into_one_account_both_land(
    postgres_sessions, test_user, test_workspace, test_account, monkeypatch,
):
    """Ten rounds of a pair started together: every import lands, none is aborted."""
    for round_ in range(10):
        # A fresh meeting point each round: the event of the last one is set.
        _meet_before_writing(monkeypatch, parties=2)
        results = await asyncio.wait_for(
            asyncio.gather(
                _import(postgres_sessions, test_workspace.id, test_user.id, test_account.id, f"a{round_}"),
                _import(postgres_sessions, test_workspace.id, test_user.id, test_account.id, f"b{round_}"),
            ),
            timeout=60,
        )
        assert [imported for imported, *_ in results] == [3, 3]

    assert await _counts(postgres_sessions, test_account.id) == (60, 20)


@pytest.mark.asyncio
async def test_ten_imports_at_once_all_land(
    postgres_sessions, test_user, test_workspace, test_account, monkeypatch,
):
    """Ten batches in parallel on one account: all of them land, rows add up."""
    _meet_before_writing(monkeypatch, parties=10)
    results = await asyncio.wait_for(
        asyncio.gather(*(
            _import(postgres_sessions, test_workspace.id, test_user.id, test_account.id, f"p{i}")
            for i in range(10)
        )),
        timeout=120,
    )
    assert all(imported == 3 for imported, *_ in results)
    assert await _counts(postgres_sessions, test_account.id) == (30, 10)


class _AbortImport(Exception):
    """Simulate a failure after flushing the first batch but before commit."""


async def _run_blocked_imports(
    postgres_sessions, session, workspace_id, user_id, account_id, statements, first, second,
    *, fail_first=False,
):
    first_before_commit = asyncio.Event()
    second_connected = asyncio.Event()
    release_first = asyncio.Event()
    backend_pids = {}

    async def run_import(filename):
        async with postgres_sessions() as writer:
            backend_pids[filename] = await writer.scalar(select(func.pg_backend_pid()))
            if filename == second:
                second_connected.set()

            async def hold_before_commit(log_id):
                await writer.flush()
                if fail_first:
                    staged = await writer.scalars(
                        select(Transaction.description).where(Transaction.import_id == log_id)
                    )
                    assert Counter(staged) == Counter(row.description for row in statements[first])
                first_before_commit.set()
                await release_first.wait()
                if fail_first:
                    raise _AbortImport

            return await import_service.import_transactions(
                writer, workspace_id, user_id, account_id, statements[filename], "import",
                filename=filename, detected_format="csv", detect_duplicates=True,
                before_commit=hold_before_commit if filename == first else None,
            )

    async def run_first():
        if fail_first:
            with pytest.raises(_AbortImport):
                await run_import(first)
            return None
        return await run_import(first)

    stage = "waiting for the first import to reach before_commit"
    try:
        async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
            first_import = tasks.create_task(run_first())
            before_commit_reached = tasks.create_task(first_before_commit.wait())
            await asyncio.wait((first_import, before_commit_reached), return_when=asyncio.FIRST_COMPLETED)
            assert first_before_commit.is_set(), "The first import finished without reaching before_commit"

            stage = "waiting for the second import to connect"
            second_import = tasks.create_task(run_import(second))
            await second_connected.wait()

            stage = "waiting for PostgreSQL to report the blocking session"
            while True:
                blockers = await session.scalar(select(func.pg_blocking_pids(backend_pids[second])))
                if blockers and backend_pids[first] in blockers:
                    break
                assert not second_import.done(), "The second import finished without waiting for the first"
                await asyncio.sleep(0.02)

            stage = "waiting for both imports to finish"
            release_first.set()
    except TimeoutError:
        pytest.fail(f"Concurrent imports timed out while {stage}", pytrace=False)

    return first_import.result(), second_import.result()


async def _read_imports(postgres_sessions, workspace_id, account_id):
    async with postgres_sessions() as reader:
        ledger = (await reader.execute(
            select(Transaction.description, Transaction.date, Transaction.amount, Transaction.import_id)
            .where(Transaction.workspace_id == workspace_id, Transaction.account_id == account_id)
        )).all()
        logs = (await reader.execute(
            select(ImportLog.filename, ImportLog.transaction_count, ImportLog.id)
            .where(ImportLog.workspace_id == workspace_id, ImportLog.account_id == account_id)
            .order_by(ImportLog.filename)
        )).all()

    return Counter(map(tuple, ledger)), logs


@pytest.mark.asyncio
@pytest.mark.parametrize("connected", [True, False], ids=["connected", "manual"])
@pytest.mark.parametrize(("first", "second"), [("ab.csv", "bc.csv"), ("bc.csv", "ab.csv")])
async def test_overlapping_imports_keep_one_copy_of_each_row(
    postgres_sessions, session, test_user, test_workspace, test_account, connected, first, second,
):
    """A blocked import must see the rows committed by the import it waited for."""
    workspace_id, user_id, account_id = test_workspace.id, test_user.id, test_account.id
    if not connected:
        test_account.connection_id = None
        test_account.external_id = None
        await session.commit()

    row_a, row_b, row_c = _batch("overlap")
    statements = {"ab.csv": [row_a, row_b], "bc.csv": [row_b, row_c]}
    first_result, second_result = await _run_blocked_imports(
        postgres_sessions, session, workspace_id, user_id, account_id, statements, first, second,
    )
    assert first_result is not None
    first_imported, first_skipped, first_excluded, first_log_id = first_result
    second_imported, second_skipped, second_excluded, second_log_id = second_result
    assert (first_imported, first_skipped, first_excluded) == (2, 0, 0)
    assert (second_imported, second_skipped, second_excluded) == (1, 1, 0)
    log_ids = {first: first_log_id, second: second_log_id}

    ledger, logs = await _read_imports(postgres_sessions, workspace_id, account_id)
    assert ledger == Counter([
        (row_a.description, row_a.date, row_a.amount, log_ids["ab.csv"]),
        (row_b.description, row_b.date, row_b.amount, first_log_id),
        (row_c.description, row_c.date, row_c.amount, log_ids["bc.csv"]),
    ])
    assert logs == sorted([
        (first, first_imported, first_log_id),
        (second, second_imported, second_log_id),
    ])


@pytest.mark.asyncio
async def test_waiting_import_keeps_shared_row_after_first_import_rolls_back(
    postgres_sessions, session, test_user, test_workspace, test_account, recurring_detection_queue,
):
    """A failed A+B leaves no trace, and the waiting B+C must still import B."""
    workspace_id, account_id = test_workspace.id, test_account.id
    row_a, row_b, row_c = _batch("rollback")
    statements = {"ab.csv": [row_a, row_b], "bc.csv": [row_b, row_c]}

    _, result = await _run_blocked_imports(
        postgres_sessions, session, workspace_id, test_user.id, account_id, statements,
        "ab.csv", "bc.csv", fail_first=True,
    )

    imported, skipped, excluded, log_id = result
    assert (imported, skipped, excluded) == (2, 0, 0)
    ledger, logs = await _read_imports(postgres_sessions, workspace_id, account_id)
    assert logs == [("bc.csv", 2, log_id)]
    recurring_detection_queue.assert_called_once_with(
        str(workspace_id), [str(account_id)], "import", str(log_id),
    )
    assert ledger == Counter([
        (row_b.description, row_b.date, row_b.amount, log_id),
        (row_c.description, row_c.date, row_c.amount, log_id),
    ])
