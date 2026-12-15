"""The pipeline status line: `Label: value` fields read
from run.db without writing to it, coloured by meaning, and a defined line for every
bad state."""

# ruff: noqa: E402  (sys.path is extended before the sibling imports resolve)

from __future__ import annotations

import contextlib
import io
import json
import re
import sqlite3
import sys
import unittest
import unittest.mock
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS_DIR / "pipeline"))
sys.path.insert(0, str(TOOLS_DIR / "hooks"))
sys.path.insert(0, str(TESTS_DIR))

import approvals
import mode
import state
import status_line
import swarm
import tmproot

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


class StatusLineCase(unittest.TestCase):

    def setUp(self):
        self.tmp = tmproot.sandbox(self, "status_line_")
        self.db = self.tmp / "run.db"
        for target, name, value in (
            (state, "DB_PATH", self.db),
            (mode, "MODE_PATH", self.tmp / "mode"),
            (approvals, "APPROVALS_PATH", self.tmp / "approvals"),
            (swarm, "SWARM_PATH", self.tmp / "swarm"),
        ):
            patcher = unittest.mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for target, name, value in (
            (state, "lane_name", lambda: "default"),
            (state, "lane_repo", lambda lane=None: "agentry"),
        ):
            patcher = unittest.mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def add_run(self, task, stage, status="in_progress", awaiting="", **flags):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            state.init_db(conn)
            conn.execute(
                "INSERT INTO runs (task, type, stage, stage_status, awaiting_human, "
                "pipeline, updated) VALUES (?, 'feature', ?, ?, ?, 'build', 'now')",
                (task, stage, status, awaiting))
            for column, value in flags.items():
                conn.execute(f"UPDATE runs SET {column} = ? WHERE task = ?", (value, task))
            conn.commit()
        finally:
            conn.close()

    def line(self):
        return status_line.render()

    def plain(self):
        return ANSI_RE.sub("", self.line())


class FieldsTest(StatusLineCase):

    def test_a_task_parked_at_the_commit_checkpoint_shows_every_field_and_swarm(self):
        self.add_run("task-0900", "ready", awaiting="commit")
        approvals.write("auto")
        swarm.write("on")
        self.assertEqual(
            "Needs you: 1 (task-0900 commit) | Task: task-0900 (ready) | Owed: commit approval "
            "| Mode: build | Approvals: auto | Swarm: on", self.plain())

    def test_the_owed_action_is_highlighted_only_when_something_is_owed(self):
        self.add_run("task-0900", "ready", awaiting="commit")
        self.assertIn(
            f"{status_line.LABEL}Owed:{status_line.RESET} "
            f"{status_line.YELLOW}commit approval{status_line.RESET}", self.line())
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE runs SET awaiting_human = '', stage = 'implement'")
        conn.commit()
        conn.close()
        line = self.line()
        self.assertNotIn("Owed", line)
        self.assertNotIn(status_line.YELLOW, line)

    def test_an_approved_commit_is_no_longer_owed(self):
        self.add_run("task-0900", "ready", awaiting="commit", commit_approved=1)
        self.assertNotIn("Owed", self.line())

    def test_push_plan_and_merge_waits_get_their_own_wording(self):
        for awaiting, words in (("push", "push approval"), ("plan", "plan approval")):
            with self.subTest(awaiting=awaiting):
                self.db.unlink(missing_ok=True)
                self.add_run("task-0900", "ready", awaiting=awaiting)
                self.assertIn(f"Owed: {words}", self.plain())

    def test_a_blocked_run_owes_an_unblock_and_a_paused_run_owes_nothing(self):
        self.add_run("task-0900", "review", status="blocked", awaiting="blocked")
        self.assertIn("Task: task-0900 (review blocked)", self.plain())
        self.assertIn("Owed: unblock", self.plain())
        self.db.unlink()
        self.add_run("task-0901", "implement", status="paused")
        plain = self.plain()
        self.assertIn("Task: task-0901 (implement paused)", plain)
        self.assertNotIn("Owed", plain)

    def test_an_unknown_park_reason_is_shown_as_stored(self):
        self.add_run("task-0900", "ready", awaiting="something-new")
        self.assertIn("Owed: something-new", self.plain())


