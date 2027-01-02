"""Plugins in folders on the server, next to the public catalog (`PLUGINS_LOCAL_DIR`).

Each direct subfolder with a `securo-plugin.json` is a plugin. A folder has no
release to pin, so it is known by its contents: a hash of every file stands
where a commit does for a catalog plugin, and any edit makes another one.

A folder is read once, into memory. Its id, its manifest and the archive the
runner gets all come from that read, so an edit halfway through can't mix two
versions, and what the owner agreed to is what is installed. Links are never
followed, and names that start with a dot are left out: a folder someone works
in holds `.git`, `.venv` and maybe a `.env` with secrets.

Nothing here reaches the network, and with no directory set nothing is read.
"""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import json
import logging
import os
import stat
import tarfile
from collections.abc import Callable
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path, PurePosixPath
from typing import Any, ClassVar

from pydantic import Field, SkipValidation, ValidationError

from app.core.config import get_settings
from app.plugins import logos, package_files, scripts
from app.plugins.index import (
    MAX_ARCHIVE_BYTES,
    MAX_ICON_BYTES,
    MAX_MANIFEST_BYTES,
    MAX_README_BYTES,
    PluginEntry,
    Source,
)
from app.plugins.logos import content_type as image_type
from app.plugins.manifest import ALL_KINDS, Manifest, parse_manifest

logger = logging.getLogger(__name__)

MANIFEST_FILE = "securo-plugin.json"
#: The names the public indexer looks for, in its order.
README_NAMES = ("README.md", "readme.md", "Readme.md")
ICON_NAMES = ("icon.png", "icon.webp")
#: As many as the runner unpacks.
MAX_FILES = 10_000
_SKIPPED = frozenset({"__pycache__"})
#: Everything in the archive sits under one folder, as in a release tarball; the runner drops it.
_TOP = "plugin"


class LocalPluginError(Exception):
    """The folder can't be used as a plugin; the message says why."""


@dataclass(frozen=True)
class File:
    data: bytes
    executable: bool


@dataclass(frozen=True)
class LocalPlugin:
    """One plugin folder, as it was when it was read."""

    folder: str
    manifest: Manifest
    files: dict[str, File]
    """Every file it holds, by its path in the folder."""

    @cached_property
    def content_id(self) -> str:
        """A hash of the paths and contents, as long as a commit's: it goes wherever a commit goes."""
        digest = hashlib.sha256()
        for path, file in sorted(self.files.items()):
            name = path.encode()
            digest.update(b"%d:%b:%d:%d:" % (len(name), name, file.executable, len(file.data)))
            digest.update(file.data)
        return digest.hexdigest()[:40]

    @property
    def manifest_sha256(self) -> str:
        return hashlib.sha256(self.files[MANIFEST_FILE].data).hexdigest()

    @property
    def readme(self) -> str | None:
        file = next((self.files[name] for name in README_NAMES if name in self.files), None)
        if file is None or len(file.data) > MAX_README_BYTES:
            return None
        try:
            return file.data.decode("utf-8")
        except UnicodeDecodeError:
            return None

    @property
    def icon(self) -> bytes | None:
        file = next((self.files[name] for name in ICON_NAMES if name in self.files), None)
        if file is None or len(file.data) > MAX_ICON_BYTES or image_type(file.data) is None:
            return None
        return file.data

    def archive(self) -> bytes:
        """The folder as a release tarball: the same contents always give the same bytes."""
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            for path, file in sorted(self.files.items()):
                info = tarfile.TarInfo(f"{_TOP}/{path}")
                info.size = len(file.data)
                info.mode = 0o755 if file.executable else 0o644
                tar.addfile(info, io.BytesIO(file.data))
        return gzip.compress(buffer.getvalue(), mtime=0)


