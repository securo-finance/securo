"""Notifications a plugin raises from a call made for a connection (ADR 0098).

`sync` and `routine` may return `notifications` beside `state`:

    {"state": {...},
     "notifications": [
         {"kind": "token-expiring", "key": "main-token",
          "text": {"en": "Your API token expires on 2027-01-10.", "pt-BR": "..."},
          "link": {"connection": true}}]}

- `kind`: one the manifest declares in `contributes.notifications`; its
  `mode` says how long it lasts (`app.plugins.manifest.Notification`).
- `key`: up to 100 characters that tell it apart within the connection and
  kind, so returning the same one on every call is the same notification.
- `text`: plain text, or text per language with `en` required; the client
  picks the person's language. Each is one line of up to 300 characters
  (longer is cut), shown as text beside the plugin's name: never markup,
  never a link.
- `link` (optional): where opening it goes, among what Securo owns: the
  connection (`{"connection": true}`, also where one without a link goes),
  or an account or transaction the connection synced, by its external id
  (`{"account": "..."}`, `{"transaction": "..."}`): only an integration that
  `provides` records has any. One that names no single synced record goes to
  the connection.

`null`, or no `notifications` at all, means the call didn't look: what it
raised before stays as it is. A list, even empty, is all that holds now: a
condition the same call raised before and left out is over. One whose entry
was dropped (below) was returned all the same, so it stays as it was.

Only a call that succeeded raises anything. Nothing here fails the call: an
entry that isn't well formed, names a kind the manifest doesn't declare,
repeats one already returned or comes past the first `MAX_PER_CALL` is
dropped with a log line.
"""
from __future__ import annotations

import logging
import re
from typing import Annotated, Any, Literal, NamedTuple

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account_connection_link import AccountConnectionLink
from app.models.plugin_connection import PluginConnection
from app.models.transaction import Transaction
from app.plugins.manifest import KEY_PATTERN, Manifest
from app.plugins.manifest import Text as ManifestText
from app.services import notification_service
from app.services.notification_service import PluginNotice
from app.services.workspace_status_service import hold_active

logger = logging.getLogger(__name__)

#: The most notifications one call raises; the rest are dropped.
MAX_PER_CALL = 20
#: The longest text, per language.
MAX_TEXT = 300
MAX_KEY = 100
MAX_LANGUAGES = 20
#: Control characters, line breaks included: a space in a line of text.
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f]")
#: What never shows: zero-width spaces, direction-changing marks and halves
#: of a pair of UTF-16 surrogates, which no stored JSON should hold. Not the
#: joiners (U+200C, U+200D), which scripts and emoji need.
_INVISIBLE = re.compile("[\u200b\u200e\u200f\u202a-\u202e\u2060-\u2069\ufeff\ud800-\udfff]")


def _line(value: str) -> str:
    return " ".join(_INVISIBLE.sub("", _CONTROL.sub(" ", value)).split())


def _stored_as_is(value: str) -> str:
    """An id held whole: one with a character that can't be stored is dropped, not changed."""
    if _CONTROL.search(value) or _INVISIBLE.search(value):
        raise ValueError("holds a character that can't be stored")
    return value


def _one_line(text: dict[str, str]) -> dict[str, str]:
    shown = {}
    for locale, value in text.items():
        line = _line(value)
        if not line:
            raise ValueError("text can't be blank")
        shown[locale] = line if len(line) <= MAX_TEXT else line[: MAX_TEXT - 1].rstrip() + "…"
    return shown


