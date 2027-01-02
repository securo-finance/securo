"""Scripts a plugin ships for its `custom` blocks (ADR 0114), served by Securo itself.

A script is kept on install (see `package_files`) and handed only to the
page, at `/api/plugins/scripts/<sha256>`, which runs it in a locked worker.
"""
from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import row_security
from app.models.plugin_script import PluginScript
from app.models.workspace_plugin import WorkspacePlugin
from app.plugins import package_files
from app.plugins.manifest import Manifest


def check(key: str, data: bytes) -> dict[str, Any]:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise package_files.PackageError(f"script {key} is not UTF-8 text") from exc
    return {}


async def store(
    session: AsyncSession,
    plugin_id: str,
    commit: str,
    manifest: Manifest,
    fetch_archive: Callable[[], Awaitable[bytes]],
) -> None:
    """Keep the commit's scripts (not committed)."""
    paths = {key: script.path for key, script in manifest.view_scripts.items()}
    await package_files.keep(
        session, PluginScript, plugin_id, commit, paths, fetch_archive, noun="script", check=check
    )


async def checksums(session: AsyncSession, plugin_id: str, commit: str) -> dict[str, str]:
    return await package_files.checksums(session, PluginScript, plugin_id, commit)


async def get(session: AsyncSession, workspace_id: uuid.UUID, sha256: str) -> bytes | None:
    """A script of a plugin this workspace has installed and on, by its checksum."""
    return await session.scalar(
        select(PluginScript.data)
        .join(
            WorkspacePlugin,
            (WorkspacePlugin.plugin_id == PluginScript.plugin_id) & (WorkspacePlugin.commit == PluginScript.commit),
        )
        .where(
            WorkspacePlugin.workspace_id == workspace_id,
            WorkspacePlugin.enabled.is_(True),
            PluginScript.sha256 == sha256,
        )
        .limit(1)
    )


async def release(session: AsyncSession, plugin_id: str, commit: str) -> None:
    """Drop a commit's scripts once no workspace runs it, or has it to go back to (not committed).

    With row security on, only this workspace's plugins can be seen here, so
    another one may still draw with them: they stay.
    """
    if not row_security.enabled():
        await package_files.release(session, PluginScript, plugin_id, commit)
