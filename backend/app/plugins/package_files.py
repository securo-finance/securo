"""Files a plugin ships in its package that Securo keeps and serves itself: its logos and its widgets' scripts.

On install they are taken out of the package (the same archive the runner
gets, checked against the catalog's checksum), checked and small, and kept
per commit until no workspace runs it, or has it to go back to.
"""
from __future__ import annotations

import hashlib
import io
import tarfile
from collections.abc import Awaitable, Callable, Mapping
from pathlib import PurePosixPath
from typing import Any

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.plugin_logo import PluginLogo
from app.models.plugin_script import PluginScript
from app.models.workspace_plugin import WorkspacePlugin

MAX_FILE_BYTES = 256 * 1024
#: Files read from a package before giving up, as the runner counts them.
_MEMBER_LIMIT = 10_000

#: The table one kind of file is kept in.
FileTable = type[PluginLogo] | type[PluginScript]


class PackageError(ValueError):
    """A file the manifest declares is missing from the package, too large, or not what it should be."""


def read(archive: bytes, paths: Mapping[str, str], noun: str) -> dict[str, bytes]:
    """Each declared file, by key, from a release tarball.

    The tarball's single top folder is dropped, as the runner does when it
    unpacks the same archive.
    """
    wanted: dict[str, list[str]] = {}
    for key, path in paths.items():
        # "./logos/a.png" and "logos/a.png" are the same file in the package.
        wanted.setdefault("/".join(PurePosixPath(path).parts), []).append(key)
    try:
        tar = tarfile.open(fileobj=io.BytesIO(archive), mode="r:*")
    except tarfile.TarError as exc:
        raise PackageError("the package is not a tarball") from exc
    found: dict[str, bytes] = {}
    with tar:
        members = []
        while (member := tar.next()) is not None:
            members.append(member)
            if len(members) > _MEMBER_LIMIT:
                raise PackageError("the package has too many files")
        tops = {PurePosixPath(m.name).parts[0] for m in members if PurePosixPath(m.name).parts}
        strip = len(tops) == 1 and all(m.isdir() for m in members if m.name.rstrip("/") in tops)
        for member in members:
            parts = PurePosixPath(member.name).parts[1 if strip else 0 :]
            keys = wanted.get("/".join(parts))
            if not keys or not member.isfile():
                continue
            if member.size > MAX_FILE_BYTES:
                raise PackageError(f"{noun} {keys[0]} is larger than {MAX_FILE_BYTES // 1024} KB")
            source = tar.extractfile(member)
            if source is None:
                continue
            with source:
                data = source.read(MAX_FILE_BYTES + 1)
            found.update((key, data) for key in keys)
    missing = sorted(set(paths) - set(found))
    if missing:
        raise PackageError(f"{noun}s missing from the package: {', '.join(missing)}")
    return found


async def _lock(session: AsyncSession, plugin_id: str, commit: str) -> None:
    """One install or release of a commit's files at a time, until the transaction ends.

    Without it, a workspace installing a commit could find its files kept
    while another workspace, removing that commit, deletes them as unused.
    """
    if session.bind.dialect.name == "postgresql":
        await session.execute(
            select(func.pg_advisory_xact_lock(func.hashtext(f"plugin-files:{plugin_id}@{commit}")))
        )


async def keep(
    session: AsyncSession,
    model: FileTable,
    plugin_id: str,
    commit: str,
    paths: Mapping[str, str],
    fetch_archive: Callable[[], Awaitable[bytes]],
    *,
    noun: str,
    check: Callable[[str, bytes], dict[str, Any]],
) -> None:
    """Keep the commit's files, taking them out of its package unless they're kept already (not committed).

    `noun` is what to call one of them. `check` refuses a file that isn't
    what it should be, and gives the columns only its table has.
    """
    if not paths:
        return
    await _lock(session, plugin_id, commit)
    kept = set(await session.scalars(select(model.key).where(model.plugin_id == plugin_id, model.commit == commit)))
    if set(paths) <= kept:
        return
    for key, data in read(await fetch_archive(), paths, noun).items():
        extra = check(key, data)
        if key not in kept:
            session.add(
                model(
                    plugin_id=plugin_id, commit=commit, key=key,
                    sha256=hashlib.sha256(data).hexdigest(), data=data, **extra,
                )
            )
    await session.flush()


async def checksums(session: AsyncSession, model: FileTable, plugin_id: str, commit: str) -> dict[str, str]:
    """The checksum of each file kept for the commit, by its key."""
    rows = await session.execute(
        select(model.key, model.sha256).where(model.plugin_id == plugin_id, model.commit == commit)
    )
    return {key: sha256 for key, sha256 in rows.all()}


async def in_use(session: AsyncSession, plugin_id: str, commit: str) -> bool:
    """Some workspace runs that commit, or goes back to it when it disables its local copy (ADR 0115)."""
    found = await session.scalar(
        select(WorkspacePlugin.id)
        .where(
            WorkspacePlugin.plugin_id == plugin_id,
            or_(WorkspacePlugin.commit == commit, WorkspacePlugin.public_commit == commit),
        )
        .limit(1)
    )
    return found is not None


async def release(session: AsyncSession, model: FileTable, plugin_id: str, commit: str) -> None:
    """Drop a commit's files once no workspace runs it, or has it to go back to (not committed)."""
    await _lock(session, plugin_id, commit)
    if not await in_use(session, plugin_id, commit):
        await session.execute(delete(model).where(model.plugin_id == plugin_id, model.commit == commit))
