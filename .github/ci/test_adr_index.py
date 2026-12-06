"""Tests for adr_index.py, run in CI next to the check itself.

python3 .github/ci/test_adr_index.py
"""

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import adr_index  # noqa: E402

README = """# Architecture decision records

Prose stays as written.

## Index

{start}
{index}
{end}

Text after the index stays too.
"""


def adr(number: str, title: str, status: str = "Accepted") -> str:
    return f"# {number}. {title}\n\n- Status: {status}\n- Date: 2026-12-06\n\n## Context\n\nWhy.\n"


class AdrIndexTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.write("0000-template.md", adr("NNNN", "Title in a few words"))
        self.write("0001-first.md", adr("0001", "Record decisions"))
        self.write(
            "0002-files.md",
            adr("0002", "Files go through a provider", "Superseded by [0003](0003-s3.md)"),
        )
        self.write("0003-s3.md", adr("0003", "Files can live in a bucket"))
        self.write_readme("| stale |")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, name: str, text: str) -> None:
        (self.dir / name).write_text(text, encoding="utf-8")

    def write_readme(self, index: str) -> None:
        text = README.format(start=adr_index.START, index=index, end=adr_index.END)
        self.write("README.md", text)

    def readme(self) -> str:
        return (self.dir / "README.md").read_text(encoding="utf-8")

    def run_main(self, *argv: str) -> tuple[int, str]:
        err = io.StringIO()
        with redirect_stderr(err):
            code = adr_index.main(list(argv), adr_dir=self.dir)
        return code, err.getvalue()

    def test_writes_rows_from_titles_and_marks_superseded(self) -> None:
        self.assertEqual(self.run_main()[0], 0)
        self.assertIn(
            "| ADR | Decision |\n|-----|----------|\n"
            "| [0001](0001-first.md) | Record decisions |\n"
            "| [0002](0002-files.md) | Files go through a provider (superseded by 0003) |\n"
            "| [0003](0003-s3.md) | Files can live in a bucket |\n",
            self.readme(),
        )
        self.assertNotIn("stale", self.readme())
        self.assertNotIn("0000", self.readme())

    def test_leaves_text_outside_the_markers_alone(self) -> None:
        self.run_main()
        text = self.readme()
        self.assertTrue(
            text.startswith("# Architecture decision records\n\nProse stays as written.\n")
        )
        self.assertTrue(text.endswith(f"{adr_index.END}\n\nText after the index stays too.\n"))

    def test_check_fails_on_a_stale_index_and_passes_once_written(self) -> None:
        code, err = self.run_main("--check")
        self.assertEqual(code, 1)
        self.assertIn("out of date", err)
        self.assertIn("| stale |", self.readme(), "--check must not write")
        self.run_main()
        self.assertEqual(self.run_main("--check"), (0, ""))

    def test_check_fails_on_a_new_adr_missing_from_the_index(self) -> None:
        self.run_main()
        self.write("0004-new.md", adr("0004", "A new decision"))
        self.assertEqual(self.run_main("--check")[0], 1)

    def test_check_fails_on_a_hand_edited_row(self) -> None:
        self.run_main()
        self.write(
            "README.md",
            self.readme().replace("Record decisions", "Record decisions, typed by hand"),
        )
        self.assertEqual(self.run_main("--check")[0], 1)

    def test_two_adrs_with_the_same_number_fail(self) -> None:
        self.write("0003-other.md", adr("0003", "Another decision"))
        code, err = self.run_main("--check")
        self.assertEqual(code, 1)
        self.assertIn("ADR 0003 is used twice", err)

    def test_title_number_must_match_the_file_name(self) -> None:
        self.write("0004-new.md", adr("0042", "A copied title"))
        code, err = self.run_main("--check")
        self.assertEqual(code, 1)
        self.assertIn("the title says 0042, the file name says 0004", err)

    def test_missing_markers_fail(self) -> None:
        self.write("README.md", "# Architecture decision records\n\n| ADR | Decision |\n")
        code, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("markers", err)

    def test_the_repository_index_is_up_to_date(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err):
            code = adr_index.main(["--check"])
        self.assertEqual(code, 0, err.getvalue())


if __name__ == "__main__":
    unittest.main()