class ColoursTest(StatusLineCase):
    """The fin.local colour scheme."""

    def test_the_label_is_bold_grey_and_followed_by_the_coloured_value(self):
        self.assertIn(
            f"{status_line.LABEL}Mode:{status_line.RESET} "
            f"{status_line.GREEN}build{status_line.RESET}", self.line())

    def test_dial_values_are_coloured_by_meaning(self):
        for dial, label, value, colour in (
            (approvals, "Approvals", "manual", status_line.GREEN),
            (approvals, "Approvals", "assisted", status_line.YELLOW),
            (approvals, "Approvals", "auto", status_line.MAGENTA),
            (approvals, "Approvals", "persistent", status_line.CYAN),
            (swarm, "Swarm", "on", status_line.YELLOW),
            (swarm, "Swarm", "off", status_line.RED),
        ):
            with self.subTest(value=value):
                dial.write(value)
                self.assertIn(
                    f"{status_line.LABEL}{label}:{status_line.RESET} {colour}{value}{status_line.RESET}",
                    self.line())

    def test_a_lane_named_like_a_dial_value_is_still_cyan(self):
        with unittest.mock.patch.object(state, "lane_name", lambda: "plan"), \
                unittest.mock.patch.object(state, "lane_repo", lambda lane=None: None):
            self.assertIn(
                f"{status_line.LABEL}Lane:{status_line.RESET} {status_line.CYAN}plan{status_line.RESET}",
                self.line())

    def test_the_mode_values_plan_and_talk_have_their_own_colours(self):
        for value, colour in (("plan", status_line.YELLOW), ("talk", status_line.BLUE)):
            with self.subTest(value=value):
                mode.write(value)
                self.assertIn(f"{colour}{value}{status_line.RESET}", self.line())

    def test_a_task_is_cyan_and_no_task_is_dim(self):
        self.assertIn(f"{status_line.DIM}none{status_line.RESET}", self.line())
        self.add_run("task-0900", "implement")
        self.assertIn(f"{status_line.CYAN}task-0900 (implement){status_line.RESET}", self.line())

    def test_an_unreadable_store_and_a_failing_dial_are_red(self):
        self.db.write_bytes(b"this is not a sqlite database" * 50)
        with unittest.mock.patch.object(swarm, "read", side_effect=OSError("boom")):
            line = self.line()
        self.assertIn(f"{status_line.RED}run.db unreadable{status_line.RESET}", line)
        self.assertIn(f"{status_line.RED}?{status_line.RESET}", line)

    def test_an_unknown_value_falls_back_to_cyan(self):
        self.assertEqual(
            f"{status_line.LABEL}Lane:{status_line.RESET} {status_line.CYAN}web{status_line.RESET}",
            status_line.field("Lane", "web"))


class NeedsYouSegmentTest(StatusLineCase):
    """A first segment while any run in any lane waits for the User."""

    def test_the_segment_names_the_count_and_the_oldest_waiting_run(self):
        self.add_run("task-0200", "ready", awaiting="commit")
        self.add_run("task-0128", "plan-approval", awaiting="plan")
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE runs SET updated = '2026-10-22T09:00:00Z' WHERE task = 'task-0128'")
        conn.execute("UPDATE runs SET updated = '2026-10-22T12:00:00Z' WHERE task = 'task-0200'")
        conn.commit()
        conn.close()
        self.assertTrue(self.plain().startswith("Needs you: 2 (task-0128 plan) | "), self.plain())

    def test_the_segment_is_yellow(self):
        self.add_run("task-0900", "ready", awaiting="commit")
        self.assertTrue(
            self.line().startswith(f"{status_line.YELLOW}Needs you: 1 (task-0900 commit){status_line.RESET}"))

    def test_the_segment_is_absent_when_nothing_waits(self):
        self.add_run("task-0100", "implement")
        self.add_run("task-0101", "plan-approval", status="paused", awaiting="plan")
        self.assertNotIn("Needs you", self.line())

    def test_a_blocked_run_counts_as_waiting(self):
        self.add_run("task-0900", "review", status="blocked", awaiting="blocked")
        self.assertIn("Needs you: 1 (task-0900 unblock)", self.plain())

    def test_a_run_in_another_lane_store_is_counted_too(self):
        self.add_run("task-0100", "implement")
        conn = sqlite3.connect(self.tmp / "run.docs.db")
        state.init_db(conn)
        conn.execute("INSERT INTO runs (task, type, stage, stage_status, awaiting_human, pipeline, "
                     "updated) VALUES ('task-0128', 'feature', 'plan-approval', 'in_progress', "
                     "'plan', 'build', 'now')")
        conn.commit()
        conn.close()
        self.assertIn("Needs you: 1 (task-0128 plan)", self.plain())

    def test_a_failing_segment_does_not_stop_the_rest_of_the_line(self):
        self.add_run("task-0900", "ready", awaiting="commit")
        with unittest.mock.patch.object(status_line, "needs_you_segment", side_effect=RuntimeError("boom")):
            line = self.plain()
        self.assertTrue(line.startswith("Task: task-0900 (ready)"), line)


