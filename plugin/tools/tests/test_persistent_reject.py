"""At the `persistent` level `approve.py` refuses what is the User's and meters its
own reject.

Plan approval, push, trunk push, abandon and every resume are refused outright. A
reject is allowed only against a review round recorded with `--review-round`, at most
two per task, counted in run.db. Below `persistent` every one of these behaves as it
always did. Everything runs on a sandbox copy of the run store and level file.
"""

# ruff: noqa: E402  (sys.path is extended before the sibling imports resolve)

from __future__ import annotations

import contextlib
import io
import json
import sys
import unittest
import unittest.mock
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR.parent / "memory"))
sys.path.insert(0, str(TESTS_DIR.parent / "pipeline"))
sys.path.insert(0, str(TESTS_DIR))

import agent_gate
import approvals
import approve
import events
import state
import tmproot

TASK = "task-9610"
PIPELINE = {"pipelines": {"build": {"stages": [
    {"name": "plan", "owner": "dev"},
    {"name": "plan-approval", "owner": "user", "checkpoints": ["plan"]},
    {"name": "implement", "owner": "dev"},
    {"name": "test", "owner": "qa-engineer"},
    {"name": "review", "owner": "reviewer"},
    {"name": "ready", "owner": "orchestrator", "checkpoints": ["commit"]},
    {"name": "done", "owner": "orchestrator"},
]}}}
FINDINGS = "Critical: the new branch lets a subagent through"


USERS_CALLS = {
    "plan": ("--task", TASK, "--gate", "plan"),
    "push": ("--task", TASK, "--gate", "push"),
    "trunk push": ("--trunk-push",),
    "abandon": ("--task", TASK, "--abandon", "--reason", "dropped"),
    "resume": ("--task", TASK, "--resume"),
}