def _described(manifest: Manifest) -> dict[str, Any]:
    """What the list says of a plugin, as the indexer reads it from a manifest."""
    return {
        "id": manifest.id,
        "repository": manifest.repository,
        "release": f"v{manifest.version}",
        "name": manifest.name,
        "description": manifest.description,
        "version": manifest.version,
        "license": manifest.license,
        "min_securo_version": manifest.min_securo_version,
        "contributes": {
            kind: count for kind in sorted(ALL_KINDS) if (count := len(getattr(manifest.contributes, kind)))
        },
        "workspaces": list(manifest.workspaces),
    }


class LocalEntry(PluginEntry):
    """A plugin folder as it is offered: what the catalog says of a plugin, read from the folder itself."""

    source: ClassVar[Source] = "local"

    plugin: SkipValidation[LocalPlugin] = Field(exclude=True, repr=False)

    @classmethod
    def of(cls, plugin: LocalPlugin) -> LocalEntry:
        return cls(
            commit=plugin.content_id, manifest_sha256=plugin.manifest_sha256, plugin=plugin,
            **_described(plugin.manifest),
        )

    @property
    def requires_runner(self) -> bool:
        return self.plugin.manifest.has_code


class MissingEntry(PluginEntry):
    """A local copy a workspace has installed whose folder is gone, or can't be used now.

    Known only by what was installed: it is listed so it can still be turned
    off or removed, and there is nothing to install it from.
    """

    source: ClassVar[Source] = "local"

    has_code: bool = Field(exclude=True)

    @classmethod
    def of(cls, commit: str, manifest: Manifest) -> MissingEntry:
        checksum = hashlib.sha256(manifest.model_dump_json().encode()).hexdigest()
        return cls(commit=commit, manifest_sha256=checksum, has_code=manifest.has_code, **_described(manifest))

    @property
    def requires_runner(self) -> bool:
        return self.has_code


@dataclass(frozen=True)
class Problem:
    """A folder that looks like a plugin and can't be offered, and why."""

    folder: str | None
    """Its name; None when it's the whole directory that can't be read."""
    reason: str


@dataclass(frozen=True)
class LocalPlugins:
    plugins: list[LocalPlugin]
    problems: list[Problem]

    def get(self, plugin_id: str) -> LocalPlugin | None:
        return next((p for p in self.plugins if p.manifest.id == plugin_id), None)


async def read_all() -> LocalPlugins:
    """Every plugin folder as it is now; nothing at all when no directory is set."""
    directory = get_settings().plugins_local_dir.strip()
    if not directory:
        return LocalPlugins([], [])
    return await asyncio.to_thread(_read_directory, Path(directory))


def _read_directory(directory: Path) -> LocalPlugins:
    try:
        entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
    except OSError as exc:
        logger.warning("The local plugins directory can't be read: %s", exc)
        return LocalPlugins([], [Problem(None, f"the directory can't be read ({exc.strerror})")])
    plugins: dict[str, LocalPlugin] = {}
    problems: list[Problem] = []
    for entry in entries:
        if entry.name.startswith("."):
            continue
        try:
            if entry.is_symlink():
                if entry.is_dir():
                    raise LocalPluginError("it's a link: put the folder itself here")
                continue
            if not entry.is_dir() or not os.path.lexists(os.path.join(entry.path, MANIFEST_FILE)):
                continue
            plugin = _read_folder(Path(entry.path))
            first = plugins.get(plugin.manifest.id)
            if first is not None:
                raise LocalPluginError(f"{plugin.manifest.id} is already the id of the folder {first.folder}")
            plugins[plugin.manifest.id] = plugin
        except LocalPluginError as exc:
            problems.append(Problem(entry.name, str(exc)))
        except OSError as exc:
            problems.append(Problem(entry.name, f"it can't be read ({exc.strerror})"))
    for problem in problems:
        logger.warning("Local plugin folder %s left out: %s", problem.folder, problem.reason)
    return LocalPlugins(list(plugins.values()), problems)