class FocalRunTest(StatusLineCase):

    def test_a_run_parked_on_the_ceo_is_shown_before_a_run_being_driven(self):
        self.add_run("task-0100", "implement")
        self.add_run("task-0200", "ready", awaiting="commit")
        self.assertIn(" | Task: task-0200 +1 (ready) | Owed: commit approval", self.plain())

    def test_a_blocked_run_needs_the_ceo_so_it_comes_before_a_run_being_driven(self):
        self.add_run("task-0100", "implement")
        self.add_run("task-0200", "review", status="blocked", awaiting="blocked")
        self.assertIn(" | Task: task-0200 +1 (review blocked)", self.plain())

    def test_a_run_being_driven_is_shown_before_a_paused_one(self):
        self.add_run("task-0100", "review", status="paused")
        self.add_run("task-0200", "implement")
        self.assertTrue(self.plain().startswith("Task: task-0200 +1 (implement)"))

    def test_done_runs_are_not_in_flight(self):
        self.add_run("task-0100", "done")
        self.add_run("task-0200", "test")
        self.assertTrue(self.plain().startswith("Task: task-0200 (test)"))


class EmptyAndDegradedTest(StatusLineCase):

    def test_no_store_is_the_defined_empty_state_and_the_dials_still_show(self):
        self.assertEqual("Task: none | Mode: build | Approvals: manual | Swarm: off", self.plain())

    def test_only_finished_runs_is_the_same_empty_state(self):
        self.add_run("task-0100", "done")
        self.assertTrue(self.plain().startswith("Task: none | Mode"))

    def test_an_unreadable_store_renders_a_degraded_line_not_an_error(self):
        self.db.write_bytes(b"this is not a sqlite database" * 50)
        plain = self.plain()
        self.assertTrue(plain.startswith("Task: run.db unreadable | Mode"), plain)

    def test_a_store_without_the_runs_table_is_degraded_too(self):
        sqlite3.connect(self.db).close()
        self.assertTrue(self.plain().startswith("Task: run.db unreadable | Mode"))

    def test_a_failing_store_read_renders_run_db_unreadable_and_the_dials_survive(self):
        with unittest.mock.patch.object(status_line, "read_runs", side_effect=RuntimeError("boom")):
            self.assertTrue(self.plain().startswith("Task: run.db unreadable | Mode"))

    def test_a_failing_run_state_renders_unavailable_and_the_dials_survive(self):
        with unittest.mock.patch.object(status_line, "run_fields", side_effect=RuntimeError("boom")):
            self.assertTrue(self.plain().startswith("Task: unavailable | Mode"))

    def test_a_stranded_run_with_no_stage_keeps_its_task_and_owed_fields(self):
        self.add_run("task-0900", "ready", awaiting="commit")
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE runs SET stage = NULL")
        conn.commit()
        conn.close()
        plain = self.plain()
        self.assertIn("Task: task-0900 (None) | Owed: commit approval", plain)
        self.assertNotIn("unavailable", plain)

    def test_a_failing_dial_shows_a_question_mark_and_the_rest_survive(self):
        with unittest.mock.patch.object(swarm, "read", side_effect=OSError("boom")):
            plain = self.plain()
        self.assertIn("Swarm: ?", plain)
        self.assertIn("Mode: build", plain)

    def test_a_crash_inside_render_still_prints_one_line_and_exits_zero(self):
        out = io.StringIO()
        with unittest.mock.patch.object(status_line, "render", side_effect=RuntimeError("x")), \
                unittest.mock.patch.object(sys, "stdin", io.StringIO("{}")), \
                contextlib.redirect_stdout(out):
            code = status_line.main()
        self.assertEqual(0, code)
        self.assertEqual("pipeline status unavailable\n", out.getvalue())

    def test_an_unreadable_stdin_does_not_stop_the_line(self):
        class BadStdin:
            def read(self):
                raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

        out = io.StringIO()
        with unittest.mock.patch.object(sys, "stdin", BadStdin()), contextlib.redirect_stdout(out):
            code = status_line.main()
        self.assertEqual(0, code)
        self.assertTrue(ANSI_RE.sub("", out.getvalue()).startswith("Task: none | Mode: build"))

    def test_output_is_ascii_safe_for_a_windows_console(self):
        self.add_run("task-0900", "ready", awaiting="caf\u00e9")
        out = io.StringIO()
        with unittest.mock.patch.object(sys, "stdin", io.StringIO("{}")), \
                contextlib.redirect_stdout(out):
            status_line.main()
        self.assertTrue(out.getvalue().isascii(), out.getvalue())
        self.assertIn("Owed: caf?", ANSI_RE.sub("", out.getvalue()))