#: As the manifest's text (plain, or per language with `en`), on one short line.
Text = Annotated[ManifestText, Field(min_length=1, max_length=MAX_LANGUAGES), AfterValidator(_one_line)]
ExternalId = Annotated[str, Field(min_length=1, max_length=255), AfterValidator(_stored_as_is)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Link(_Model):
    connection: Literal[True] | None = None
    account: ExternalId | None = None
    transaction: ExternalId | None = None

    @model_validator(mode="after")
    def _one(self) -> Link:
        if sum(value is not None for value in (self.connection, self.account, self.transaction)) != 1:
            raise ValueError("a link names one thing: the connection, an account or a transaction")
        return self


class Raised(_Model):
    kind: str = Field(pattern=KEY_PATTERN)
    key: Annotated[str, Field(min_length=1, max_length=MAX_KEY), AfterValidator(_stored_as_is)]
    text: Text
    link: Link | None = None


class Reported(NamedTuple):
    #: Each notification that can be raised, with whether it is an event.
    found: list[tuple[Raised, bool]]
    #: The kind and key of each entry dropped, None for one that can't be read.
    dropped: set[tuple[str | None, str | None]]


def _names(item: Any) -> tuple[str | None, str | None]:
    """The kind and key an entry gives, however wrong the rest of it is."""
    if not isinstance(item, dict):
        return None, None
    kind, key = item.get("kind"), item.get("key")
    return kind if isinstance(kind, str) else None, key if isinstance(key, str) else None


def parse(reply: Any, manifest: Manifest, *, where: str) -> Reported | None:
    """The notifications in a call's reply; None when it didn't look.

    `where` names the call in log lines (plugin, connection and method)."""
    items = reply.get("notifications") if isinstance(reply, dict) else None
    if items is None:
        return None
    if not isinstance(items, list):
        logger.warning("%s: notifications must be a list; nothing was raised or ended", where)
        return None
    dropped = {_names(item) for item in items[MAX_PER_CALL:]}
    if len(items) > MAX_PER_CALL:
        logger.warning("%s: %d notifications past the first %d were dropped", where, len(items) - MAX_PER_CALL, MAX_PER_CALL)
    declared = {item.key: item for item in manifest.contributes.notifications}
    found: list[tuple[Raised, bool]] = []
    seen: set[tuple[str, str]] = set()
    for position, item in enumerate(items[:MAX_PER_CALL]):
        try:
            raised = Raised.model_validate(item)
        except ValidationError as exc:
            problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'entry'}: {e['msg']}" for e in exc.errors())
            logger.warning("%s: notification %d was dropped (%s)", where, position, problems)
            dropped.add(_names(item))
            continue
        spec = declared.get(raised.kind)
        if spec is None:
            logger.warning("%s: notification %d was dropped: the manifest declares no %s", where, position, raised.kind)
            dropped.add(_names(item))
            continue
        if (raised.kind, raised.key) in seen:
            logger.warning("%s: notification %d was dropped: %s %s came already", where, position, raised.kind, raised.key)
            continue
        seen.add((raised.kind, raised.key))
        found.append((raised, spec.mode == "event"))
    return Reported(found, dropped)


async def _target(session: AsyncSession, connection: PluginConnection, link: Link | None, where: str) -> dict[str, Any]:
    """Where opening it goes, as Securo's own ids; nothing for the connection."""
    if link is None or link.connection:
        return {}
    bank_id = connection.bank_connection_id
    # Only one record: an id two accounts both use leads to the connection.
    if link.account is not None and bank_id is not None:
        accounts = (
            await session.execute(
                select(AccountConnectionLink.account_id)
                .where(
                    AccountConnectionLink.workspace_id == connection.workspace_id,
                    AccountConnectionLink.connection_id == bank_id,
                    AccountConnectionLink.external_id == link.account,
                    # A match the person turned down names the wrong account.
                    AccountConnectionLink.status != "rejected",
                )
                .limit(2)
            )
        ).scalars().all()
        if len(accounts) == 1:
            return {"account_id": str(accounts[0])}
    elif link.transaction is not None and bank_id is not None:
        transactions = (
            await session.execute(
                select(Transaction.id)
                .where(
                    Transaction.workspace_id == connection.workspace_id,
                    Transaction.source_connection_id == bank_id,
                    Transaction.external_id == link.transaction,
                )
                .limit(2)
            )
        ).scalars().all()
        if len(transactions) == 1:
            return {"transaction_id": str(transactions[0])}
    logger.info("%s: a notification's link names no one record the connection synced; it leads to the connection", where)
    return {}


async def raise_from(
    session: AsyncSession, connection: PluginConnection, manifest: Manifest, source: str, reply: Any
) -> None:
    """Raise what a call that succeeded returned (in the caller's transaction, not committed).

    `source` names the call: `sync`, or `routine:<key>`."""
    where = f"{connection.plugin_id} connection {connection.id} {source}"
    reported = parse(reply, manifest, where=where)
    if reported is None:
        return
    # The workspace, then the connection, then what the caller wrote (a routine's
    # own row, say): a connection's removal locks in this order too, and any
    # other order deadlocks with it. A change to the plugin holds the workspace
    # alone.
    with session.no_autoflush:
        await hold_active(session, [connection.workspace_id])
        await session.execute(
            select(PluginConnection.id).where(PluginConnection.id == connection.id).with_for_update(key_share=True)
        )
    # What the caller wrote fails here, as its own error, not swallowed below.
    await session.flush()
    try:
        async with session.begin_nested():
            notices = [
                PluginNotice(
                    kind=raised.kind,
                    key=raised.key,
                    event=event,
                    data={"text": dict(raised.text), **await _target(session, connection, raised.link, where)},
                )
                for raised, event in reported.found
            ]
    except Exception:
        logger.exception("%s: couldn't read where its notifications lead; nothing was raised", where)
        return
    await notification_service.plugin_reported(
        session,
        connection,
        source=source,
        # Stored with each row: the manifest's names are checked, not cleaned.
        plugin={locale: _line(name)[:100] for locale, name in manifest.name.items()},
        notices=notices,
        conditions=[item.key for item in manifest.contributes.notifications if item.mode == "condition"],
        dropped=reported.dropped,
    )
