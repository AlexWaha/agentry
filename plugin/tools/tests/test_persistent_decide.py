"""`approve.py --decide` appends the option taken instead of asking to the decision
journal: one append-only markdown file under `.agentry/state/`, gitignored."""

# ruff: noqa: E402  (sys.path is extended before the sibling imports resolve)

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import unittest
import unittest.mock
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR.parent / "pipeline"))
sys.path.insert(0, str(TESTS_DIR))

import approvals
import approve
import state
import tmproot

TASK = "task-9600"
REPO = TESTS_DIR.parents[2]


class DecideCase(unittest.TestCase):

    def setUp(self):
        self.root = tmproot.sandbox(self, "persistent_decide_").resolve()
        self.journal = self.root / "decision-journal.md"
        for patcher in (
                unittest.mock.patch.object(approvals, "JOURNAL_PATH", self.journal),
                unittest.mock.patch.object(approvals, "APPROVALS_PATH", self.root / "approvals"),
                unittest.mock.patch.object(state, "now", return_value="2026-12-15T02:14:07Z")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def cli(self, *argv) -> tuple:
        out = io.StringIO()
        with unittest.mock.patch.object(sys, "argv", ["approve.py", *argv]), \
                contextlib.redirect_stdout(out):
            code = approve.main()
        return code, json.loads(out.getvalue())

    def decide(self, question="Keep the old key?", options=("Keep", "Drop"), chosen="Keep",
               why="Keeping it changes nothing for callers", task=TASK) -> tuple:
        argv = ["--decide", "--task", task, "--question", question, "--chosen", chosen,
                "--why", why]
        for option in options:
            argv += ["--option", option]
        return self.cli(*argv)


class JournalFormatTest(DecideCase):

    def test_an_entry_has_the_documented_shape_byte_for_byte(self):
        code, out = self.decide()
        self.assertEqual(0, code)
        self.assertTrue(out["ok"])
        self.assertEqual(
            "# Decision journal\n\n"
            "## 2026-12-15T02:14:07Z - task-9600 - Keep the old key?\n"
            "- Options: 1. Keep (chosen); 2. Drop\n"
            "- Chosen: Keep\n"
            "- Why: Keeping it changes nothing for callers\n\n",
            self.journal.read_text(encoding="utf-8"))

    def test_entries_are_appended_and_the_header_is_written_once(self):
        self.decide(question="First?")
        self.decide(question="Second?", options=("A", "B"), chosen="B", why="B is smaller")
        text = self.journal.read_text(encoding="utf-8")
        self.assertEqual(1, text.count("# Decision journal"))
        self.assertLess(text.index("First?"), text.index("Second?"))
        self.assertIn("- Options: 1. A; 2. B (chosen)", text)
        self.assertEqual(2, approvals.journal_entries())

    def test_the_lane_is_named_in_the_heading_when_there_is_one(self):
        with unittest.mock.patch.object(state, "LANE", "night"):
            self.decide()
        self.assertIn("- task-9600 - lane night - Keep the old key?",
                      self.journal.read_text(encoding="utf-8"))

    def test_every_text_is_one_line_and_at_most_500_characters(self):
        self.decide(why="line one\nline two\x1b[31m" + "x" * 600)
        why = [line for line in self.journal.read_text(encoding="utf-8").splitlines()
               if line.startswith("- Why: ")]
        self.assertEqual(1, len(why))
        self.assertNotIn("\x1b", why[0])
        self.assertLessEqual(len(why[0]) - len("- Why: "), approve.REASON_MAX)

    def test_decide_is_allowed_at_every_level(self):
        for level in approvals.LEVELS:
            with self.subTest(level=level):
                approvals.write(level)
                self.assertEqual(0, self.decide()[0])


class DecideRefusalTest(DecideCase):

    def assert_refused(self, result: tuple, word: str) -> None:
        code, out = result
        self.assertEqual(2, code)
        self.assertIn(word, out["error"])
        self.assertFalse(self.journal.exists(), "a refused call must not write")

    def test_a_chosen_option_that_is_not_listed_is_refused(self):
        self.assert_refused(self.decide(chosen="Maybe"), "--chosen")

    def test_a_bad_task_id_is_refused(self):
        self.assert_refused(self.decide(task="9600"), "--task")

    def test_a_missing_why_is_refused(self):
        self.assert_refused(self.decide(why=" "), "--why")

    def test_no_option_is_refused(self):
        self.assert_refused(self.decide(options=(), chosen="Keep"), "--option")

    def test_more_than_eight_options_are_refused(self):
        options = tuple(f"option {n}" for n in range(9))
        self.assert_refused(self.decide(options=options, chosen="option 0"), "at most 8")

    def test_eight_options_are_accepted(self):
        options = tuple(f"option {n}" for n in range(8))
        self.assertEqual(0, self.decide(options=options, chosen="option 7")[0])

    def test_a_full_journal_takes_nothing_more(self):
        self.journal.write_text("x" * approvals.JOURNAL_MAX_BYTES, encoding="utf-8")
        code, out = self.decide()
        self.assertEqual(2, code)
        self.assertIn("journal is full", out["error"])
        self.assertEqual(approvals.JOURNAL_MAX_BYTES, self.journal.stat().st_size)
        self.assertFalse(approvals.journal_append("## anything"))

    def test_a_non_ascii_digit_is_not_a_task_number(self):
        self.assert_refused(self.decide(task="task-\u0661\u0662\u0663\u0664"), "--task")

    def test_a_journal_that_is_not_valid_utf8_is_read_without_raising(self):
        self.journal.write_bytes(b"## ok\n\xff\xfe\n## broken\n")
        self.assertEqual(2, approvals.journal_entries())

    def test_decide_stands_alone(self):
        code, out = self.cli("--decide", "--task", TASK, "--reject", "--reason", "x")
        self.assertEqual(2, code)
        self.assertIn("stands alone", out["error"])


class JournalIsStateTest(unittest.TestCase):

    def test_the_live_journal_path_sits_under_the_gitignored_state_directory(self):
        self.assertEqual(Path(".agentry/state/decision-journal.md"),
                         approvals.JOURNAL_PATH.relative_to(state.ROOT))

    def test_git_ignores_the_journal(self):
        result = subprocess.run(
            ["git", "-C", str(REPO), "check-ignore", "-q",
             ".agentry/state/decision-journal.md"], capture_output=True, timeout=30)
        self.assertEqual(0, result.returncode, "the decision journal must be gitignored state")


if __name__ == "__main__":
    unittest.main()