class LaneTest(StatusLineCase):

    def test_the_default_lane_is_omitted(self):
        self.assertNotIn("Lane", self.line())

    def test_a_named_lane_renders_its_name_and_repo(self):
        with unittest.mock.patch.object(state, "lane_name", lambda: "web"), \
                unittest.mock.patch.object(state, "lane_repo", lambda lane=None: "frontend"):
            self.assertIn("Task: none | Lane: web [frontend] | Mode: build", self.plain())

    def test_a_named_lane_with_no_repo_entry_renders_the_name_alone(self):
        with unittest.mock.patch.object(state, "lane_name", lambda: "web"), \
                unittest.mock.patch.object(state, "lane_repo", lambda lane=None: None):
            self.assertIn("Lane: web | Mode", self.plain())

    def test_a_failing_lane_shows_a_question_mark_and_the_rest_survive(self):
        with unittest.mock.patch.object(state, "lane_name", side_effect=RuntimeError("boom")):
            plain = self.plain()
        self.assertIn("Lane: ? | Mode: build", plain)


class ReadOnlyTest(StatusLineCase):

    def test_rendering_never_creates_the_store(self):
        self.line()
        self.assertFalse(self.db.exists())

    def test_rendering_leaves_the_store_byte_identical(self):
        self.add_run("task-0900", "ready", awaiting="commit")
        before = self.db.read_bytes()
        self.line()
        self.assertEqual(before, self.db.read_bytes())

    def test_the_store_is_opened_with_mode_ro(self):
        self.add_run("task-0900", "ready")
        real = sqlite3.connect
        seen = []

        def spy(target, *args, **kwargs):
            seen.append(target)
            return real(target, *args, **kwargs)

        with unittest.mock.patch.object(sqlite3, "connect", spy):
            self.line()
        self.assertTrue(seen and all(t.endswith("?mode=ro") for t in seen), seen)

    def test_a_pipeline_script_holding_a_write_lock_does_not_stop_the_line(self):
        self.add_run("task-0900", "ready", awaiting="commit")
        writer = sqlite3.connect(self.db, isolation_level=None)
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE runs SET retries = 5")
        self.assertIn("Task: task-0900 (ready)", self.plain())
        writer.execute("ROLLBACK")


class RegistrationTest(unittest.TestCase):

    def test_template_settings_ship_no_status_line_and_hooks_json_keeps_the_matchers(self):
        settings_file = TOOLS_DIR.parents[1] / ".claude" / "settings.json"
        settings = json.loads(settings_file.read_text(encoding="utf-8"))
        # A plugin cannot ship statusLine and AGENTRY_ROOT is not known to be
        # set for a status line command, so the template registers none; the
        # script stays in the plugin for a project that opts in by absolute path.
        self.assertNotIn("statusLine", settings)
        self.assertTrue((TOOLS_DIR / "hooks" / "status_line.py").is_file())
        self.assertNotIn("hooks", settings)
        registered = json.loads((TOOLS_DIR.parent / "hooks" / "hooks.json")
                                .read_text(encoding="utf-8"))
        matchers = [g.get("matcher") for g in registered["hooks"]["PreToolUse"]]
        self.assertIn("Bash|Edit|Write|MultiEdit|NotebookEdit|AskUserQuestion", matchers)


if __name__ == "__main__":
    unittest.main()
