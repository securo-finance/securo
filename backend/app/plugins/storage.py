"""What a plugin keeps in a workspace: small JSON values by key (issue #2581, ADR 0118).

A call of the plugin reads its store while it runs. The runner hands each read,
asked through a socket that only the plugin's process has, back to the request
that made the call, and `Access.answer` reads it here on that request's own
session. So there is no pass a plugin could keep or hand on: another plugin,
another workspace or a later call has nothing to show. What a call wants kept
comes back with its answer, and `save` writes all of it in one transaction, or
none of it, once the caller has checked that it may.
"""
from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import delete, func, select, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.plugin_store import PluginStoreEntry
from app.models.workspace_plugin import WorkspacePlugin
from app.plugins import vault
from app.plugins.manifest import ID_PATTERN

#: A key: letters, digits and `. _ : / -`, from a letter or a digit on, up to 200.
KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}")
PREFIX = re.compile(r"[A-Za-z0-9._:/-]{0,200}")
PLUGIN_ID = re.compile(ID_PATTERN)

# The limits, in this place only (ADR 0118).
#: One value, as compact JSON: what its author sees.
MAX_VALUE = 256 * 1024
#: Values one call saves or deletes.
MAX_WRITES = 100
#: Values one plugin keeps in one workspace, and the room they take in the database together.
MAX_VALUES = 5000
MAX_TOTAL = 20 * 1024 * 1024
#: One page of a list: the plain values in it together, and how many.
MAX_PAGE = 4 * 1024 * 1024
MAX_PAGE_ITEMS = 200
#: What one call reads of its store: so many times, and twice all it may keep. Past that its store closes.
MAX_READS = 1000
MAX_READ_BYTES = 2 * MAX_TOTAL


class StoreRefused(Exception):
    """What the plugin asked of its store isn't allowed. The message is for the plugin's author."""


class StoreFull(StoreRefused):
    """Saving would take the plugin past what it may keep in the workspace. The message is for the person too."""


class StoreConflict(Exception):
    """A value was saved, or deleted, after the version the call saves from."""


def _mine(workspace_id: uuid.UUID, plugin_id: str):
    return (PluginStoreEntry.workspace_id == workspace_id, PluginStoreEntry.plugin_id == plugin_id)


def _key(value: Any) -> str:
    if not isinstance(value, str) or not KEY.fullmatch(value):
        raise StoreRefused(f"not a store key: {str(value)[:210]!r}")
    return value


def _json(value: Any) -> bytes:
    """`value` as compact JSON. What any reader takes: Python alone would let NaN and half a character through."""
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    except (TypeError, ValueError, RecursionError):
        raise StoreRefused("a value must be plain JSON") from None


def _room(value: Any, sealed: str | None) -> int:
    """What a value takes in the database, which the limits count: its JSON as SQLAlchemy writes it, or its seal."""
    return len(sealed) if sealed is not None else len(json.dumps(value))


def _seal(workspace_id: uuid.UUID, plugin_id: str, key: str, value: Any) -> str | None:
    # Sealed with whose it is, so that it opens for that plugin, workspace and key only.
    return vault.seal({"for": [str(workspace_id), plugin_id, key], "value": value})


def _open(row: PluginStoreEntry) -> Any:
    opened = vault.unseal(row.sealed)
    if opened.get("for") != [str(row.workspace_id), row.plugin_id, row.key]:
        raise vault.SealBroken
    return opened["value"]


