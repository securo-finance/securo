"""HTTP-level coverage for /api/agents/{id}/knowledge.

Goes through the FastAPI router with the conftest `client` and
`auth_headers` fixtures so we exercise auth + route + service in one
trip. Celery dispatch is mocked because we don't run a worker in tests.
"""
from __future__ import annotations

import io
import tempfile
import uuid
from unittest.mock import patch

import bcrypt as _bcrypt
import pytest

from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.services.workspace_status_service import SUSPENDED_DETAIL


@pytest.fixture(autouse=True)
def _storage_in_tmpdir(monkeypatch):
    tmp = tempfile.mkdtemp(prefix="kb-api-")
    from app.agents.config import get_agent_settings

    monkeypatch.setattr(get_agent_settings(), "knowledge_storage_path", tmp)
    yield tmp


@pytest.fixture(autouse=True)
def _stub_celery_dispatch():
    """Knowledge upload does send_task → we don't want it to actually
    enqueue anything during tests. Returning a sentinel keeps the upload
    happy."""
    with patch("app.worker.celery_app.send_task", return_value=None) as m:
        yield m


@pytest.fixture(autouse=True)
def _mock_mcp_discover():
    """Avoid real MCP network timeouts on POST /api/agents."""
    async def _empty_discover(self, *, user_id, workspace_id=None, conversation_id=None, agent_id=None):
        return []
    with patch("app.agents.api.agents.MCPRegistry.discover", new=_empty_discover):
        yield


