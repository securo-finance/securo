"""The manual-maintenance endpoints (ADR 0096).

On a manual profile these buttons are the only runs, so each one is
scoped to the workspace the request was authorized to write to and a
viewer is refused before any service runs.
"""
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.mark.asyncio
async def test_apply_growth_rules_runs_for_the_current_workspace(
    client, auth_headers, test_workspace, monkeypatch
):
    ran = AsyncMock(return_value=3)
    monkeypatch.setattr("app.services.asset_service.apply_growth_rules", ran)

    response = await client.post("/api/assets/apply-growth-rules", headers=auth_headers)

    assert response.status_code == 200, response.text
    assert response.json() == {"created": 3}
    assert ran.await_args is not None
    assert ran.await_args.args[1] == test_workspace.id


@pytest.mark.asyncio
async def test_apply_growth_rules_refuses_a_viewer(client, viewer_auth_headers, monkeypatch):
    ran = AsyncMock(return_value=0)
    monkeypatch.setattr("app.services.asset_service.apply_growth_rules", ran)

    response = await client.post("/api/assets/apply-growth-rules", headers=viewer_auth_headers)

    assert response.status_code == 403
    ran.assert_not_awaited()


@pytest.mark.asyncio
async def test_detect_recurring_runs_a_manual_detection(client, auth_headers, test_workspace, monkeypatch):
    run = SimpleNamespace(ran=True, skipped=None, created_ids=[uuid.uuid4(), uuid.uuid4()])
    detect = AsyncMock(return_value=run)
    monkeypatch.setattr(
        "app.services.recurring_detection_service.detect_and_create_recurring", detect
    )

    response = await client.post("/api/recurring-transactions/detect", headers=auth_headers)

    assert response.status_code == 200, response.text
    assert response.json() == {"ran": True, "skipped": None, "created": 2}
    assert detect.await_args is not None
    _, workspace_id, account_ids, trigger = detect.await_args.args
    assert workspace_id == test_workspace.id
    assert account_ids == []
    assert trigger == "manual"


@pytest.mark.asyncio
async def test_detect_recurring_refuses_a_viewer(client, viewer_auth_headers, monkeypatch):
    detect = AsyncMock()
    monkeypatch.setattr(
        "app.services.recurring_detection_service.detect_and_create_recurring", detect
    )

    response = await client.post("/api/recurring-transactions/detect", headers=viewer_auth_headers)

    assert response.status_code == 403
    detect.assert_not_awaited()


@pytest.mark.asyncio
async def test_evaluate_notifications_runs_for_the_current_workspace(
    client, auth_headers, test_workspace, monkeypatch
):
    evaluate = AsyncMock()
    monkeypatch.setattr("app.services.notification_service.evaluate_workspace", evaluate)

    response = await client.post("/api/notifications/evaluate", headers=auth_headers)

    assert response.status_code == 204, response.text
    assert evaluate.await_args is not None
    assert evaluate.await_args.args[1] == test_workspace.id


@pytest.mark.asyncio
async def test_evaluate_notifications_refuses_a_viewer(client, viewer_auth_headers, monkeypatch):
    evaluate = AsyncMock()
    monkeypatch.setattr("app.services.notification_service.evaluate_workspace", evaluate)

    response = await client.post("/api/notifications/evaluate", headers=viewer_auth_headers)

    assert response.status_code == 403
    evaluate.assert_not_awaited()