class Access:
    """One call's way to its plugin's store in one workspace.

    `answer` reads for the call while it runs, on the caller's session. After
    the call, `writes` holds what it asked to save, and `opened` the encrypted
    values it was given, by key and version, which no message may carry. `release` lets
    the connection go after each read, for a caller that holds none while the
    plugin works.
    """

    def __init__(
        self, session: AsyncSession, workspace_id: uuid.UUID, plugin_id: str, *, writable: bool, release: bool = False
    ):
        self.session, self.workspace_id, self.plugin_id = session, workspace_id, plugin_id
        self.writable = writable
        self.release = release
        self.reads = 0
        self.read_bytes = 0
        self.opened: dict[tuple[str, str], Any] = {}
        self.writes: list[Any] = []

    async def answer(self, question: Any) -> dict[str, Any]:
        """One read the plugin asked for, as the runner passes it on. Refusals go back to the plugin as `error`."""
        self.reads += 1
        if self.reads > MAX_READS or self.read_bytes > MAX_READ_BYTES:
            # `closed`: the runner shuts the store's socket after this, so the plugin's next read fails at once.
            return {
                "error": f"a call reads its store at most {MAX_READS} times and {MAX_READ_BYTES // (1024 * 1024)} MB",
                "closed": True,
            }
        try:
            if not isinstance(question, dict) or question.get("op") not in ("entry", "list"):
                raise StoreRefused("not a store request")
            if question["op"] == "entry":
                return {"entry": await self._entry(_key(question.get("key")))}
            return await self._page(question)
        except StoreRefused as exc:
            return {"error": str(exc)}
        finally:
            if self.release:
                await self.session.commit()

    def mask(self, message: str) -> str:
        """`message` without the encrypted values this call was given."""
        from app.plugins.connections import mask

        return mask(message, {"store": list(self.opened.values())})

    async def _entry(self, key: str) -> dict[str, Any] | None:
        # Read afresh each time: a value saved elsewhere since the call last read it is what it gets now.
        row = await self.session.scalar(
            select(PluginStoreEntry)
            .where(*_mine(self.workspace_id, self.plugin_id), PluginStoreEntry.key == key)
            .execution_options(populate_existing=True)
        )
        if row is None:
            return None
        self.read_bytes += row.size
        if row.sealed is None:
            return {"value": row.value, "version": row.version}
        try:
            value = _open(row)
        except vault.SealBroken:
            # SECRET_KEY changed, or the row isn't this plugin's. Saving it again, with its version, mends it.
            return {"value": None, "version": row.version, "secret": True, "lost": True}
        # One copy for each value, however often the call reads it.
        self.opened[(key, row.version)] = value
        return {"value": value, "version": row.version, "secret": True}

    async def _page(self, request: dict[str, Any]) -> dict[str, Any]:
        prefix, after, limit, reverse = (
            request.get("prefix", ""), request.get("after"), request.get("limit", 100), request.get("reverse", False)
        )
        if not isinstance(prefix, str) or not PREFIX.fullmatch(prefix):
            raise StoreRefused("not a key prefix")
        if after is not None:
            _key(after)
        if type(limit) is not int or not 1 <= limit <= MAX_PAGE_ITEMS:
            raise StoreRefused(f"a page holds 1 to {MAX_PAGE_ITEMS} values")
        if type(reverse) is not bool:
            raise StoreRefused("reverse is true or false")
        mine = (*_mine(self.workspace_id, self.plugin_id), PluginStoreEntry.key.startswith(prefix, autoescape=True))
        # Byte by byte: the database's own order for a language would skip or repeat keys between pages.
        column = PluginStoreEntry.key.collate("C") if self.session.get_bind().dialect.name == "postgresql" else PluginStoreEntry.key
        if after is not None:
            mine = (*mine, column < after if reverse else column > after)
        # The keys that fit first, by their sizes, so that a big value is never loaded only to be left out. A list
        # never opens an encrypted value, so one takes no room in the page.
        secret = PluginStoreEntry.sealed.is_not(None)
        measured = (
            await self.session.execute(
                select(PluginStoreEntry.key, PluginStoreEntry.size, secret)
                .where(*mine)
                .order_by(column.desc() if reverse else column)
                .limit(limit + 1)
            )
        ).all()
        keys: list[str] = []
        total = 0
        for key, size, is_secret in measured[:limit]:
            room = 0 if is_secret else size
            if keys and total + room > MAX_PAGE:
                break
            keys.append(key)
            total += room
        found = {
            row.key: row
            for row in (
                await self.session.execute(
                    select(
                        PluginStoreEntry.key, PluginStoreEntry.value, PluginStoreEntry.version, PluginStoreEntry.size,
                        secret.label("secret"),
                    ).where(*mine, PluginStoreEntry.key.in_(keys))
                )
            ).all()
        } if keys else {}
        # Counted again as loaded: a save between the two reads may have made a value bigger. One deleted meanwhile is
        # left out, and the page still goes on after the last key measured.
        items: list[dict[str, Any]] = []
        total = 0
        cut = False
        for row in (found[key] for key in keys if key in found):
            room = 0 if row.secret else row.size
            if items and total + room > MAX_PAGE:
                cut = True
                break
            items.append({"key": row.key, "value": None if row.secret else row.value, "version": row.version, "secret": row.secret})
            total += room
        self.read_bytes += total
        if cut:
            return {"items": items, "next": items[-1]["key"]}
        return {"items": items, "next": keys[-1] if keys and len(measured) > len(keys) else None}