async def _make_agent(client, auth_headers, name="KB Agent") -> str:
    r = await client.post("/api/agents", json={"name": name}, headers=auth_headers)
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def _upload_doc(
    client, agent_id: str, headers: dict, filename: str = "doc.txt", content: bytes = b"hello"
) -> str:
    r = await client.post(
        f"/api/agents/{agent_id}/knowledge",
        files={"file": (filename, io.BytesIO(content), "text/plain")},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def _create_user_and_login(
    session,
    client,
    email: str,
    password: str = "memberpass123",
    *,
    memberships: list[tuple[uuid.UUID, str]] | None = None,
    own_workspace_name: str | None = None,
) -> tuple[User, dict[str, str], Workspace | None]:
    user = User(
        id=uuid.uuid4(),
        email=email,
        hashed_password=_bcrypt.hashpw(password.encode(), _bcrypt.gensalt()).decode(),
        is_active=True,
        is_superuser=False,
        is_verified=True,
    )
    session.add(user)
    await session.flush()

    own_ws: Workspace | None = None
    if own_workspace_name is not None:
        own_ws = Workspace(
            id=uuid.uuid4(),
            name=own_workspace_name,
            kind="personal",
            created_by_user_id=user.id,
            default_currency="BRL",
            locale="pt-BR",
        )
        session.add(own_ws)
        await session.flush()
        session.add(
            WorkspaceMember(
                id=uuid.uuid4(),
                workspace_id=own_ws.id,
                user_id=user.id,
                role="owner",
            )
        )

    for ws_id, role in memberships or []:
        session.add(
            WorkspaceMember(
                id=uuid.uuid4(),
                workspace_id=ws_id,
                user_id=user.id,
                role=role,
            )
        )
    await session.commit()

    resp = await client.post(
        "/api/auth/login",
        data={"username": email, "password": password},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert resp.status_code == 200, resp.text
    return user, {"Authorization": f"Bearer {resp.json()['access_token']}"}, own_ws


@pytest.mark.asyncio
async def test_list_knowledge_404_for_unknown_agent(client, auth_headers, test_user):
    r = await client.get(f"/api/agents/{uuid.uuid4()}/knowledge", headers=auth_headers)
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_list_knowledge_returns_empty_for_new_agent(client, auth_headers, test_user):
    aid = await _make_agent(client, auth_headers)
    r = await client.get(f"/api/agents/{aid}/knowledge", headers=auth_headers)
    assert r.status_code == 200
    assert r.json() == {"items": [], "total": 0}


@pytest.mark.asyncio
async def test_upload_knowledge_persists_doc_and_dispatches_celery(
    client, auth_headers, test_user, _stub_celery_dispatch
):
    aid = await _make_agent(client, auth_headers)
    files = {"file": ("notes.md", io.BytesIO(b"# Title\nbody"), "text/markdown")}
    r = await client.post(
        f"/api/agents/{aid}/knowledge",
        files=files,
        data={"pinned": "false"},
        headers=auth_headers,
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["title"] == "notes.md"
    assert body["mime"] == "text/markdown"
    assert body["status"] == "pending"
    assert body["pinned"] is False
    assert body["size_bytes"] == len(b"# Title\nbody")
    # Celery was asked to schedule the ingest task once.
    _stub_celery_dispatch.assert_called_once()
    args, _ = _stub_celery_dispatch.call_args
    assert args[0] == "app.agents.tasks.ingest.ingest_doc"

    # And it shows up in list_knowledge.
    r = await client.get(f"/api/agents/{aid}/knowledge", headers=auth_headers)
    assert r.json()["total"] == 1


@pytest.mark.asyncio
async def test_upload_knowledge_404_for_unknown_agent(client, auth_headers, test_user):
    r = await client.post(
        f"/api/agents/{uuid.uuid4()}/knowledge",
        files={"file": ("x.txt", io.BytesIO(b"x"), "text/plain")},
        headers=auth_headers,
    )
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_upload_knowledge_returns_413_when_too_large(
    client, auth_headers, test_user, monkeypatch
):
    from app.agents.config import get_agent_settings

    monkeypatch.setattr(get_agent_settings(), "knowledge_max_file_size_mb", 1)
    aid = await _make_agent(client, auth_headers)
    big = b"x" * (1024 * 1024 + 1)
    r = await client.post(
        f"/api/agents/{aid}/knowledge",
        files={"file": ("big.bin", io.BytesIO(big), "application/octet-stream")},
        headers=auth_headers,
    )
    assert r.status_code == 413
    assert "exceeds" in r.json()["detail"]


@pytest.mark.asyncio
async def test_toggle_pin_flips_flag(client, auth_headers, test_user):
    aid = await _make_agent(client, auth_headers)
    r = await client.post(
        f"/api/agents/{aid}/knowledge",
        files={"file": ("p.txt", io.BytesIO(b"p"), "text/plain")},
        headers=auth_headers,
    )
    doc_id = r.json()["id"]

    # Pin
    r = await client.patch(
        f"/api/agents/{aid}/knowledge/{doc_id}/pin?pinned=true", headers=auth_headers
    )
    assert r.status_code == 200
    assert r.json()["pinned"] is True

    # Unpin
    r = await client.patch(
        f"/api/agents/{aid}/knowledge/{doc_id}/pin?pinned=false", headers=auth_headers
    )
    assert r.status_code == 200
    assert r.json()["pinned"] is False


@pytest.mark.asyncio
async def test_toggle_pin_404_for_unknown_doc(client, auth_headers, test_user):
    aid = await _make_agent(client, auth_headers)
    r = await client.patch(
        f"/api/agents/{aid}/knowledge/{uuid.uuid4()}/pin?pinned=true", headers=auth_headers
    )
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_delete_knowledge_removes_doc(client, auth_headers, test_user):
    aid = await _make_agent(client, auth_headers)
    r = await client.post(
        f"/api/agents/{aid}/knowledge",
        files={"file": ("d.txt", io.BytesIO(b"d"), "text/plain")},
        headers=auth_headers,
    )
    doc_id = r.json()["id"]

    r = await client.delete(f"/api/agents/{aid}/knowledge/{doc_id}", headers=auth_headers)
    assert r.status_code == 204

    docs = (await client.get(f"/api/agents/{aid}/knowledge", headers=auth_headers)).json()
    assert docs["total"] == 0


@pytest.mark.asyncio
async def test_delete_knowledge_404_for_unknown_doc(client, auth_headers, test_user):
    aid = await _make_agent(client, auth_headers)
    r = await client.delete(
        f"/api/agents/{aid}/knowledge/{uuid.uuid4()}", headers=auth_headers
    )
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_upload_knowledge_marks_failed_when_celery_dispatch_fails(
    client, auth_headers, test_user, _stub_celery_dispatch
):
    """If Celery dispatch raises, mark_status commits & refreshes the doc so
    upload_knowledge returns 201 with status='failed' instead of 500."""
    aid = await _make_agent(client, auth_headers)
    _stub_celery_dispatch.side_effect = RuntimeError("broker down")

    r = await client.post(
        f"/api/agents/{aid}/knowledge",
        files={"file": ("broken.md", io.BytesIO(b"# Hello"), "text/markdown")},
        headers=auth_headers,
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "failed"
    assert body["error"] == "celery dispatch failed"
    assert body["updated_at"] is not None

    listed = (await client.get(f"/api/agents/{aid}/knowledge", headers=auth_headers)).json()
    assert listed["total"] == 1
    assert listed["items"][0]["id"] == body["id"]
    assert listed["items"][0]["status"] == "failed"
    assert listed["items"][0]["error"] == "celery dispatch failed"


@pytest.mark.asyncio
async def test_toggle_pin_and_delete_404_for_unknown_agent(client, auth_headers, test_user):
    aid = await _make_agent(client, auth_headers)
    doc_id = await _upload_doc(client, aid, auth_headers)
    missing_agent = uuid.uuid4()

    pin_resp = await client.patch(
        f"/api/agents/{missing_agent}/knowledge/{doc_id}/pin?pinned=true",
        headers=auth_headers,
    )
    assert pin_resp.status_code == 404

    del_resp = await client.delete(
        f"/api/agents/{missing_agent}/knowledge/{doc_id}",
        headers=auth_headers,
    )
    assert del_resp.status_code == 404

    listed = (await client.get(f"/api/agents/{aid}/knowledge", headers=auth_headers)).json()
    assert listed["total"] == 1
    assert listed["items"][0]["id"] == doc_id
    assert listed["items"][0]["pinned"] is False


@pytest.mark.asyncio
async def test_cross_agent_idor_within_same_workspace_is_blocked(client, auth_headers, test_user):
    agent_a = await _make_agent(client, auth_headers, name="Agent A")
    agent_b = await _make_agent(client, auth_headers, name="Agent B")
    doc_a = await _upload_doc(client, agent_a, auth_headers, filename="a.txt")

    pin_resp = await client.patch(
        f"/api/agents/{agent_b}/knowledge/{doc_a}/pin?pinned=true",
        headers=auth_headers,
    )
    assert pin_resp.status_code == 404

    del_resp = await client.delete(
        f"/api/agents/{agent_b}/knowledge/{doc_a}",
        headers=auth_headers,
    )
    assert del_resp.status_code == 404

    listed = (await client.get(f"/api/agents/{agent_a}/knowledge", headers=auth_headers)).json()
    assert listed["total"] == 1
    assert listed["items"][0]["id"] == doc_a
    assert listed["items"][0]["pinned"] is False


@pytest.mark.asyncio
async def test_cross_workspace_idor_same_user_is_blocked(
    client, session, auth_headers, test_user, test_workspace
):
    """A user who belongs to two workspaces cannot mutate a doc in Workspace B
    by sending requests scoped to active Workspace A (including after Workspace B
    is suspended)."""
    ws_b = Workspace(
        id=uuid.uuid4(),
        name="Workspace B",
        kind="shared",
        created_by_user_id=test_user.id,
        default_currency="BRL",
        locale="pt-BR",
    )
    session.add(ws_b)
    await session.flush()
    session.add(
        WorkspaceMember(
            id=uuid.uuid4(),
            workspace_id=ws_b.id,
            user_id=test_user.id,
            role="owner",
        )
    )
    await session.commit()

    ws_a_headers = {**auth_headers, "X-Workspace-Id": str(test_workspace.id)}
    ws_b_headers = {**auth_headers, "X-Workspace-Id": str(ws_b.id)}

    agent_a = await _make_agent(client, ws_a_headers, name="Agent A")
    agent_b = await _make_agent(client, ws_b_headers, name="Agent B")
    doc_b = await _upload_doc(client, agent_b, ws_b_headers, filename="secret-b.txt")

    # Suspend Workspace B so Workspace B itself rejects writes; Workspace A stays active.
    ws_b.status = "suspended"
    await session.commit()

    # Attempting to pin/delete Workspace B's doc under Workspace A must 404 regardless
    # of whether the path carries Workspace B's agent_id, Workspace A's agent_id, or a random UUID.
    for target_agent in (agent_b, agent_a, str(uuid.uuid4())):
        pin_resp = await client.patch(
            f"/api/agents/{target_agent}/knowledge/{doc_b}/pin?pinned=true",
            headers=ws_a_headers,
        )
        assert pin_resp.status_code == 404, (target_agent, pin_resp.text)

        del_resp = await client.delete(
            f"/api/agents/{target_agent}/knowledge/{doc_b}",
            headers=ws_a_headers,
        )
        assert del_resp.status_code == 404, (target_agent, del_resp.text)

    # Doc in Workspace B is untouched (reading still works on a suspended workspace).
    listed_b = (await client.get(f"/api/agents/{agent_b}/knowledge", headers=ws_b_headers)).json()
    assert listed_b["total"] == 1
    assert listed_b["items"][0]["id"] == doc_b
    assert listed_b["items"][0]["pinned"] is False


@pytest.mark.asyncio
async def test_cross_workspace_idor_other_user_is_blocked(
    client, session, auth_headers, test_user, test_workspace
):
    agent_a = await _make_agent(client, auth_headers, name="Owner Agent")
    doc_a = await _upload_doc(client, agent_a, auth_headers, filename="private.txt")

    _, other_headers, _ = await _create_user_and_login(
        session, client, "outsider@example.com", own_workspace_name="Outsider WS"
    )
    other_agent = await _make_agent(client, other_headers, name="Outsider Agent")

    assert (await client.get(f"/api/agents/{agent_a}/knowledge", headers=other_headers)).status_code == 404
    for target_agent in (agent_a, other_agent):
        assert (
            await client.patch(
                f"/api/agents/{target_agent}/knowledge/{doc_a}/pin?pinned=true",
                headers=other_headers,
            )
        ).status_code == 404
        assert (
            await client.delete(
                f"/api/agents/{target_agent}/knowledge/{doc_a}",
                headers=other_headers,
            )
        ).status_code == 404

    listed = (await client.get(f"/api/agents/{agent_a}/knowledge", headers=auth_headers)).json()
    assert listed["total"] == 1
    assert listed["items"][0]["id"] == doc_a
    assert listed["items"][0]["pinned"] is False


@pytest.mark.asyncio
async def test_shared_workspace_comembers_can_pin_and_delete_each_others_docs(
    client, session, auth_headers, test_user, test_workspace
):
    _, editor_token_headers, _ = await _create_user_and_login(
        session,
        client,
        "editor-member@example.com",
        memberships=[(test_workspace.id, "editor")],
    )
    _, co_owner_token_headers, _ = await _create_user_and_login(
        session,
        client,
        "co-owner@example.com",
        memberships=[(test_workspace.id, "owner")],
    )
    ws_header = {"X-Workspace-Id": str(test_workspace.id)}
    owner_headers = {**auth_headers, **ws_header}
    editor_headers = {**editor_token_headers, **ws_header}
    co_owner_headers = {**co_owner_token_headers, **ws_header}

    aid = await _make_agent(client, owner_headers, name="Shared Agent")
    doc_1 = await _upload_doc(client, aid, owner_headers, filename="from-owner-1.txt")
    doc_2 = await _upload_doc(client, aid, owner_headers, filename="from-owner-2.txt")

    # Editor pins and deletes a doc uploaded by the owner.
    pin_by_editor = await client.patch(
        f"/api/agents/{aid}/knowledge/{doc_1}/pin?pinned=true",
        headers=editor_headers,
    )
    assert pin_by_editor.status_code == 200, pin_by_editor.text
    assert pin_by_editor.json()["pinned"] is True

    del_by_editor = await client.delete(
        f"/api/agents/{aid}/knowledge/{doc_1}",
        headers=editor_headers,
    )
    assert del_by_editor.status_code == 204, del_by_editor.text

    # Co-owner pins and deletes another doc uploaded by the original owner.
    pin_by_co_owner = await client.patch(
        f"/api/agents/{aid}/knowledge/{doc_2}/pin?pinned=true",
        headers=co_owner_headers,
    )
    assert pin_by_co_owner.status_code == 200, pin_by_co_owner.text
    assert pin_by_co_owner.json()["pinned"] is True

    del_by_co_owner = await client.delete(
        f"/api/agents/{aid}/knowledge/{doc_2}",
        headers=co_owner_headers,
    )
    assert del_by_co_owner.status_code == 204, del_by_co_owner.text

    # Original owner can also pin and delete a doc uploaded by the editor.
    doc_3 = await _upload_doc(client, aid, editor_headers, filename="from-editor.txt")
    pin_by_owner = await client.patch(
        f"/api/agents/{aid}/knowledge/{doc_3}/pin?pinned=true",
        headers=owner_headers,
    )
    assert pin_by_owner.status_code == 200, pin_by_owner.text
    assert pin_by_owner.json()["pinned"] is True

    del_by_owner = await client.delete(
        f"/api/agents/{aid}/knowledge/{doc_3}",
        headers=owner_headers,
    )
    assert del_by_owner.status_code == 204, del_by_owner.text

    listed = (await client.get(f"/api/agents/{aid}/knowledge", headers=owner_headers)).json()
    assert listed["total"] == 0


@pytest.mark.asyncio
async def test_viewer_and_demoted_uploader_cannot_mutate_knowledge(
    client, session, auth_headers, viewer_auth_headers, test_user, test_workspace
):
    aid = await _make_agent(client, auth_headers)
    doc_id = await _upload_doc(client, aid, auth_headers, filename="readonly.txt")

    # Viewer can read, but upload/pin/delete are refused with 403.
    list_resp = await client.get(f"/api/agents/{aid}/knowledge", headers=viewer_auth_headers)
    assert list_resp.status_code == 200
    assert list_resp.json()["total"] == 1

    upload_resp = await client.post(
        f"/api/agents/{aid}/knowledge",
        files={"file": ("v.txt", io.BytesIO(b"v"), "text/plain")},
        headers=viewer_auth_headers,
    )
    assert upload_resp.status_code == 403
    assert upload_resp.json()["detail"] == "Read-only role"

    pin_resp = await client.patch(
        f"/api/agents/{aid}/knowledge/{doc_id}/pin?pinned=true",
        headers=viewer_auth_headers,
    )
    assert pin_resp.status_code == 403
    assert pin_resp.json()["detail"] == "Read-only role"

    del_resp = await client.delete(
        f"/api/agents/{aid}/knowledge/{doc_id}",
        headers=viewer_auth_headers,
    )
    assert del_resp.status_code == 403
    assert del_resp.json()["detail"] == "Read-only role"

    # A member who uploaded a doc as editor and is later demoted to viewer cannot
    # mutate it in the shared workspace (403) OR through their own personal workspace (404).
    former_editor, former_editor_base_headers, personal_ws = await _create_user_and_login(
        session,
        client,
        "demoted-editor@example.com",
        memberships=[(test_workspace.id, "editor")],
        own_workspace_name="Demoted Personal",
    )
    assert personal_ws is not None
    shared_headers = {**former_editor_base_headers, "X-Workspace-Id": str(test_workspace.id)}
    personal_headers = {**former_editor_base_headers, "X-Workspace-Id": str(personal_ws.id)}

    own_doc = await _upload_doc(client, aid, shared_headers, filename="uploaded-earlier.txt")

    from sqlalchemy import update

    await session.execute(
        update(WorkspaceMember)
        .where(
            WorkspaceMember.workspace_id == test_workspace.id,
            WorkspaceMember.user_id == former_editor.id,
        )
        .values(role="viewer")
    )
    await session.commit()

    assert (
        await client.patch(
            f"/api/agents/{aid}/knowledge/{own_doc}/pin?pinned=true", headers=shared_headers
        )
    ).status_code == 403
    assert (
        await client.delete(f"/api/agents/{aid}/knowledge/{own_doc}", headers=shared_headers)
    ).status_code == 403
    assert (
        await client.patch(
            f"/api/agents/{aid}/knowledge/{own_doc}/pin?pinned=true", headers=personal_headers
        )
    ).status_code == 404
    assert (
        await client.delete(f"/api/agents/{aid}/knowledge/{own_doc}", headers=personal_headers)
    ).status_code == 404

    listed = (await client.get(f"/api/agents/{aid}/knowledge", headers=auth_headers)).json()
    by_id = {item["id"]: item for item in listed["items"]}
    assert by_id[doc_id]["pinned"] is False
    assert by_id[own_doc]["pinned"] is False


@pytest.mark.asyncio
async def test_suspended_workspace_blocks_knowledge_writes_but_allows_read(
    client, session, auth_headers, test_user, test_workspace
):
    aid = await _make_agent(client, auth_headers)
    doc_id = await _upload_doc(client, aid, auth_headers, filename="frozen.txt")

    test_workspace.status = "suspended"
    await session.commit()

    list_resp = await client.get(f"/api/agents/{aid}/knowledge", headers=auth_headers)
    assert list_resp.status_code == 200
    assert list_resp.json()["total"] == 1

    upload_resp = await client.post(
        f"/api/agents/{aid}/knowledge",
        files={"file": ("new.txt", io.BytesIO(b"new"), "text/plain")},
        headers=auth_headers,
    )
    assert upload_resp.status_code == 403
    assert upload_resp.json()["detail"] == SUSPENDED_DETAIL

    pin_resp = await client.patch(
        f"/api/agents/{aid}/knowledge/{doc_id}/pin?pinned=true",
        headers=auth_headers,
    )
    assert pin_resp.status_code == 403
    assert pin_resp.json()["detail"] == SUSPENDED_DETAIL

    del_resp = await client.delete(
        f"/api/agents/{aid}/knowledge/{doc_id}",
        headers=auth_headers,
    )
    assert del_resp.status_code == 403
    assert del_resp.json()["detail"] == SUSPENDED_DETAIL

    listed = (await client.get(f"/api/agents/{aid}/knowledge", headers=auth_headers)).json()
    assert listed["total"] == 1
    assert listed["items"][0]["id"] == doc_id
    assert listed["items"][0]["pinned"] is False
