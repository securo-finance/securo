"""Routines: work an agent does on its own, on a schedule (ADR 0070)."""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import select

import mcp_server.tools  # noqa: F401
from app.agents.models.conversation import Conversation
from app.agents.models.routine import AgentRoutine, AgentRoutineRun
from app.agents.runtime import executor as executor_module
from app.agents.services import conversation_service, routine_schedule, routine_service
from app.agents.services.routine_schedule import ScheduleError
from app.models.notification import Notification

UTC = timezone.utc
SP = "America/Sao_Paulo"


# --- the schedule ---------------------------------------------------------------


@pytest.mark.parametrize(
    "rule, message",
    [
        ({}, "How often"),
        ({"frequency": "daily"}, "HH:MM"),
        ({"frequency": "daily", "time": "25:00"}, "HH:MM"),
        ({"frequency": "hourly", "every": 0}, "Every 1 to 24"),
        ({"frequency": "hourly", "every": 48}, "Every 1 to 24"),
        ({"frequency": "weekly", "time": "08:00", "weekdays": []}, "weekday"),
        ({"frequency": "weekly", "time": "08:00", "weekdays": [7]}, "weekday"),
        ({"frequency": "weekly", "time": "08:00", "weekdays": ["friyay"]}, "weekday"),
        ({"frequency": "monthly", "time": "08:00", "day": 32}, "day of the month"),
        ({"frequency": "once", "at": "2020-01-01T08:00"}, "passed"),
    ],
)
def test_a_bad_schedule_is_refused_plainly(rule, message):
    with pytest.raises(ScheduleError, match=message):
        routine_schedule.normalize(rule, tz=SP)


def test_a_schedule_keeps_only_what_its_frequency_uses():
    rule = routine_schedule.normalize({"frequency": "daily", "time": "08:00", "weekdays": [1], "day": 3}, tz=SP)
    assert rule == {"frequency": "daily", "time": "08:00"}


def test_next_runs_in_the_workspace_timezone():
    after = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)  # 09:00 in São Paulo
    daily = routine_schedule.next_run({"frequency": "daily", "time": "08:00"}, tz=SP, after=after)
    assert daily == datetime(2026, 12, 5, 11, 0, tzinfo=UTC)  # tomorrow 08:00 local
    later_today = routine_schedule.next_run({"frequency": "daily", "time": "18:30"}, tz=SP, after=after)
    assert later_today == datetime(2026, 12, 4, 21, 30, tzinfo=UTC)


def test_weekly_monthly_and_hourly():
    after = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)  # a Friday
    weekly = routine_schedule.next_run({"frequency": "weekly", "weekdays": [0], "time": "08:00"}, tz=SP, after=after)
    assert weekly is not None and weekly.astimezone(routine_schedule.ZoneInfo(SP)).weekday() == 0
    # Day 31 in a month that has 30 runs on its last day.
    nov = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    monthly = routine_schedule.next_run({"frequency": "monthly", "day": 31, "time": "09:00"}, tz=SP, after=nov)
    assert monthly is not None and monthly.astimezone(routine_schedule.ZoneInfo(SP)).day == 30
    hourly = routine_schedule.next_run({"frequency": "hourly", "every": 6}, tz=SP, after=after)
    assert hourly == datetime(2026, 12, 4, 15, 0, tzinfo=UTC)  # 12:00 local


def test_a_one_off_runs_once():
    rule = {"frequency": "once", "at": "2026-12-24T09:00"}
    before = datetime(2026, 12, 1, tzinfo=UTC)
    assert routine_schedule.next_run(rule, tz=SP, after=before) == datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    assert routine_schedule.next_run(rule, tz=SP, after=datetime(2026, 12, 25, tzinfo=UTC)) is None


# --- the API --------------------------------------------------------------------


DAILY = {"frequency": "daily", "time": "08:00"}


