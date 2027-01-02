"""The plugin catalog: a static index, fetched only when someone opens it,
or when a screen shows an installed plugin's icon (ADR 0026).

The index is built outside Securo by an indexer that finds plugins by their
GitHub topic and pins each to the commit of a release. It may list several
releases of a plugin, each with its own minimum Securo version: the catalog
offers the newest one this Securo can run (ADR 0089). It carries
what the catalog shows (name, description, contents, stars, dates) and, per
plugin, where a copy of its manifest is and that copy's sha256. Listing the
catalog is that one request; a manifest is fetched only to plan an install
or update, from the index's own host, and is refused unless its sha256
matches. A plugin's README is copied there too and fetched, on the same
terms, only when someone opens that plugin; so are the notes of its releases,
also read to plan an install or update. Its icon, when it has one, is
copied there under its sha256 (`icons/<sha256>.png`) and fetched when a
browser asks Securo for it by that name: the content must hash to the name.
A few are kept in memory by that name, as READMEs are.
Requests never follow redirects and are capped in size.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar, Literal
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, ValidatorFunctionWrapHandler, field_validator

from app.models.workspace import WORKSPACE_KINDS
from app.core.app_version import securo_version
from app.core.config import get_settings
from app.plugins.logos import content_type as image_type
from app.plugins.manifest import (
    AGENT_KINDS,
    CODE_KINDS,
    DATA_KINDS,
    UI_KINDS,
    ID_PATTERN,
    REPOSITORY_PATTERN,
    VERSION_PATTERN,
    Manifest,
    Text,
    parse_manifest,
    version_tuple,
)

logger = logging.getLogger(__name__)

_TIMEOUT = 10.0
_MAX_INDEX_BYTES = 4 << 20
MAX_MANIFEST_BYTES = 2 << 20
MAX_README_BYTES = 256 << 10
_MAX_RELEASE_NOTES_BYTES = 256 << 10
MAX_ARCHIVE_BYTES = 20 << 20
MAX_ICON_BYTES = 64 << 10
_MANIFEST_CACHE_SIZE = 256
#: Icons kept in memory: at 64 KB each, 4 MB at most.
_ICON_CACHE_SIZE = 64
#: An icon's file name in the catalog: its sha256 and what it is.
ICON_NAME = re.compile(r"[0-9a-f]{64}\.(?:png|webp)")
#: Longest icon path an index entry takes, as every other copy's path.
_ICON_PATH_MAX = 512

def supported_contributions(runner_ready: bool | None = None) -> frozenset[str]:
    """What this instance can apply. Plugins with anything else are listed but
    can't be installed: code needs a plugin runner to run in."""
    if runner_ready is None:
        from app.plugins import runner

        runner_ready = runner.configured()
    base = DATA_KINDS | UI_KINDS
    from app.agents.config import get_agent_settings

    if get_agent_settings().enabled:
        # MCP servers are used by the agents: with agents off they'd do nothing.
        base = base | AGENT_KINDS
    return base | CODE_KINDS if runner_ready else base


class PluginIndexError(Exception):
    """The catalog or a manifest couldn't be fetched or isn't valid."""


#: Where a plugin offered here comes from: the public catalog, or a folder on the server.
Source = Literal["catalog", "local"]


class PluginEntry(BaseModel):
    """One plugin as it is offered here, wherever it comes from."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    source: ClassVar[Source]

    id: str = Field(pattern=ID_PATTERN)
    repository: str | None = Field(default=None, pattern=REPOSITORY_PATTERN)
    release: str = Field(min_length=1, max_length=64)
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    name: Text
    description: Text
    version: str = Field(pattern=VERSION_PATTERN)
    license: str = Field(min_length=2, max_length=64)
    min_securo_version: str = Field(pattern=VERSION_PATTERN)
    contributes: dict[str, int] = Field(description="How many items of each kind the plugin brings.")
    locales: list[str] = []
    topics: list[str] = []
    stars: int = Field(default=0, ge=0)
    stars_7d: int = Field(default=0, ge=0, description="Stars gained in the last 7 days.")
    added_at: datetime | None = None
    updated_at: datetime | None = None
    revoked: bool = False
    revoked_reason: str | None = Field(default=None, max_length=500)
    workspaces: list[str] = Field(
        default_factory=lambda: list(WORKSPACE_KINDS), description="The workspace types it's meant for."
    )
    newer_version: str | None = Field(
        default=None, description="A newer release this Securo can't run yet (set by Securo, never by the index)."
    )
    newer_min_securo_version: str | None = Field(default=None, description="The Securo that newer release needs.")

    @property
    def owner(self) -> str:
        """Whose it is: the repository's owner, or without one the first half of its id."""
        return self.repository.rstrip("/").split("/")[-2] if self.repository else self.id.split("/")[0]

    @property
    def requires_runner(self) -> bool:
        """Whether this plugin ships code and needs the plugin runner."""
        return bool({k for k, c in self.contributes.items() if c} & CODE_KINDS)

    def is_supported(self, *, runner_ready: bool | None = None) -> bool:
        """Everything it contributes is something this Securo can apply.

        A plugin that ships code needs the runner whatever it contributes: a
        code report runs there too.
        """
        if runner_ready is None:
            from app.plugins import runner

            runner_ready = runner.configured()
        if self.requires_runner and not runner_ready:
            return False
        return {kind for kind, count in self.contributes.items() if count} <= supported_contributions(runner_ready)

    @property
    def supported(self) -> bool:
        """Everything it contributes is something this Securo can apply."""
        return self.is_supported()

    @property
    def compatible(self) -> bool:
        return is_compatible(self.min_securo_version)

    def fits(self, workspace_kind: str) -> bool:
        """It's meant for workspaces of this type."""
        return workspace_kind in self.workspaces


