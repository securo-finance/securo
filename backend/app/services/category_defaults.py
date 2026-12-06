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
from importlib.resources import files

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


def localized_name(data: dict, lang: str) -> str:
    """Display name for `lang`: requested language, then English, then any
    available translation. Never raises on a partially-translated entry:
    a missing language must degrade to a readable name, not break seeding."""
    names = data["names"]
    fallback = names.get("en") or next(iter(names.values()))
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
