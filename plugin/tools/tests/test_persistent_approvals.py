"""The `persistent` approvals level: what it grants and what it never grants.

The level is for a run nobody watches. It grants what `auto` grants minus the push,
and the push, the plan and the trunk push stay refused whatever the configuration
says. Everything runs against a sandbox level file; the live one is never touched.
"""

# ruff: noqa: E402  (sys.path is extended before the sibling imports resolve)

from __future__ import annotations

import contextlib
import io
import sys
import unittest
import unittest.mock
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR.parent / "pipeline"))
sys.path.insert(0, str(TESTS_DIR))

import approvals
import state
import tmproot

EMPTY_LIST = {"approvals_never_granted": []}
SHIPPED = {"approvals_never_granted": ["push", "trunk_push"]}


class PersistentLevelTest(unittest.TestCase):

    def setUp(self):
        self.root = tmproot.sandbox(self, "persistent_level_")
        patcher = unittest.mock.patch.object(
            approvals, "APPROVALS_PATH", self.root / "approvals")
        patcher.start()
        self.addCleanup(patcher.stop)

    def set_level(self, level: str) -> None:
        approvals.write(level)

    def cli(self, *argv) -> tuple:
        out = io.StringIO()
        with unittest.mock.patch.object(sys, "argv", ["approvals.py", *argv]), \
                contextlib.redirect_stdout(out):
            code = approvals._main()
        return code, out.getvalue()

    def test_persistent_is_the_fourth_level(self):
        self.assertEqual(("manual", "assisted", "auto", "persistent"), approvals.LEVELS)

    def test_the_level_is_written_and_read_back(self):
        self.set_level(approvals.PERSISTENT)
        self.assertEqual("persistent", approvals.read())
        self.assertTrue(approvals.persistent())

    def test_the_command_line_accepts_persistent(self):
        code, out = self.cli("persistent")
        self.assertEqual(0, code)
        self.assertIn("-> persistent", out)
        self.assertTrue(approvals.persistent())

    def test_the_command_line_says_which_file_it_wrote(self):
        code, out = self.cli("auto")
        self.assertEqual(0, code)
        self.assertIn(str(self.root / "approvals"), out)

    def test_the_users_command_names_the_script_by_its_absolute_path(self):
        script = Path(approvals.__file__).resolve().as_posix()
        self.assertEqual(f'python "{script}" auto', approvals.user_command("auto"))

    def test_an_unknown_level_is_still_refused(self):
        code, out = self.cli("overnight")
        self.assertEqual(1, code)
        self.assertIn("persistent", out)

    def test_no_other_level_reads_as_persistent(self):
        for level in (approvals.MANUAL, approvals.ASSISTED, approvals.AUTO):
            with self.subTest(level=level):
                self.set_level(level)
                self.assertFalse(approvals.persistent())

    def test_a_missing_or_garbage_level_file_reads_as_manual(self):
        self.assertFalse(approvals.persistent())
        (self.root / "approvals").write_text("persistent-ish\n", encoding="utf-8")
        self.assertEqual("manual", approvals.read())

    def test_persistent_grants_take_and_commit_only(self):
        self.assertEqual(frozenset({approvals.TAKE, approvals.COMMIT}),
                         approvals.GRANTS[approvals.PERSISTENT])

    def test_take_and_commit_pass_unasked_at_persistent(self):
        self.set_level(approvals.PERSISTENT)
        with unittest.mock.patch.object(state, "load_pipeline", return_value=SHIPPED):
            self.assertTrue(approvals.granted(approvals.TAKE))
            self.assertTrue(approvals.granted(approvals.COMMIT))


class NeverGrantedAtPersistentTest(unittest.TestCase):
    """plan, push and trunk_push are refused at persistent, in code."""

    def setUp(self):
        self.root = tmproot.sandbox(self, "persistent_never_")
        patcher = unittest.mock.patch.object(
            approvals, "APPROVALS_PATH", self.root / "approvals")
        patcher.start()
        self.addCleanup(patcher.stop)
        approvals.write(approvals.PERSISTENT)

    def config(self, value):
        patcher = unittest.mock.patch.object(state, "load_pipeline", return_value=value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_shipped_config_refuses_all_three(self):
        self.config(SHIPPED)
        for checkpoint in (approvals.PLAN, approvals.PUSH, approvals.TRUNK_PUSH):
            with self.subTest(checkpoint=checkpoint):
                self.assertFalse(approvals.granted(checkpoint))

    def test_an_empty_never_granted_list_still_refuses_the_push_at_persistent(self):
        # At `auto` this list is the one way to let the push of the work branch pass.
        self.config(EMPTY_LIST)
        self.assertFalse(approvals.granted(approvals.PUSH))
        approvals.write(approvals.AUTO)
        self.assertTrue(approvals.granted(approvals.PUSH))

    def test_a_stage_auto_approve_list_cannot_grant_the_push_at_persistent(self):
        self.config(EMPTY_LIST)
        self.assertFalse(approvals.granted(approvals.PUSH, ["push"]))

    def test_a_stage_auto_approve_list_cannot_grant_plan_or_trunk_push(self):
        self.config(EMPTY_LIST)
        self.assertFalse(approvals.granted(approvals.PLAN, ["plan"]))
        self.assertFalse(approvals.granted(approvals.TRUNK_PUSH, ["trunk_push"]))

    def test_an_unreadable_config_refuses_the_push(self):
        self.config({})
        self.assertFalse(approvals.granted(approvals.PUSH))

    def test_never_granted_names_push_at_persistent_and_not_at_auto_with_an_empty_list(self):
        self.config(EMPTY_LIST)
        self.assertIn(approvals.PUSH, approvals.never_granted())
        approvals.write(approvals.AUTO)
        self.assertNotIn(approvals.PUSH, approvals.never_granted())


class LevelIsWiredEverywhereTest(unittest.TestCase):
    """Every place that lists the levels lists `persistent`, so `/pipeline-build
    persistent` is accepted and the other surfaces render it."""

    REPO = Path(__file__).resolve().parents[3]

    def read(self, relative: str) -> str:
        return (self.REPO / relative).read_text(encoding="utf-8")

    def test_the_build_command_takes_persistent_as_a_level_argument(self):
        text = self.read("plugin/skills/pipeline-build/SKILL.md")
        self.assertIn("argument-hint: [manual|assisted|auto|persistent] [swarm|noswarm]", text)
        self.assertIn("| `manual`, `assisted`, `auto`, `persistent` |", text)

    def test_the_adapter_command_for_setting_the_level_names_persistent(self):
        adapter = self.read(".claude/pipeline-adapter.md")
        row = next(line for line in adapter.splitlines() if line.startswith("| `set_approvals`"))
        self.assertIn("auto\\|persistent", row)

    def test_the_pipeline_skill_documents_the_level(self):
        text = self.read("plugin/skills/pipeline/SKILL.md")
        self.assertIn("`manual`, `assisted`, `auto`, `persistent`", text)
        self.assertIn("| `persistent` | yes | yes | never |", text)

    def test_the_dashboard_contract_lists_the_level(self):
        self.assertIn('"persistent"', self.read("dashboard/src/types/api.ts"))
        self.assertIn("enum: [manual, assisted, auto, persistent]",
                      self.read("docs/technical/dashboard-api.yaml"))


if __name__ == "__main__":
    unittest.main()