class IndexEntry(PluginEntry):
    """One release of a plugin as the index describes it, with where the index keeps its copies."""

    source: ClassVar[Source] = "catalog"

    repository: str = Field(pattern=REPOSITORY_PATTERN)
    manifest: str = Field(min_length=1, max_length=512, description="The manifest copy, relative to the index.")
    readme: str | None = Field(default=None, max_length=512, description="The README copy, relative to the index.")
    readme_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    release_notes: str | None = Field(
        default=None, max_length=512, description="What each of the plugin's releases changed, relative to the index."
    )
    release_notes_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    icon: str | None = Field(default=None, max_length=_ICON_PATH_MAX, description="The icon copy, relative to the index.")
    archive: str | None = Field(
        default=None, max_length=512, description="The release's source tarball, relative to the index (plugins with code)."
    )
    archive_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @field_validator("icon", mode="before")
    @classmethod
    def _an_unusable_icon_costs_the_icon_only(cls, value: object) -> object:
        """An icon is decoration: one Securo can't serve never takes its plugin down with it.

        The field used to be unknown to the model, so any value in it was ignored. Now that
        it's read, a value the entry can't hold has to leave the entry valid: otherwise one
        bad icon in the catalog hides a whole plugin from it.
        """
        if value is None or (isinstance(value, str) and len(value) <= _ICON_PATH_MAX):
            return value
        logger.warning("Ignoring an unusable icon in a plugin index entry: %s", str(value)[:200])
        return None

    @field_validator("release_notes", "release_notes_sha256", mode="wrap")
    @classmethod
    def _unusable_release_notes_cost_the_notes_only(
        cls, value: object, handler: ValidatorFunctionWrapHandler
    ) -> str | None:
        """Read since #2455, and ignored before: as with an icon, a value that can't be used hides no plugin."""
        try:
            return handler(value)
        except ValidationError:
            logger.warning("Ignoring unusable release notes in a plugin index entry: %s", str(value)[:200])
            return None

    @property
    def icon_name(self) -> str | None:
        """The icon's file name in the catalog, when the index names its copy by its sha256."""
        folder, _, name = (self.icon or "").partition("/")
        return name if folder == "icons" and ICON_NAME.fullmatch(name) else None

    @property
    def requires_runner(self) -> bool:
        """Its archive in the catalog says it has code, whatever it contributes: a code report runs there too."""
        return bool(self.archive) or super().requires_runner