class PersistentCase(unittest.TestCase):

    def setUp(self):
        self.root = tmproot.sandbox(self, "persistent_reject_").resolve()
        tasks = self.root / ".agentry" / "tasks"
        self.dirs = {"backlog": tasks / "backlog", "active": tasks / "active",
                     "done": tasks / "done"}
        for folder in self.dirs.values():
            folder.mkdir(parents=True)
        state_dir = self.root / ".agentry" / "state"
        state_dir.mkdir(parents=True)
        for patcher in (
                unittest.mock.patch.object(state, "ROOT", self.root),
                unittest.mock.patch.object(state, "TASK_DIRS", self.dirs),
                unittest.mock.patch.object(state, "STATE_DIR", state_dir),
                unittest.mock.patch.object(state, "DB_PATH", state_dir / "run.db"),
                unittest.mock.patch.object(state, "load_pipeline", return_value=PIPELINE),
                unittest.mock.patch.object(events, "STATE_DIR", state_dir),
                unittest.mock.patch.object(approvals, "APPROVALS_PATH", state_dir / "approvals"),
                unittest.mock.patch.object(approvals, "JOURNAL_PATH", state_dir / "journal.md")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.level(approvals.PERSISTENT)

    def level(self, level: str) -> None:
        approvals.write(level)

    def register(self, stage: str = "review", task: str = TASK, **fields) -> None:
        conn = state.connect()
        try:
            state.create_run(conn, task, "feature", stage)
            if fields:
                state.set_fields(conn, task, **fields)
        finally:
            conn.close()

    def forget_runs(self) -> None:
        conn = state.connect()
        try:
            conn.execute("DELETE FROM runs")
            conn.commit()
        finally:
            conn.close()

    def set_stage(self, stage: str) -> None:
        conn = state.connect()
        try:
            state.set_fields(conn, TASK, stage=stage)
        finally:
            conn.close()

    def row(self, task: str = TASK) -> dict:
        conn = state.connect()
        try:
            return state.get_run(conn, task)
        finally:
            conn.close()

    def cli(self, *argv) -> tuple:
        out = io.StringIO()
        with unittest.mock.patch.object(sys, "argv", ["approve.py", *argv]), \
                contextlib.redirect_stdout(out):
            code = approve.main()
        return code, json.loads(out.getvalue())

    def round(self, reason: str = FINDINGS) -> tuple:
        return self.cli("--task", TASK, "--review-round", "--reason", reason)

    def reject(self) -> tuple:
        return self.cli("--task", TASK, "--reject", "--reason", "fix the findings")

    def send_back_once(self) -> None:
        self.assertEqual(0, self.round()[0])
        self.assertEqual(0, self.reject()[0])
        self.set_stage("review")


class ReviewRoundTest(PersistentCase):

    def test_a_round_is_recorded_for_a_run_at_review(self):
        self.register()
        code, out = self.round()
        self.assertEqual(0, code)
        self.assertIn("round 1 of 2", out["message"])
        self.assertEqual(1, self.row()["review_rounds"])

    def test_a_round_needs_the_findings_as_a_reason(self):
        self.register()
        code, out = self.cli("--task", TASK, "--review-round")
        self.assertEqual(2, code)
        self.assertIn("--reason", out["error"])
        self.assertEqual(0, self.row()["review_rounds"])

    def test_a_round_is_refused_below_persistent(self):
        self.register()
        for level in (approvals.MANUAL, approvals.ASSISTED, approvals.AUTO):
            with self.subTest(level=level):
                self.level(level)
                code, out = self.round()
                self.assertEqual(2, code)
                self.assertIn("persistent level", out["error"])
        self.assertEqual(0, self.row()["review_rounds"])

    def test_a_round_is_refused_outside_the_review_stage(self):
        for stage in ("plan", "implement", "test", "ready"):
            with self.subTest(stage=stage):
                self.register(stage=stage)
                code, out = self.round()
                self.assertEqual(2, code)
                self.assertIn("review", out["error"])
                self.forget_runs()

    def test_a_round_is_refused_for_a_paused_or_blocked_run(self):
        for status in (state.ST_PAUSED, state.ST_BLOCKED):
            with self.subTest(status=status):
                self.register(stage_status=status)
                code, _ = self.round()
                self.assertEqual(2, code)
                self.assertEqual(0, self.row()["review_rounds"])
                self.forget_runs()

    def test_a_second_round_is_refused_while_the_first_is_not_acted_on(self):
        self.register()
        self.round()
        code, out = self.round()
        self.assertEqual(2, code)
        self.assertIn("not acted on", out["error"])
        self.assertEqual(1, self.row()["review_rounds"])

    def test_review_round_stands_alone(self):
        self.register()
        code, out = self.cli("--task", TASK, "--review-round", "--reject", "--reason", "x")
        self.assertEqual(2, code)
        self.assertIn("stands alone", out["error"])


class RejectAtPersistentTest(PersistentCase):

    def test_a_reject_with_no_recorded_round_is_refused_and_changes_nothing(self):
        self.register()
        code, out = self.reject()
        self.assertEqual(2, code)
        self.assertIn("review round", out["error"])
        self.assertEqual("review", self.row()["stage"])

    def test_a_reject_after_a_recorded_round_sends_the_task_back_and_spends_it(self):
        self.register(plan_approved=1)
        self.round()
        code, out = self.reject()
        self.assertEqual(0, code, out)
        run = self.row()
        self.assertEqual("implement", run["stage"])
        self.assertEqual(1, run["plan_approved"], "the plan approval is kept")
        self.assertEqual((1, 1), (run["review_rounds"], run["review_sent_back"]))

    def test_the_same_round_cannot_be_spent_twice(self):
        self.register()
        self.round()
        self.reject()
        self.set_stage("review")
        code, out = self.reject()
        self.assertEqual(2, code)
        self.assertIn("review round", out["error"])

    def test_two_rounds_are_allowed_and_a_third_is_refused(self):
        self.register()
        self.send_back_once()
        self.send_back_once()
        code, out = self.round()
        self.assertEqual(2, code)
        self.assertIn("2 review rounds", out["error"])
        self.assertIn("--pause", out["error"])
        run = self.row()
        self.assertEqual((2, 2), (run["review_rounds"], run["review_sent_back"]))

    def test_a_reject_after_the_cap_is_refused(self):
        self.register()
        self.send_back_once()
        self.send_back_once()
        code, out = self.reject()
        self.assertEqual(2, code)
        self.assertIn("none open", out["error"])
        self.assertEqual("review", self.row()["stage"])

    def test_the_counters_survive_a_reject(self):
        self.register()
        self.send_back_once()
        run = self.row()
        self.assertEqual((1, 1), (run["review_rounds"], run["review_sent_back"]))

    def test_a_reject_at_the_plan_step_is_refused(self):
        self.register(stage="plan")
        code, out = self.reject()
        self.assertEqual(2, code)
        self.assertIn("only a live run at 'review'", out["error"])
        self.assertEqual("plan", self.row()["stage"])

    def test_an_open_round_does_not_authorise_a_reject_outside_a_live_review_run(self):
        # The counters say a round is open; the run is somewhere the User owns.
        cases = {
            "plan checkpoint": dict(stage="plan-approval", awaiting_human="plan"),
            "implement": dict(stage="implement"),
            "test": dict(stage="test"),
            "ready": dict(stage="ready", awaiting_human="commit"),
            "done": dict(stage="done", awaiting_human="merge"),
            "paused": dict(stage="review", stage_status=state.ST_PAUSED,
                           paused_status=state.ST_IN_PROGRESS, pause_reason="User force majeure"),
            "blocked": dict(stage="review", stage_status=state.ST_BLOCKED),
            "abandoned": dict(stage="done", stage_status=state.ST_ABANDONED),
        }
        for name, fields in cases.items():
            with self.subTest(case=name):
                fields = dict(fields)
                stage = fields.pop("stage")
                self.register(stage=stage, review_rounds=1, review_sent_back=0, **fields)
                before = self.row()
                code, out = self.reject()
                self.assertEqual(2, code)
                self.assertTrue(out["error"], out)
                after = self.row()
                for column in ("stage", "stage_status", "awaiting_human", "pause_reason",
                               "review_rounds", "review_sent_back"):
                    self.assertEqual(before[column], after[column], column)
                self.forget_runs()

    def test_a_cap_park_uses_the_existing_pause(self):
        self.register()
        self.send_back_once()
        self.send_back_once()
        with unittest.mock.patch.object(approve, "assess_pause",
                                        return_value=(approve.PAUSE_CLEAN, "")):
            code, _ = self.cli("--task", TASK, "--pause", "review cap reached")
        self.assertEqual(0, code)
        self.assertTrue(state.is_paused(self.row()))


class ClaimIsAtomicTest(PersistentCase):
    """The cap is one UPDATE with its condition in it, so a stale read cannot step over it."""

    def claim(self, column: str, condition: str, *params) -> bool:
        conn = state.connect()
        try:
            return approve.claim_round(conn, TASK, column, condition, *params)
        finally:
            conn.close()

    ROUND = ("review_rounds", "review_rounds < ? AND review_sent_back >= review_rounds",
             approvals.REVIEW_ROUND_CAP)
    SENT = ("review_sent_back", "review_sent_back < review_rounds")

    def test_a_round_is_not_claimed_past_the_cap_whatever_the_caller_read(self):
        self.register(review_rounds=2, review_sent_back=2)
        self.assertFalse(self.claim(*self.ROUND))
        self.assertEqual(2, self.row()["review_rounds"])

    def test_a_round_is_not_claimed_while_one_is_open(self):
        self.register(review_rounds=1, review_sent_back=0)
        self.assertFalse(self.claim(*self.ROUND))
        self.assertEqual(1, self.row()["review_rounds"])

    def test_an_open_round_is_claimed_exactly_once(self):
        self.register(review_rounds=1, review_sent_back=0)
        self.assertTrue(self.claim(*self.SENT))
        self.assertFalse(self.claim(*self.SENT))
        self.assertEqual(1, self.row()["review_sent_back"])

    def test_a_call_that_lost_the_race_is_refused_not_applied(self):
        # The pre-check read an open round; by the time the claim runs it is spent.
        self.register(review_rounds=1, review_sent_back=0)
        real = approve.claim_round

        def spent_first(conn, task, column, condition, *params):
            conn.execute("UPDATE runs SET review_sent_back = 1 WHERE task = ?", (task,))
            conn.commit()
            return real(conn, task, column, condition, *params)

        with unittest.mock.patch.object(approve, "claim_round", side_effect=spent_first):
            code, out = self.reject()
        self.assertEqual(2, code)
        self.assertIn("changed while this call ran", out["error"])
        self.assertEqual("review", self.row()["stage"])


class RejectBelowPersistentTest(PersistentCase):

    def test_a_reject_needs_no_round_and_spends_none_below_persistent(self):
        for level in (approvals.MANUAL, approvals.ASSISTED, approvals.AUTO):
            with self.subTest(level=level):
                self.level(level)
                self.register()
                code, _ = self.reject()
                self.assertEqual(0, code)
                run = self.row()
                self.assertEqual("implement", run["stage"])
                self.assertEqual((0, 0), (run["review_rounds"], run["review_sent_back"]))
                self.forget_runs()


class UsersDecisionsTest(PersistentCase):
    """plan approval, push, trunk push, abandon and resume stay the User's."""

    def register_paused(self) -> None:
        self.register(stage="plan-approval", stage_status=state.ST_PAUSED,
                      paused_status=state.ST_IN_PROGRESS)

    def test_each_is_refused_at_persistent_with_the_way_back(self):
        self.register_paused()
        for name, argv in USERS_CALLS.items():
            with self.subTest(call=name):
                code, out = self.cli(*argv)
                self.assertEqual(2, code)
                self.assertIn("persistent: ", out["error"])
                self.assertIn("The User switches the level back", out["error"])
                self.assertNotIn("approvals.py", out["error"], "the model is not handed the command")

    def test_a_refusal_writes_nothing(self):
        self.register_paused()
        before = self.row()
        for argv in USERS_CALLS.values():
            self.cli(*argv)
        after = self.row()
        for column in ("stage", "stage_status", "plan_approved", "push_approved",
                       "abandon_reason", "awaiting_human"):
            self.assertEqual(before[column], after[column], column)

    def test_plan_push_and_resume_work_again_at_auto(self):
        self.level(approvals.AUTO)
        self.register(stage="plan-approval")
        self.assertEqual(0, self.cli("--task", TASK, "--gate", "plan")[0])
        self.assertEqual(1, self.row()["plan_approved"])
        self.assertEqual(0, self.cli("--task", TASK, "--gate", "push")[0])
        self.assertEqual(1, self.row()["push_approved"])
        conn = state.connect()
        state.set_fields(conn, TASK, stage_status=state.ST_PAUSED,
                         paused_status=state.ST_IN_PROGRESS)
        conn.close()
        with unittest.mock.patch.object(approve.stop_gate, "parallel_slots", return_value=1):
            self.assertEqual(0, self.cli("--task", TASK, "--resume")[0])

    def test_abandon_and_trunk_push_are_not_refused_as_persistent_at_auto(self):
        self.level(approvals.AUTO)
        self.register(stage="implement")
        code, _ = self.cli("--task", TASK, "--abandon", "--reason", "dropped")
        self.assertEqual(0, code)
        _, out = self.cli("--trunk-push")
        self.assertNotIn("persistent: ", out.get("error", ""))

    def test_commit_approval_stays_allowed_at_persistent(self):
        self.register(stage="ready")
        self.assertEqual(0, self.cli("--task", TASK, "--gate", "commit")[0])
        self.assertEqual(1, self.row()["commit_approved"])


class SubagentsDeniedTest(unittest.TestCase):

    COMMANDS = (
        f'python plugin/tools/pipeline/approve.py --task {TASK} --review-round --reason "x"',
        f'python plugin/tools/pipeline/approve.py --task {TASK} --reject --reason "x"',
        f'python plugin/tools/pipeline/approve.py --decide --task {TASK} --question "q" '
        f'--option "a" --option "b" --chosen "a" --why "w"',
    )

    def test_every_agent_profile_denies_the_new_approve_commands(self):
        handlers = {"dev": agent_gate.handle_dev, "readonly": agent_gate.handle_readonly,
                    "docs": agent_gate.handle_docs}
        for profile, handler in handlers.items():
            for command in self.COMMANDS:
                with self.subTest(profile=profile, command=command[:70]):
                    err = io.StringIO()
                    with contextlib.redirect_stdout(io.StringIO()), \
                            contextlib.redirect_stderr(err):
                        code = handler("Bash", {"command": command})
                    self.assertEqual(2, code)
                    self.assertIn("approve.py is orchestrator-only", err.getvalue())


if __name__ == "__main__":
    unittest.main()