async def _create(client, headers, agent_id, **over) -> dict:
    body = {"agent_id": str(agent_id), "name": "Morning check", "instructions": "Look for uncategorized transactions.",
            "schedule": DAILY, **over}
    r = await client.post("/api/agents/routines", json=body, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


async def test_a_routine_is_set_up_listed_changed_and_removed(client, auth_headers, test_agent):
    created = await _create(client, auth_headers, test_agent.id)
    assert created["active"] and created["next_run_at"] and created["mine"] and created["can_manage"]
    assert created["notify"] == "new"

    listed = (await client.get(f"/api/agents/routines?agent_id={test_agent.id}", headers=auth_headers)).json()
    assert [r["id"] for r in listed] == [created["id"]]

    r = await client.patch(f"/api/agents/routines/{created['id']}",
                           json={"active": False, "notify": "always"}, headers=auth_headers)
    assert r.status_code == 200 and r.json()["active"] is False and r.json()["notify"] == "always"
    assert (await client.delete(f"/api/agents/routines/{created['id']}", headers=auth_headers)).status_code == 204
    assert (await client.get("/api/agents/routines", headers=auth_headers)).json() == []


async def test_a_bad_schedule_or_agent_is_a_422(client, auth_headers, test_agent):
    body: dict[str, Any] = {"agent_id": str(test_agent.id), "name": "x", "instructions": "y",
                            "schedule": {"frequency": "hourly", "every": 0}}
    r = await client.post("/api/agents/routines", json=body, headers=auth_headers)
    assert r.status_code == 422 and "Every 1 to 24" in r.json()["detail"]
    body["schedule"], body["agent_id"] = DAILY, str(uuid.uuid4())
    assert (await client.post("/api/agents/routines", json=body, headers=auth_headers)).status_code == 422


async def test_an_agent_runs_at_most_twenty(client, auth_headers, test_agent, monkeypatch):
    monkeypatch.setattr(routine_service, "MAX_ACTIVE_PER_AGENT", 2)
    await _create(client, auth_headers, test_agent.id)
    await _create(client, auth_headers, test_agent.id)
    body = {"agent_id": str(test_agent.id), "name": "third", "instructions": "y", "schedule": DAILY}
    r = await client.post("/api/agents/routines", json=body, headers=auth_headers)
    assert r.status_code == 422 and "at most 2" in r.json()["detail"]


async def test_a_viewer_only_looks(client, auth_headers, viewer_auth_headers, test_agent):
    created = await _create(client, auth_headers, test_agent.id)
    listed = (await client.get("/api/agents/routines", headers=viewer_auth_headers)).json()
    assert listed[0]["can_manage"] is False and listed[0]["mine"] is False
    body = {"agent_id": str(test_agent.id), "name": "x", "instructions": "y", "schedule": DAILY}
    assert (await client.post("/api/agents/routines", json=body, headers=viewer_auth_headers)).status_code == 403
    r = await client.patch(f"/api/agents/routines/{created['id']}", json={"active": False}, headers=viewer_auth_headers)
    assert r.status_code == 403


async def test_running_now_hands_one_run_off_and_refuses_a_second(client, auth_headers, test_agent, monkeypatch):
    from app.agents.api import routines as api

    sent: list[str] = []
    monkeypatch.setattr(api, "dispatch", lambda ws, run: sent.append(str(run)))
    created = await _create(client, auth_headers, test_agent.id)
    r = await client.post(f"/api/agents/routines/{created['id']}/run", headers=auth_headers)
    assert r.status_code == 202 and r.json()["trigger"] == "manual" and sent == [r.json()["id"]]
    again = await client.post(f"/api/agents/routines/{created['id']}/run", headers=auth_headers)
    assert again.status_code == 409
    runs = (await client.get(f"/api/agents/routines/{created['id']}/runs", headers=auth_headers)).json()
    assert [x["status"] for x in runs] == ["queued"]


# --- scheduling -----------------------------------------------------------------


async def _routine(session, test_workspace, test_user, test_agent, **over) -> AgentRoutine:
    fields = {"name": "Morning check", "instructions": "Look for news.", "schedule": DAILY,
              "next_run_at": datetime.now(UTC) - timedelta(minutes=1), **over}
    routine = AgentRoutine(workspace_id=test_workspace.id, agent_id=test_agent.id, user_id=test_user.id, **fields)
    session.add(routine)
    await session.commit()
    return routine


async def test_a_due_routine_gets_one_run_and_moves_on(session, test_workspace, test_user, test_agent):
    routine = await _routine(session, test_workspace, test_user, test_agent)
    first = await routine_service.fire_due(session)
    assert len(first) == 1
    await session.refresh(routine)
    assert routine.next_run_at is not None
    assert routine_service._aware(routine.next_run_at) > datetime.now(UTC)
    # Asked again right away: nothing more is due.
    assert await routine_service.fire_due(session) == []


async def test_days_missed_while_down_run_once(session, test_workspace, test_user, test_agent):
    routine = await _routine(session, test_workspace, test_user, test_agent)
    routine.next_run_at = datetime.now(UTC) - timedelta(days=5)
    await session.commit()
    assert len(await routine_service.fire_due(session)) == 1
    assert await routine_service.fire_due(session) == []


async def test_one_run_at_a_time_and_a_lost_one_lets_go(session, test_workspace, test_user, test_agent):
    routine = await _routine(session, test_workspace, test_user, test_agent, schedule={"frequency": "hourly", "every": 1})
    (run_id,) = await routine_service.fire_due(session)
    run = await session.get(AgentRoutineRun, run_id)
    run.status, run.started_at = "running", datetime.now(UTC)
    routine.next_run_at = datetime.now(UTC) - timedelta(minutes=1)
    await session.commit()
    assert await routine_service.fire_due(session) == []  # still running
    run.started_at = datetime.now(UTC) - timedelta(hours=1)  # lost its worker
    routine.next_run_at = datetime.now(UTC) - timedelta(minutes=1)
    await session.commit()
    assert len(await routine_service.fire_due(session)) == 1
    await session.refresh(run)
    assert run.status == "failed" and run.error == "stopped responding"


async def test_a_one_off_switches_itself_off_after_running(session, test_workspace, test_user, test_agent):
    routine = await _routine(session, test_workspace, test_user, test_agent,
                             schedule={"frequency": "once", "at": "2026-01-01T08:00"})
    assert len(await routine_service.fire_due(session)) == 1
    await session.refresh(routine)
    assert routine.active is False and routine.next_run_at is None


# --- running --------------------------------------------------------------------


def _agent_answers(monkeypatch, answer: str | None = None, *, error: str | None = None):
    """Replace the executor: it writes `answer` as the agent and ends."""
    seen: dict[str, Any] = {}

    async def run(self, *, session, agent, user_id, conversation_id, user_message, extra_system=None, **kwargs):
        seen.update(user_message=user_message, extra_system=extra_system, user_id=user_id)
        await conversation_service.append_message(session, conversation_id=conversation_id, role="user", content=user_message)
        if error:
            yield executor_module.ExecutorEvent(type="error", error_code="x", error_message=error)
            return
        await conversation_service.append_message(
            session, conversation_id=conversation_id, role="assistant", content="Let me look."
        )
        await conversation_service.append_message(session, conversation_id=conversation_id, role="assistant", content=answer)
        yield executor_module.ExecutorEvent(type="done", finish_reason="stop")

    async def no_instance(session, agent):
        return False

    monkeypatch.setattr(executor_module.AgentExecutor, "run", run)
    monkeypatch.setattr(executor_module, "uses_instance_connection", no_instance)
    return seen


async def _claimed(session, routine) -> uuid.UUID:
    run = await routine_service.claim(session, routine, slot=datetime.now(UTC))
    await session.commit()
    assert run is not None
    return run.id


async def test_a_run_with_news_reports_and_notifies_its_creator(session, test_workspace, test_user, test_agent, monkeypatch):
    seen = _agent_answers(monkeypatch, "# Two subscriptions went up\nNetflix and Spotify cost more this month.")
    routine = await _routine(session, test_workspace, test_user, test_agent)
    run = await routine_service.execute(session, await _claimed(session, routine))
    assert run.status == "reported"
    assert run.report_title == "Two subscriptions went up"
    assert run.report == "Netflix and Spotify cost more this month."
    assert "This is a routine run" in seen["extra_system"] and "NOTHING_NEW" in seen["extra_system"]
    assert seen["user_id"] == test_user.id
    note = await session.scalar(select(Notification).where(Notification.kind == "agent_routine"))
    assert note is not None and note.user_id == test_user.id
    assert note.data["title"] == "Two subscriptions went up" and note.data["run_id"] == str(run.id)
    # The run's conversation stays out of the chat list.
    listed = await conversation_service.list_conversations(session, test_workspace.id)
    assert run.conversation_id not in {c.id for c in listed}


async def test_nothing_new_is_silent_and_tells_no_one(session, test_workspace, test_user, test_agent, monkeypatch):
    _agent_answers(monkeypatch, "NOTHING_NEW")
    routine = await _routine(session, test_workspace, test_user, test_agent)
    run = await routine_service.execute(session, await _claimed(session, routine))
    assert run.status == "silent" and run.report is None
    assert await session.scalar(select(Notification).where(Notification.kind == "agent_routine")) is None


async def test_the_next_run_reads_what_was_reported(session, test_workspace, test_user, test_agent, monkeypatch):
    _agent_answers(monkeypatch, "# Rent is due\nPay it by Friday.")
    routine = await _routine(session, test_workspace, test_user, test_agent)
    await routine_service.execute(session, await _claimed(session, routine))
    seen = _agent_answers(monkeypatch, "NOTHING_NEW")
    await routine_service.execute(session, await _claimed(session, routine))
    assert "Rent is due" in seen["extra_system"] and "Pay it by Friday." in seen["extra_system"]


async def test_failures_in_a_row_pause_the_routine(session, test_workspace, test_user, test_agent, monkeypatch):
    _agent_answers(monkeypatch, error="the model refused")
    routine = await _routine(session, test_workspace, test_user, test_agent)
    for _ in range(routine_service.FAILURE_LIMIT):
        run = await routine_service.execute(session, await _claimed(session, routine))
        assert run.status == "failed" and run.error == "the model refused"
    await session.refresh(routine)
    assert routine.active is False and routine.paused_reason == "failing"


async def test_a_run_stops_when_its_creator_left(session, test_workspace, test_agent, monkeypatch):
    from app.models.user import User

    gone = User(id=uuid.uuid4(), email="gone@example.com", hashed_password="x", is_active=True, is_superuser=False, is_verified=True)
    session.add(gone)
    await session.commit()
    _agent_answers(monkeypatch, "# Hi\nHello")
    routine = await _routine(session, test_workspace, gone, test_agent)
    run = await routine_service.execute(session, await _claimed(session, routine))
    assert run.status == "failed"
    await session.refresh(routine)
    assert routine.active is False and routine.paused_reason == "creator_left"


async def test_asking_about_a_report_makes_it_an_ordinary_conversation(
    client, auth_headers, session, test_workspace, test_user, test_agent, monkeypatch,
):
    _agent_answers(monkeypatch, "# Found something\nDetails.")
    routine = await _routine(session, test_workspace, test_user, test_agent)
    run = await routine_service.execute(session, await _claimed(session, routine))
    r = await client.get(f"/api/agents/routines/runs/{run.id}", headers=auth_headers)
    assert r.status_code == 200 and r.json()["report"] == "Details." and r.json()["conversation_id"]

    from app.agents.runtime import runs as runs_module

    async def started(**kwargs):
        return "run-1"

    async def follow(run_id, after=None):
        if False:
            yield ("0-0", {})

    monkeypatch.setattr(runs_module, "start_run", started)
    monkeypatch.setattr(runs_module, "follow", follow)
    await client.post(f"/api/agents/{test_agent.id}/chat",
                      json={"content": "Tell me more", "conversation_id": str(run.conversation_id)}, headers=auth_headers)
    conversation_id = run.conversation_id
    session.expire_all()
    conv = await session.get(Conversation, conversation_id)
    assert conv is not None and conv.channel == "web"


# --- the agent proposes one ------------------------------------------------------


async def test_the_agent_proposes_a_routine_with_its_first_run(session, test_user, test_agent, test_workspace):
    from mcp_server.auth import CallContext
    from mcp_server.registry import REGISTRY

    handler = REGISTRY["propose_create_routine"].handler
    ctx = CallContext(user_id=test_user.id, workspace_id=test_workspace.id, agent_id=test_agent.id)
    r = await handler(session=session, ctx=ctx, name="Weekly budgets",
                      instructions="Check budgets above 80%.",
                      schedule={"frequency": "weekly", "weekdays": [0], "time": "09:00"})
    assert r["kind"] == "create_routine"
    assert r["proposed"]["schedule"] == {"frequency": "weekly", "time": "09:00", "weekdays": [0]}
    assert r["proposed"]["agent_id"] == str(test_agent.id) and r["proposed"]["first_run"]
    # A proposal: nothing is created until the person applies it.
    assert (await session.scalars(select(AgentRoutine))).all() == []

    bad = await handler(session=session, ctx=ctx, name="x", instructions="y", schedule={"frequency": "daily"})
    assert "HH:MM" in bad["error"] and "It is now" in bad["error"]


# --- the worker -----------------------------------------------------------------


async def test_the_worker_runs_a_claimed_run_bound_to_its_workspace(session, test_workspace, test_user, test_agent, monkeypatch):
    """The Celery task's own path: open a session, bind it, execute."""
    from app.agents.tasks import routines as tasks
    from tests.conftest import TestSessionLocal

    class _Engine:
        async def dispose(self):
            return None

    monkeypatch.setattr(tasks, "_engine_and_maker", lambda: (_Engine(), TestSessionLocal))
    bound: list[tuple] = []

    async def bind(sess, workspace_id, user_id=None):
        bound.append((workspace_id, user_id))

    monkeypatch.setattr(tasks, "bind_workspace", bind)
    _agent_answers(monkeypatch, "# Found it\nDetails.")
    routine = await _routine(session, test_workspace, test_user, test_agent)
    run_id = await _claimed(session, routine)
    assert await tasks._run(str(test_workspace.id), str(run_id)) == "reported"
    assert bound == [(test_workspace.id, test_user.id)]
    # A run already handled is not run twice.
    assert await tasks._run(str(test_workspace.id), str(run_id)) == "skipped"



# --- review hardening ----------------------------------------------------------


def test_a_one_off_keeps_the_minute_it_was_checked_at():
    now = datetime(2026, 12, 4, 12, 0, 10, tzinfo=UTC)
    with pytest.raises(ScheduleError, match="passed"):
        routine_schedule.normalize({"frequency": "once", "at": "2026-12-04T12:00:45+00:00"}, tz="UTC", now=now)
    rule = routine_schedule.normalize({"frequency": "once", "at": "2026-12-04T12:01:30+00:00"}, tz="UTC", now=now)
    assert routine_schedule.next_run(rule, tz="UTC", after=now) == datetime(2026, 12, 4, 12, 1, tzinfo=UTC)


async def test_a_run_starts_once_however_many_deliveries(session, test_workspace, test_user, test_agent, monkeypatch):
    _agent_answers(monkeypatch, "# Hi\nThere")
    routine = await _routine(session, test_workspace, test_user, test_agent)
    run_id = await _claimed(session, routine)
    await routine_service.execute(session, run_id)
    with pytest.raises(routine_service.RoutineError):
        await routine_service.execute(session, run_id)


async def test_runs_that_stopped_responding_count_toward_the_pause(session, test_workspace, test_user, test_agent):
    routine = await _routine(session, test_workspace, test_user, test_agent)
    for _ in range(routine_service.FAILURE_LIMIT):
        run = AgentRoutineRun(workspace_id=test_workspace.id, routine_id=routine.id, scheduled_for=datetime.now(UTC) - timedelta(hours=_ + 1),
                              status="running", started_at=datetime.now(UTC) - timedelta(hours=2), data={})
        session.add(run)
        await session.commit()
        await routine_service.mark_stale(session)
    await session.refresh(routine)
    assert routine.failures_in_row == routine_service.FAILURE_LIMIT
    assert routine.active is False and routine.paused_reason == "failing"


async def test_a_run_never_calls_the_model_while_its_workspace_is_held(session, test_workspace, test_user, test_agent, monkeypatch):
    seen = _agent_answers(monkeypatch, "# Hi\nThere")
    monkeypatch.setattr("app.services.workspace_status_service.write_hold", lambda workspace, user=None: "held")
    routine = await _routine(session, test_workspace, test_user, test_agent)
    run = await routine_service.execute(session, await _claimed(session, routine))
    assert run.status == "failed" and run.error == "held"
    assert "user_message" not in seen  # the model was never asked


async def test_an_outside_client_is_told_a_routine_needs_a_securo_agent(session, test_user, test_workspace):
    from mcp_server.auth import CallContext
    from mcp_server.registry import REGISTRY

    handler = REGISTRY["propose_create_routine"].handler
    ctx = CallContext(user_id=test_user.id, workspace_id=test_workspace.id, external=True, role="owner")
    r = await handler(session=session, ctx=ctx, name="x", instructions="y",
                      schedule={"frequency": "daily", "time": "08:00"}, apply=True)
    assert "Routines tab" in r["error"] and not r.get("applied")


async def test_the_real_executor_hands_the_routine_context_to_the_model(session, test_user, test_agent, test_conversation):
    from unittest.mock import patch

    from app.agents.providers.base import ChatChunk
    from app.agents.runtime.executor import AgentExecutor
    from tests.test_agents_executor import _FakeMCP, _ScriptedProvider

    provider = _ScriptedProvider([[ChatChunk(type="text_delta", text="ok"), ChatChunk(type="finish", finish_reason="stop")]])
    with patch("app.agents.runtime.executor._provider_for", return_value=provider):
        async for _ in AgentExecutor(mcp=_FakeMCP(tools=[])).run(
            session=session, agent=test_agent, user_id=test_user.id, conversation_id=test_conversation.id,
            user_message="Look for news.", extra_system="## This is a routine run\nYour report of yesterday: Rent is due",
        ):
            pass
    systems = [m.content for m in provider.requests[0] if m.role == "system"]
    assert any("Your report of yesterday: Rent is due" in (c or "") for c in systems)



async def test_a_run_whose_agent_raises_still_ends_failed(session, test_workspace, test_user, test_agent, monkeypatch):
    async def boom(self, **kwargs):
        raise RuntimeError("the provider exploded")
        yield  # pragma: no cover

    async def no_instance(session, agent):
        return False

    monkeypatch.setattr(executor_module.AgentExecutor, "run", boom)
    monkeypatch.setattr(executor_module, "uses_instance_connection", no_instance)
    routine = await _routine(session, test_workspace, test_user, test_agent)
    run = await routine_service.execute(session, await _claimed(session, routine))
    assert run.status == "failed"
    await session.refresh(routine)
    assert routine.failures_in_row == 1


async def test_a_routine_report_never_breaks_the_group_check(session, test_workspace, test_user, test_agent, monkeypatch):
    from app.services import notification_service

    _agent_answers(monkeypatch, "# Found it\nDetails.")
    routine = await _routine(session, test_workspace, test_user, test_agent)
    await routine_service.execute(session, await _claimed(session, routine))
    # The group check reads only group notifications: a report has none of their fields.
    from app.models.workspace import Workspace

    workspace = await session.get(Workspace, test_workspace.id)
    await notification_service._check_group_events(session, workspace)



def test_a_one_off_at_a_clock_change_is_refused():
    now = datetime(2027, 11, 1, tzinfo=UTC)
    # 01:30 happens twice in New York on 2027-11-07; 02:30 never on 2027-03-14.
    for at in ("2027-11-07T01:30:45-05:00", "2027-11-07T01:30"):
        with pytest.raises(ScheduleError, match="clocks change"):
            routine_schedule.normalize({"frequency": "once", "at": at}, tz="America/New_York", now=now)
    with pytest.raises(ScheduleError, match="clocks change"):
        routine_schedule.normalize({"frequency": "once", "at": "2027-03-14T02:30"}, tz="America/New_York",
                                   now=datetime(2027, 3, 1, tzinfo=UTC))


async def test_the_failure_that_pauses_a_routine_leaves_no_run_in_its_place(session, test_workspace, test_user, test_agent):
    routine = await _routine(session, test_workspace, test_user, test_agent, failures_in_row=routine_service.FAILURE_LIMIT - 1)
    lost = AgentRoutineRun(workspace_id=test_workspace.id, routine_id=routine.id,
                           scheduled_for=datetime.now(UTC) - timedelta(hours=3), status="queued", data={},
                           created_at=datetime.now(UTC) - timedelta(hours=2))
    session.add(lost)
    await session.commit()
    assert await routine_service.fire_due(session) == []
    await session.refresh(routine)
    assert routine.active is False and routine.paused_reason == "failing"
    runs = (await session.scalars(select(AgentRoutineRun).where(AgentRoutineRun.routine_id == routine.id))).all()
    assert [r.status for r in runs] == ["failed"]



async def test_a_one_off_still_runs_after_a_lost_manual_run(session, test_workspace, test_user, test_agent):
    routine = await _routine(session, test_workspace, test_user, test_agent,
                             schedule={"frequency": "once", "at": "2026-01-01T08:00"})
    lost = AgentRoutineRun(workspace_id=test_workspace.id, routine_id=routine.id, trigger="manual",
                           scheduled_for=datetime.now(UTC) - timedelta(hours=3), status="queued", data={},
                           created_at=datetime.now(UTC) - timedelta(hours=2))
    session.add(lost)
    await session.commit()
    assert len(await routine_service.fire_due(session)) == 1  # the one-off's own run
    await session.refresh(routine)
    assert routine.failures_in_row == 1 and routine.paused_reason is None



# --- managing routines from the chat ----------------------------------------------


async def test_the_agent_lists_routines_and_reads_their_reports(session, test_workspace, test_user, test_agent, monkeypatch):
    from mcp_server.auth import CallContext
    from mcp_server.registry import REGISTRY

    _agent_answers(monkeypatch, "# Rent is due\nPay it by Friday.")
    routine = await _routine(session, test_workspace, test_user, test_agent)
    run = await routine_service.execute(session, await _claimed(session, routine))
    ctx = CallContext(user_id=test_user.id, workspace_id=test_workspace.id, agent_id=test_agent.id)
    listed = await REGISTRY["list_routines"].handler(session=session, ctx=ctx)
    assert listed["total"] == 1
    item = listed["items"][0]
    assert item["name"] == "Morning check" and item["last_run"]["report_title"] == "Rent is due"
    one = await REGISTRY["read_routine_report"].handler(session=session, ctx=ctx, run_id=str(run.id))
    assert one["report"] == "Pay it by Friday."
    latest = await REGISTRY["read_routine_report"].handler(session=session, ctx=ctx, routine_id=str(routine.id))
    assert [r["title"] for r in latest["reports"]] == ["Rent is due"]


async def test_the_agent_proposes_changing_and_removing_a_routine(session, test_workspace, test_user, test_agent):
    from mcp_server.auth import CallContext
    from mcp_server.registry import REGISTRY

    routine = await _routine(session, test_workspace, test_user, test_agent)
    ctx = CallContext(user_id=test_user.id, workspace_id=test_workspace.id, agent_id=test_agent.id)
    change = await REGISTRY["propose_update_routine"].handler(
        session=session, ctx=ctx, routine_id=str(routine.id), active=False,
        schedule={"frequency": "weekly", "weekdays": [4], "time": "18:00"},
    )
    assert change["kind"] == "update_routine" and change["target"]["name"] == "Morning check"
    assert change["changes"] == {"active": False, "schedule": {"frequency": "weekly", "time": "18:00", "weekdays": [4]}}
    gone = await REGISTRY["propose_delete_routine"].handler(session=session, ctx=ctx, routine_id=str(routine.id))
    assert gone["kind"] == "delete_routine"
    # Proposals: nothing changed until the person applies them.
    await session.refresh(routine)
    assert routine.active is True and routine.schedule == DAILY
    bad = await REGISTRY["propose_update_routine"].handler(session=session, ctx=ctx, routine_id=str(uuid.uuid4()), active=False)
    assert "list_routines" in bad["error"]



def test_weekdays_by_name_mean_what_they_say():
    rule = routine_schedule.normalize({"frequency": "weekly", "weekdays": ["fri"], "time": "18:00"}, tz=SP)
    assert rule["weekdays"] == [4]  # Friday
    rule = routine_schedule.normalize({"frequency": "weekly", "weekdays": ["Monday", "wed", 4], "time": "08:00"}, tz=SP)
    assert rule["weekdays"] == [0, 2, 4]



@pytest.mark.parametrize(
    "answer, title, body",
    [
        ("# Rent is due\nPay it by Friday.", "Rent is due", "Pay it by Friday."),
        ("Found several uncategorized transactions. Here are some of them:\n- Bazar 166,05", None,
         "Found several uncategorized transactions. Here are some of them:\n- Bazar 166,05"),
        ("All good, nothing to report today.", None, "All good, nothing to report today."),
        ("NOTHING_NEW", None, None),
    ],
)
def test_a_report_gets_a_title_only_when_its_first_line_is_one(answer, title, body):
    assert routine_service._report(answer) == (title, body)



async def test_a_failed_run_says_why_as_a_code(client, session, test_workspace, test_user, test_agent, auth_headers, monkeypatch):
    routine = await _routine(session, test_workspace, test_user, test_agent)
    run = await _claimed(session, routine)

    async def slow(*a, **k):
        raise asyncio.TimeoutError
        yield  # pragma: no cover

    monkeypatch.setattr(executor_module.AgentExecutor, "run", slow)
    await routine_service.execute(session, run)
    resp = await client.get(f"/api/agents/routines/{routine.id}/runs", headers=auth_headers)
    last = resp.json()[0]
    assert last["status"] == "failed" and last["reason"] == "timeout" and last["error"] == "took too long"



async def test_older_reports_stay_readable_behind_silent_runs(session, test_workspace, test_user, test_agent):
    from mcp_server.auth import CallContext
    from mcp_server.registry import REGISTRY

    routine = await _routine(session, test_workspace, test_user, test_agent)
    now = datetime.now(UTC)
    session.add(AgentRoutineRun(workspace_id=test_workspace.id, routine_id=routine.id, scheduled_for=now - timedelta(days=60),
                                status="reported", report_title="Old news", report="Still here.", data={}, created_at=now - timedelta(days=60)))
    for i in range(35):
        session.add(AgentRoutineRun(workspace_id=test_workspace.id, routine_id=routine.id, scheduled_for=now - timedelta(days=i),
                                    status="silent", data={}, created_at=now - timedelta(days=i)))
    await session.commit()
    ctx = CallContext(user_id=test_user.id, workspace_id=test_workspace.id, agent_id=test_agent.id)
    got = await REGISTRY["read_routine_report"].handler(session=session, ctx=ctx, routine_id=str(routine.id))
    assert [r["title"] for r in got["reports"]] == ["Old news"]


async def test_a_bell_that_cannot_ring_keeps_the_report(session, test_workspace, test_user, test_agent, monkeypatch):
    from app.services import notification_service

    _agent_answers(monkeypatch, "# Rent is due\nPay it by Friday.")

    async def broken(*a, **k):
        raise RuntimeError("notifications down")

    monkeypatch.setattr(notification_service, "routine_reported", broken)
    routine = await _routine(session, test_workspace, test_user, test_agent)
    run = await routine_service.execute(session, await _claimed(session, routine))
    assert run.status == "reported" and run.report_title == "Rent is due"



async def test_a_one_off_always_reports_unless_told_otherwise(session, test_workspace, test_user, test_agent):
    at = (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%dT10:00")
    reminder = await routine_service.create(
        session, test_workspace.id, test_user.id, agent_id=test_agent.id, name="Pay rent",
        instructions="Remind me to pay the rent.", schedule={"frequency": "once", "at": at},
    )
    assert reminder.notify == "always"
    daily = await _routine(session, test_workspace, test_user, test_agent)
    assert daily.notify == "new"


async def test_the_agent_proposes_running_a_routine_now(session, test_workspace, test_user, test_agent, monkeypatch):
    from mcp_server.auth import CallContext
    from mcp_server.registry import REGISTRY

    routine = await _routine(session, test_workspace, test_user, test_agent)
    ctx = CallContext(user_id=test_user.id, workspace_id=test_workspace.id, agent_id=test_agent.id)
    preview = await REGISTRY["propose_run_routine"].handler(session=session, ctx=ctx, routine_id=str(routine.id))
    assert preview["kind"] == "run_routine" and preview["target"]["name"] == "Morning check"
    assert preview["apply_endpoint"].endswith(f"/{routine.id}/run")
    # A proposal: nothing ran.
    assert await routine_service.runs_of(session, routine) == []