class ReleaseNotes(BaseModel):
    """What one release of a plugin changed, in its author's words."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    version: str = Field(pattern=VERSION_PATTERN, max_length=32)
    release: str = Field(min_length=1, max_length=255, description="The release's tag.")
    published_at: datetime | None = None
    notes: str = Field(description="Markdown; empty when the author wrote none.")


def http_client() -> httpx.AsyncClient:
    """The client every catalog request goes through (tests swap it)."""
    return httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False)


async def _get(client: httpx.AsyncClient, url: str, limit: int) -> bytes:
    try:
        async with client.stream("GET", url) as response:
            if response.status_code != 200:
                raise PluginIndexError(f"{url} answered {response.status_code}")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > limit:
                    raise PluginIndexError(f"{url} is larger than {limit} bytes")
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise PluginIndexError(f"{url} couldn't be fetched: {exc.__class__.__name__}") from exc
    return bytes(body)


#: Fields of an entry only Securo fills in: dropped from the index before it's read.
_SET_BY_SECURO = frozenset({"newer_version", "newer_min_securo_version"})


async def fetch_releases(client: httpx.AsyncClient) -> dict[str, list[IndexEntry]]:
    """Every release the catalog lists, by plugin id. An entry that isn't valid is skipped, not fatal."""
    try:
        data = json.loads(await _get(client, get_settings().plugins_index_url, _MAX_INDEX_BYTES))
    except ValueError as exc:
        raise PluginIndexError("the plugin index isn't JSON") from exc
    if not isinstance(data, dict) or not isinstance(data.get("plugins"), list):
        raise PluginIndexError("the plugin index has no plugin list")
    releases: dict[str, list[IndexEntry]] = {}
    for raw in data["plugins"]:
        if isinstance(raw, dict):  # what's newer is Securo's to say: the index never sets it
            raw = {key: value for key, value in raw.items() if key not in _SET_BY_SECURO}
        try:
            entry = IndexEntry.model_validate(raw)
        except ValidationError:
            logger.warning("Skipping an invalid plugin index entry: %s", str(raw)[:200])
            continue
        listed = releases.setdefault(entry.id, [])
        if all(other.version != entry.version for other in listed):  # the first copy of a version wins
            listed.append(entry)
    return releases


def offered(releases: list[IndexEntry]) -> IndexEntry:
    """The release the catalog offers: the newest this Securo can run, else the newest of all.

    When a newer release needs a newer Securo, the one offered says so, so the
    catalog can tell what upgrading would bring. Revoking is for the whole
    plugin: one revoked release revokes the one offered, whichever it is.
    """
    newest_first = sorted(releases, key=lambda entry: version_tuple(entry.version), reverse=True)
    newest = newest_first[0]
    runs = next((entry for entry in newest_first if entry.compatible), None)
    chosen = newest if runs is None else runs
    update: dict[str, object] = {}
    if chosen is not newest:
        update |= {"newer_version": newest.version, "newer_min_securo_version": newest.min_securo_version}
    revoked = next((entry for entry in newest_first if entry.revoked), None)
    if revoked is not None and not chosen.revoked:
        update |= {"revoked": True, "revoked_reason": revoked.revoked_reason}
    return chosen.model_copy(update=update) if update else chosen


async def fetch_index(client: httpx.AsyncClient) -> list[IndexEntry]:
    """The catalog's plugins, each at the release it offers this Securo."""
    return [offered(releases) for releases in (await fetch_releases(client)).values()]


_manifests: dict[str, Manifest] = {}
_readmes: dict[str, str] = {}
_release_notes: dict[str, list[ReleaseNotes]] = {}


def _on_index_host(entry: IndexEntry, path: str, what: str) -> str:
    """The URL of a copy the index points at: on the index's own host, nowhere else."""
    index_url = get_settings().plugins_index_url
    try:
        url = urljoin(index_url, path)
        index, target = urlsplit(index_url), urlsplit(url)
    except ValueError as exc:
        raise PluginIndexError(f"{entry.id}: its {what} has no usable address") from exc
    if (target.scheme, target.netloc) != (index.scheme, index.netloc):
        raise PluginIndexError(f"{entry.id}: its {what} isn't on the catalog's host")
    return url


def manifest_url(entry: IndexEntry) -> str:
    return _on_index_host(entry, entry.manifest, "manifest")


def _remember(cache: dict, key: str, value, size: int = _MANIFEST_CACHE_SIZE) -> None:
    if len(cache) >= size:
        cache.pop(next(iter(cache)))
    cache[key] = value


async def fetch_manifest(client: httpx.AsyncClient, entry: IndexEntry) -> Manifest:
    """The manifest the index pins: its sha256 must match, and it must be that plugin."""
    manifest = _manifests.get(entry.manifest_sha256)  # addressed by content: a hit can't be stale
    if manifest is None:
        body = await _get(client, manifest_url(entry), MAX_MANIFEST_BYTES)
        if hashlib.sha256(body).hexdigest() != entry.manifest_sha256:
            raise PluginIndexError(f"{entry.id}: the manifest doesn't match the catalog's checksum")
        try:
            manifest = parse_manifest(json.loads(body))
        except ValueError as exc:
            reason = exc.errors()[0]["msg"] if isinstance(exc, ValidationError) else "not JSON"
            raise PluginIndexError(f"{entry.id}: invalid manifest ({str(reason).removeprefix('Value error, ')})") from exc
        _remember(_manifests, entry.manifest_sha256, manifest)
    # Checked on every read: another entry may point at content already cached.
    if (manifest.id, manifest.repository, manifest.version) != (entry.id, entry.repository, entry.version):
        raise PluginIndexError(f"{entry.id}: the manifest isn't the plugin the catalog lists")
    return manifest


