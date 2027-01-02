"""Logos a plugin ships in its package, served by Securo itself.

A provider's accounts name their institution's logo by a key of the
manifest's `logos`, never by URL: a URL would have every viewer's browser
reach a host the plugin didn't declare. They are kept on install (see
`package_files`), checked to be PNG or WebP, and served at
`/api/plugins/logos/<sha256>`.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.plugin_logo import PluginLogo
from app.plugins import package_files
from app.plugins.manifest import Manifest

URL_PREFIX = "/api/plugins/logos/"


def url(sha256: str) -> str:
    return f"{URL_PREFIX}{sha256}"


def content_type(data: bytes) -> str | None:
    """The image type, from the file's own signature (never its name)."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def check(key: str, data: bytes) -> dict[str, Any]:
    kind = content_type(data)
    if kind is None:
        raise package_files.PackageError(f"logo {key} is not a PNG or WebP image")
    return {"content_type": kind}


async def store(
    session: AsyncSession,
    plugin_id: str,
    commit: str,
    manifest: Manifest,
    fetch_archive: Callable[[], Awaitable[bytes]],
) -> None:
    """Keep the commit's logos (not committed)."""
    await package_files.keep(
        session, PluginLogo, plugin_id, commit, manifest.logos, fetch_archive, noun="logo", check=check
    )


async def urls(session: AsyncSession, plugin_id: str, commit: str) -> dict[str, str]:
    """The commit's logos, by key, as the address Securo serves each at."""
    kept = await package_files.checksums(session, PluginLogo, plugin_id, commit)
    return {key: url(sha256) for key, sha256 in kept.items()}


async def get(session: AsyncSession, sha256: str) -> PluginLogo | None:
    return await session.scalar(select(PluginLogo).where(PluginLogo.sha256 == sha256).limit(1))


async def release(session: AsyncSession, plugin_id: str, commit: str) -> None:
    """Drop a commit's logos once no workspace runs it, or has it to go back to (not committed)."""
    await package_files.release(session, PluginLogo, plugin_id, commit)