def _read_folder(folder: Path) -> LocalPlugin:
    files = _read_files(folder)
    if MANIFEST_FILE not in files:
        raise LocalPluginError(f"{MANIFEST_FILE} isn't a regular file")
    body = files[MANIFEST_FILE].data
    if len(body) > MAX_MANIFEST_BYTES:
        raise LocalPluginError(f"{MANIFEST_FILE} is larger than {MAX_MANIFEST_BYTES >> 20} MB")
    try:
        manifest = parse_manifest(json.loads(body))
    except ValidationError as exc:
        raise LocalPluginError(f"{MANIFEST_FILE}: {_first_error(exc)}") from exc
    except (ValueError, RecursionError) as exc:
        raise LocalPluginError(f"{MANIFEST_FILE} isn't valid JSON") from exc
    _check_named_files(manifest, files)
    plugin = LocalPlugin(folder.name, manifest, files)
    plugin.content_id  # noqa: B018 -- hashed here, in the thread that read it, and kept
    return plugin


def _check_named_files(manifest: Manifest, files: dict[str, File]) -> None:
    """Every file the manifest names is there and is what it should be.

    Installing checks them too. Said here, where someone is writing the
    plugin, it names the file: a script is often built, and not built yet.
    """
    kinds: list[tuple[str, dict[str, str], Callable[[str, bytes], dict[str, Any]]]] = [
        ("logo", dict(manifest.logos), logos.check),
        ("script", {key: script.path for key, script in manifest.view_scripts.items()}, scripts.check),
    ]
    for noun, paths, check in kinds:
        for key, path in paths.items():
            file = files.get(PurePosixPath(path).as_posix())
            if file is None:
                raise LocalPluginError(f"{noun} {key}: {path} isn't in the folder")
            if len(file.data) > package_files.MAX_FILE_BYTES:
                raise LocalPluginError(f"{noun} {key}: {path} is larger than {package_files.MAX_FILE_BYTES >> 10} KB")
            try:
                check(key, file.data)
            except package_files.PackageError as exc:
                raise LocalPluginError(str(exc)) from exc


def _first_error(exc: ValidationError) -> str:
    """The first thing wrong with the manifest, and where."""
    error = exc.errors()[0]
    where = ".".join(str(part) for part in error["loc"])
    message = str(error["msg"]).removeprefix("Value error, ")
    return f"{where}: {message}" if where else message


def _raise(error: OSError) -> None:
    raise error


def _read_files(folder: Path) -> dict[str, File]:
    files: dict[str, File] = {}
    total = 0
    for parent, folders, names in os.walk(folder, onerror=_raise, followlinks=False):
        folders[:] = sorted(f for f in folders if not _left_out(f))
        for name in sorted(names):
            if _left_out(name):
                continue
            path = Path(parent, name)
            file = _read_file(path, MAX_ARCHIVE_BYTES - total)
            if file is None:
                continue
            total += len(file.data)
            relative = path.relative_to(folder).as_posix()
            if not _is_text(relative):
                raise LocalPluginError("a file's name isn't UTF-8")
            files[relative] = file
            if len(files) > MAX_FILES:
                raise LocalPluginError(f"it has more than {MAX_FILES} files")
    return files


def _is_text(name: str) -> bool:
    """Python keeps the bytes of a name that isn't UTF-8 as lone surrogates, which nothing after this takes."""
    try:
        name.encode()
    except UnicodeEncodeError:
        return False
    return True


def _left_out(name: str) -> bool:
    return name.startswith(".") or name in _SKIPPED


def _read_file(path: Path, room: int) -> File | None:
    """The file, or None for a link or anything else that isn't a regular file.

    Checked on the open file, so what is checked is what is read; opened
    without blocking, so a pipe left in the folder can't hang the request.
    """
    if not stat.S_ISREG(path.lstat().st_mode):
        return None
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with open(descriptor, "rb") as source:
        mode = os.fstat(source.fileno()).st_mode
        if not stat.S_ISREG(mode):
            return None
        data = source.read(room + 1)
    if len(data) > room:
        raise LocalPluginError(f"it's larger than {MAX_ARCHIVE_BYTES >> 20} MB")
    return File(data, bool(mode & 0o111))