async def fetch_readme(client: httpx.AsyncClient, entry: IndexEntry) -> str | None:
    """The plugin's README as Markdown, if the index has one; its sha256 must match."""
    if not entry.readme or not entry.readme_sha256:
        return None
    if entry.readme_sha256 in _readmes:
        return _readmes[entry.readme_sha256]
    body = await _get(client, _on_index_host(entry, entry.readme, "README"), MAX_README_BYTES)
    if hashlib.sha256(body).hexdigest() != entry.readme_sha256:
        raise PluginIndexError(f"{entry.id}: the README doesn't match the catalog's checksum")
    try:
        readme = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PluginIndexError(f"{entry.id}: the README isn't UTF-8") from exc
    _remember(_readmes, entry.readme_sha256, readme)
    return readme


async def fetch_release_notes(client: httpx.AsyncClient, entry: IndexEntry) -> list[ReleaseNotes]:
    """What each release of the plugin changed, if the index has it; its sha256 must match.

    A release that isn't valid is skipped, and the first copy of a version wins, as with index entries."""
    if not entry.release_notes or not entry.release_notes_sha256:
        return []
    if entry.release_notes_sha256 in _release_notes:
        return _release_notes[entry.release_notes_sha256]
    url = _on_index_host(entry, entry.release_notes, "release notes")
    body = await _get(client, url, _MAX_RELEASE_NOTES_BYTES)
    if hashlib.sha256(body).hexdigest() != entry.release_notes_sha256:
        raise PluginIndexError(f"{entry.id}: the release notes don't match the catalog's checksum")
    try:
        listed = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise PluginIndexError(f"{entry.id}: the release notes aren't JSON") from exc
    if not isinstance(listed, list):
        raise PluginIndexError(f"{entry.id}: the release notes aren't a list")
    by_version: dict[str, ReleaseNotes] = {}
    for raw in listed:
        try:
            release = ReleaseNotes.model_validate(raw)
        except ValidationError:
            logger.warning("%s: skipping an invalid release's notes: %s", entry.id, str(raw)[:200])
            continue
        by_version.setdefault(release.version, release)
    notes = list(by_version.values())
    _remember(_release_notes, entry.release_notes_sha256, notes)
    return notes


@dataclass(frozen=True)
class Icon:
    """A plugin's icon, as the catalog's copy holds it."""

    content_type: str
    data: bytes


_icons: dict[str, Icon] = {}


async def fetch_icon(client: httpx.AsyncClient, name: str) -> Icon:
    """An icon by its file name in the catalog: `<sha256>.png` or `.webp`.

    The name is all it takes to find and check it: it's fetched from
    `icons/` beside the index, and refused unless it hashes to that name and
    is a small PNG or WebP.
    """
    if not ICON_NAME.fullmatch(name):
        raise PluginIndexError("not an icon's name")
    if name in _icons:  # addressed by content: a hit can't be stale
        return _icons[name]
    body = await _get(client, urljoin(get_settings().plugins_index_url, f"icons/{name}"), MAX_ICON_BYTES)
    if hashlib.sha256(body).hexdigest() != name.partition(".")[0]:
        raise PluginIndexError(f"icon {name} doesn't match its checksum")
    kind = image_type(body)
    if kind is None:
        raise PluginIndexError(f"icon {name} isn't a PNG or WebP image")
    icon = Icon(content_type=kind, data=body)
    _remember(_icons, name, icon, _ICON_CACHE_SIZE)
    return icon


#: The last archive fetched, by checksum: an install reads it for the runner
#: and again for the logos in it, one right after the other.
_last_archive: tuple[str, bytes] | None = None


async def fetch_archive(client: httpx.AsyncClient, entry: IndexEntry) -> tuple[bytes, str]:
    """The source tarball of a plugin with code, and its sha256, checked against the index."""
    global _last_archive
    if not entry.archive or not entry.archive_sha256:
        raise PluginIndexError(f"{entry.id}: the catalog has no copy of its code")
    if _last_archive is not None and _last_archive[0] == entry.archive_sha256:
        return _last_archive[1], entry.archive_sha256
    body = await _get(client, _on_index_host(entry, entry.archive, "code"), MAX_ARCHIVE_BYTES)
    if hashlib.sha256(body).hexdigest() != entry.archive_sha256:
        raise PluginIndexError(f"{entry.id}: the code doesn't match the catalog's checksum")
    _last_archive = (entry.archive_sha256, body)
    return body, entry.archive_sha256


def is_compatible(min_securo_version: str) -> bool:
    """This Securo is at least that version (unknown counts as yes)."""
    running = securo_version()
    return running is None or version_tuple(running) >= version_tuple(min_securo_version)
