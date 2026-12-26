"""Default category/group taxonomy seeded into new workspaces.

The data lives in app/data/default_categories.json so that supporting a
new language, or adding a new default category or group, is a data-only
change: add the entries there and every seeding and name-matching code
path picks them up.

Each entry has a stable internal key and the shape
``{"names": {lang: display_name}, "icon": ..., "color": ...}``; groups
also carry ``position``, categories carry ``group`` (the group's
internal key) and optionally ``treat_as_transfer``. Any entry may list
``aliases``: former display names that are matched but never seeded, so
workspaces created before a rename aren't given a duplicate.
"""

import json
import unicodedata
import uuid
from collections.abc import Iterable
from importlib.resources import files
from typing import Optional

# importlib.resources (rather than Path(__file__)) so the file is found in
# every install mode (editable, wheel, or zipped) as long as it's declared
# as package data (see [tool.setuptools.package-data] in pyproject.toml).
_taxonomy = json.loads(
    files("app").joinpath("data", "default_categories.json").read_text(encoding="utf-8")
)

DEFAULT_GROUPS: dict[str, dict] = _taxonomy["groups"]
DEFAULT_CATEGORIES: dict[str, dict] = _taxonomy["categories"]

# Maps category internal key -> group internal key
CATEGORY_TO_GROUP: dict[str, str] = {
    key: data["group"] for key, data in DEFAULT_CATEGORIES.items()
}


def localized_name(data: dict, lang: str | None) -> str:
    """Display name for `lang`: requested language, then English, then any
    available translation. Never raises on a partially-translated entry or a
    missing (`None`) language: it degrades to a readable name, not break seeding."""
    names = data["names"]
    fallback = names.get("en") or next(iter(names.values()))
    if not isinstance(lang, str):
        return str(fallback)
    normalized = lang.replace("_", "-")
    return str(names.get(lang, names.get(normalized, fallback)))


def name_variants(data: dict) -> set[str]:
    """Every name an existing entry may carry: each language's display
    name plus any former names listed under ``aliases``."""
    return set(data["names"].values()) | set(data.get("aliases", ()))


def normalize_category_name(name: str) -> str:
    """Canonicalize a category display name for cross-workspace matching."""
    return unicodedata.normalize("NFKC", name).strip().casefold()


VARIANT_TO_DEFAULT_KEY: dict[str, str] = {}
DEFAULT_KEY_TO_VARIANTS: dict[str, frozenset[str]] = {}
for _default_key, _default_data in DEFAULT_CATEGORIES.items():
    _normalized_variants = frozenset(
        normalize_category_name(variant) for variant in name_variants(_default_data)
    )
    DEFAULT_KEY_TO_VARIANTS[_default_key] = _normalized_variants
    for _variant_norm in _normalized_variants:
        VARIANT_TO_DEFAULT_KEY.setdefault(_variant_norm, _default_key)

GROUP_VARIANT_TO_DEFAULT_KEY: dict[str, str] = {}
for _group_key, _group_data in DEFAULT_GROUPS.items():
    for _group_variant in name_variants(_group_data):
        GROUP_VARIANT_TO_DEFAULT_KEY.setdefault(
            normalize_category_name(_group_variant), _group_key
        )


def default_category_key_for_name(name: str) -> Optional[str]:
    """Return the canonical default category key matching `name` in any locale/alias, if any."""
    return VARIANT_TO_DEFAULT_KEY.get(normalize_category_name(name))


def default_group_key_for_name(name: str) -> Optional[str]:
    """Return the canonical default category-group key matching `name` in any locale/alias, if any."""
    return GROUP_VARIANT_TO_DEFAULT_KEY.get(normalize_category_name(name))


def default_category_source_keys(
    rows: Iterable[tuple[uuid.UUID, Optional[str], Optional[str], bool, bool]],
) -> dict[str, str]:
    """Map canonical default category keys to category UUID strings for stamped default rows.

    Each tuple is `(id, source, source_key, is_system, is_hidden)`. Only rows with
    `source is None` (Securo's own defaults, never a plugin's contributed categories)
    are considered. Ties break deterministically: visible before hidden, system before
    custom, then lowest UUID string.
    """
    best: dict[str, tuple[tuple[bool, bool, str], str]] = {}
    for cid, source, source_key, is_system, is_hidden in rows:
        if source is not None or not source_key or source_key not in DEFAULT_CATEGORIES:
            continue
        cid_str = str(cid)
        rank = (bool(is_hidden), not bool(is_system), cid_str)
        current = best.get(source_key)
        if current is None or rank < current[0]:
            best[source_key] = (rank, cid_str)
    return {key: cid_str for key, (_, cid_str) in best.items()}


def default_group_source_keys(
    rows: Iterable[tuple[uuid.UUID, Optional[str], Optional[str], bool, bool]],
) -> dict[str, uuid.UUID]:
    """Map canonical default group keys to group UUIDs for stamped default rows.

    Same precedence rules as :func:`default_category_source_keys`.
    """
    best: dict[str, tuple[tuple[bool, bool, str], uuid.UUID]] = {}
    for gid, source, source_key, is_system, is_hidden in rows:
        if source is not None or not source_key or source_key not in DEFAULT_GROUPS:
            continue
        rank = (bool(is_hidden), not bool(is_system), str(gid))
        current = best.get(source_key)
        if current is None or rank < current[0]:
            best[source_key] = (rank, gid)
    return {key: gid for key, (_, gid) in best.items()}