async def installed_for_saving(session: AsyncSession, workspace_id: uuid.UUID, plugin_id: str) -> WorkspacePlugin | None:
    """The plugin's installed row as it is now, held until the transaction ends.

    Saves of one plugin take turns on it, so the limits count what is there;
    and a removal or an update waits for the save, or is seen by it. It is
    the same object the session already holds for that row, refreshed: so
    compare it with the id and release read before, never with that object.
    """
    return await session.scalar(
        select(WorkspacePlugin)
        .where(WorkspacePlugin.workspace_id == workspace_id, WorkspacePlugin.plugin_id == plugin_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _checked(writes: Any) -> list[tuple[str, dict[str, Any]]]:
    """Each write as `(key, write)`, once all of them were found well formed: a bad one refuses the call as it is."""
    if not isinstance(writes, list) or not all(isinstance(write, dict) for write in writes):
        raise StoreRefused("what a call saves is a list of writes")
    if len(writes) > MAX_WRITES:
        raise StoreRefused(f"a call saves at most {MAX_WRITES} values")
    checked = []
    for write in writes:
        key, op = _key(write.get("key")), write.get("op")
        if op == "set":
            if "value" not in write or type(write.get("secret", False)) is not bool:
                raise StoreRefused("a write sets a value, or deletes one")
            if len(_json(write["value"])) > MAX_VALUE:
                raise StoreRefused(f"a value holds at most {MAX_VALUE // 1024} KB as JSON")
        elif op != "delete":
            raise StoreRefused("a write sets a value, or deletes one")
        expect = write.get("expect")
        if expect is not None and not isinstance(expect, str):
            raise StoreRefused("a version is text, or None for nothing kept")
        checked.append((key, write))
    if len({key for key, _ in checked}) != len(checked):
        raise StoreRefused("a call saves each key once")
    return checked


async def save(session: AsyncSession, workspace_id: uuid.UUID, plugin_id: str, writes: Any) -> None:
    """Every write of one call, or none (not committed).

    The caller holds the plugin's row (`installed_for_saving`) and has checked
    everything else first. `writes` comes from the plugin, so nothing in it is
    trusted: each is `{"op": "set", "key", "value", "secret"}` or `{"op":
    "delete", "key"}`, with `"expect"` when the value must still have that
    version (None: nothing kept under the key).
    """
    checked = _checked(writes)
    mine = _mine(workspace_id, plugin_id)
    count, total = (
        await session.execute(select(func.count(), func.coalesce(func.sum(PluginStoreEntry.size), 0)).where(*mine))
    ).one()
    before = (count, total)
    # Refreshed as locked: the call's reads may have left these rows in the session as they were then.
    rows = {
        row.key: row
        for row in await session.scalars(
            select(PluginStoreEntry)
            .where(*mine, PluginStoreEntry.key.in_([key for key, _ in checked]))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    }
    for key, write in checked:
        row = rows.get(key)
        if "expect" in write and write["expect"] != (row.version if row is not None else None):
            raise StoreConflict(key)
        if write["op"] == "delete":
            if row is not None:
                count, total = count - 1, total - row.size
                await session.delete(row)
            continue
        value = write["value"]
        if row is None:
            row = PluginStoreEntry(workspace_id=workspace_id, plugin_id=plugin_id, key=key)
            session.add(row)
            count += 1
        else:
            total -= row.size
        row.value, row.sealed = (None, _seal(workspace_id, plugin_id, key, value)) if write.get("secret") else (value, None)
        row.version = uuid.uuid4().hex
        row.size = _room(row.value, row.sealed)
        total += row.size
    # What was there already stays allowed, say after the limits came down: only growing past them is refused.
    if (count > MAX_VALUES and count > before[0]) or (total > MAX_TOTAL and total > before[1]):
        raise StoreFull(
            f"a plugin keeps at most {MAX_VALUES:,} values and {MAX_TOTAL // (1024 * 1024)} MB in a workspace"
        )
    try:
        await session.flush()
    except IntegrityError as exc:
        # Two calls made the same key at once, which the row lock above keeps from happening.
        raise StoreConflict(checked[0][0]) from exc


async def count(session: AsyncSession, workspace_id: uuid.UUID, plugin_id: str) -> int:
    """How many values the plugin keeps in the workspace."""
    return await session.scalar(select(func.count()).where(*_mine(workspace_id, plugin_id))) or 0


async def drop(session: AsyncSession, workspace_id: uuid.UUID, plugin_id: str) -> None:
    """Everything the plugin keeps in the workspace (not committed)."""
    await session.execute(delete(PluginStoreEntry).where(*_mine(workspace_id, plugin_id)))


def restorable(rows: list[Any]) -> tuple[list[dict[str, Any]], int]:
    """The rows of a backup that can come back, once for each plugin and key, and how many were left out.

    An export leaves encrypted values out, so a row that carries one never came
    from Securo, and neither does a plugin id, a key or a value the store
    wouldn't take. Each row gets a new version: a screen open before the
    restore saves nothing over it.
    """
    last: dict[tuple[str, str], dict[str, Any]] = {}
    left_out = 0
    for row in rows:
        try:
            if not isinstance(row, dict) or row.get("sealed") is not None:
                raise StoreRefused("not exported by Securo")
            plugin_id, key = row.get("plugin_id"), _key(row.get("key"))
            if not isinstance(plugin_id, str) or not PLUGIN_ID.fullmatch(plugin_id) or len(_json(row.get("value"))) > MAX_VALUE:
                raise StoreRefused("not exported by Securo")
        except StoreRefused:
            left_out += 1
            continue
        left_out += (plugin_id, key) in last
        last[(plugin_id, key)] = {**row, "version": uuid.uuid4().hex, "size": _room(row.get("value"), None)}
    return list(last.values()), left_out


async def room_taken(session: AsyncSession, workspace_id: uuid.UUID) -> dict[str, tuple[int, int]]:
    """How many values each plugin keeps in the workspace, and the room they take."""
    rows = await session.execute(
        select(PluginStoreEntry.plugin_id, func.count(), func.coalesce(func.sum(PluginStoreEntry.size), 0))
        .where(PluginStoreEntry.workspace_id == workspace_id)
        .group_by(PluginStoreEntry.plugin_id)
    )
    return {plugin_id: (number, size) for plugin_id, number, size in rows.all()}


async def kept_under(
    session: AsyncSession, workspace_id: uuid.UUID, pairs: list[tuple[str, str]]
) -> dict[tuple[str, str], int]:
    """The values the workspace keeps under these (plugin id, key) pairs, with the room each takes."""
    found: dict[tuple[str, str], int] = {}
    for start in range(0, len(pairs), 500):
        rows = await session.execute(
            select(PluginStoreEntry.plugin_id, PluginStoreEntry.key, PluginStoreEntry.size).where(
                PluginStoreEntry.workspace_id == workspace_id,
                tuple_(PluginStoreEntry.plugin_id, PluginStoreEntry.key).in_(pairs[start : start + 500]),
            )
        )
        found.update({(plugin_id, key): size for plugin_id, key, size in rows.all()})
    return found


def within_limits(
    rows: list[dict[str, Any]], taken: Mapping[str, tuple[int, int]], replacing: Mapping[tuple[str, str], int]
) -> tuple[list[dict[str, Any]], int]:
    """The rows that fit each plugin's limits beside what it keeps already (`taken`), and how many didn't.

    A row under the key of a value kept here (`replacing`, with the room it takes) takes its place if it fits, and
    leaves it if not. As in a save, a row is refused only for making a count grow past its limit.
    """
    room = dict(taken)
    kept = []
    for row in rows:
        number, size = room.get(row["plugin_id"], (0, 0))
        freed = replacing.get((row["plugin_id"], row["key"]))
        after = (number + (1 if freed is None else 0), size + row["size"] - (freed or 0))
        if (after[0] > MAX_VALUES and after[0] > number) or (after[1] > MAX_TOTAL and after[1] > size):
            continue
        room[row["plugin_id"]] = after
        kept.append(row)
    return kept, len(rows) - len(kept)
