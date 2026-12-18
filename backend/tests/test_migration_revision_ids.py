"""The migrations stay one numbered line (ADR 0010).

Two branches can each add a migration with the same next number under
different file names. Git merges them without a conflict, but Alembic keeps
only one of the two revisions with that id, so the other one never runs and
its columns are never created. Alembic only warns about it, so this test reads
the files themselves instead of going through Alembic's revision map, which
has already dropped the duplicate.
"""

import re
from collections import Counter
from pathlib import Path

VERSIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"

_ASSIGNMENT = r"^{name}\s*(?::[^=\n]*)?=\s*(?P<value>None|[\"'](?P<id>[^\"']+)[\"'])"
_REVISION = re.compile(_ASSIGNMENT.format(name="revision"), re.MULTILINE)
_DOWN_REVISION = re.compile(_ASSIGNMENT.format(name="down_revision"), re.MULTILINE)


def _read_revisions(versions: Path) -> list[tuple[str, str, str | None]]:
    """(file name, revision, down_revision) for every migration file."""
    revisions = []
    for path in sorted(versions.glob("*.py")):
        source = path.read_text(encoding="utf-8")
        revision = _REVISION.search(source)
        down = _DOWN_REVISION.search(source)
        assert revision and revision.group("id"), f"{path.name} has no revision id"
        assert down, f"{path.name} has no down_revision"
        revisions.append((path.name, revision.group("id"), down.group("id")))
    return revisions


def _problems(revisions: list[tuple[str, str, str | None]]) -> list[str]:
    problems = []
    counts = Counter(revision for _, revision, _ in revisions)
    for revision, count in sorted(counts.items()):
        if count > 1:
            files = [name for name, rev, _ in revisions if rev == revision]
            problems.append(
                f"revision {revision!r} is used by {count} files: {', '.join(files)}; "
                "renumber the newer one after the current head"
            )
    for name, revision, _ in revisions:
        if not name.startswith(f"{revision}_"):
            problems.append(
                f"{name} declares revision {revision!r}; the file name must start with it"
            )
    known = set(counts)
    pointed_at = {down for _, _, down in revisions if down is not None}
    for name, _, down in revisions:
        if down is not None and down not in known:
            problems.append(f"{name} points at missing revision {down!r}")
    parents = Counter(down for _, _, down in revisions)
    for down, count in sorted(parents.items(), key=lambda item: str(item[0])):
        if count > 1:
            files = [name for name, _, d in revisions if d == down]
            problems.append(f"{count} migrations branch from {down!r}: {', '.join(files)}")
    heads = sorted(known - pointed_at)
    if len(heads) != 1:
        problems.append(f"expected one head, found {heads}")
    return problems


def test_migrations_form_one_line_of_unique_revisions():
    assert _problems(_read_revisions(VERSIONS)) == []


def test_two_files_with_the_same_revision_are_reported(tmp_path):
    template = 'revision = "{rev}"\ndown_revision = {down}\n'
    (tmp_path / "001_first.py").write_text(template.format(rev="001", down="None"))
    (tmp_path / "002_hide_rows.py").write_text(template.format(rev="002", down='"001"'))
    (tmp_path / "002_income_flag.py").write_text(
        'revision: str = "002"\ndown_revision: Union[str, None] = "001"\n'
    )

    problems = _problems(_read_revisions(tmp_path))

    assert any("revision '002' is used by 2 files" in p for p in problems)
    assert any("2 migrations branch from '001'" in p for p in problems)
