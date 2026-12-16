"""The Stop hook at the `persistent` level keeps moving, and ends with a summary.

A run parked on its plan approval holds no code, so the next ready task starts past
it. A blocked run is marked and left parked instead of raising a card nobody can
answer. When every run waits on the User and nothing is ready, the stop is allowed
with a summary of what finished, what waits and why, and where the decision journal
is. Below `persistent` none of this applies.
"""

# ruff: noqa: E402  (sys.path is extended before the sibling imports resolve)

from __future__ import annotations

import sys
import unittest
import unittest.mock
from pathlib import Path

PIPELINE_DIR = Path(__file__).resolve().parents[1] / "pipeline"
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PIPELINE_DIR))
sys.path.insert(0, str(TESTS_DIR))

import approvals
import state
import stop_gate
import tmproot
from test_conveyor_gaps import decide_output_with, run

PERSISTENT = approvals.PERSISTENT
PIPELINE = {
    "retry_budget": 3,
    "pipelines": {"build": {
        "editing_stages": ["plan", "implement", "test", "review"],
        "stages": [
            {"name": "plan", "owner": "dev"},
            {"name": "plan-approval", "owner": "user", "checkpoints": ["plan"]},
            {"name": "implement", "owner": "dev"},
            {"name": "test", "owner": "qa-engineer"},
            {"name": "review", "owner": "reviewer"},
            {"name": "ready", "owner": "orchestrator", "checkpoints": ["commit"]},
            {"name": "done", "owner": "orchestrator"},
        ]}},
}


def finished(task, updated="2026-12-15T03:00:00Z", **extra):
    return run(task=task, stage="done", updated=updated, **extra)


def plan_parked(task="task-0001", **extra):
    return run(task=task, stage="plan-approval", awaiting_human="plan", plan_approved=0,
               **extra)


class StopCase(unittest.TestCase):

    def setUp(self):
        self.root = tmproot.sandbox(self, "persistent_stop_")
        self.journal = self.root / "decision-journal.md"
        for patcher in (
                unittest.mock.patch.object(approvals, "JOURNAL_PATH", self.journal),
                unittest.mock.patch.object(stop_gate, "level_set_at",
                                           return_value="2026-12-15T00:00:00Z")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def stop(self, runs, level=PERSISTENT, **kw) -> dict | None:
        kw.setdefault("pipeline", PIPELINE)
        return decide_output_with(list(runs), level=level, **kw)

    def reason(self, output: dict | None) -> str | None:
        return output["reason"] if output and output.get("decision") == "block" else None


class KeepMovingTest(StopCase):

    def test_the_next_ready_task_starts_past_a_run_parked_on_its_plan(self):
        reason = self.reason(self.stop([plan_parked()]))
        self.assertIsNotNone(reason)
        self.assertIn("Start the next ready task task-0002", reason)

    def test_the_same_parked_run_holds_the_queue_at_auto(self):
        self.assertIsNone(self.reason(self.stop([plan_parked()], level="auto")))

    def test_a_run_parked_at_the_commit_checkpoint_still_holds_the_queue(self):
        parked = run(stage="ready", awaiting_human="commit")
        self.assertIsNone(self.reason(self.stop([parked])))

    def test_a_plan_approved_run_is_not_treated_as_parked_on_its_plan(self):
        approved = run(stage="plan-approval", awaiting_human="plan", plan_approved=1)
        self.assertIsNone(self.reason(self.stop([approved])))

    def test_a_run_paused_dirty_still_holds_the_queue(self):
        dirty = run(stage="implement", status=state.ST_PAUSED, pause_kind=state.PAUSE_DIRTY)
        self.assertIsNone(self.reason(self.stop([dirty])))

    def test_a_run_in_an_editing_stage_is_driven_before_anything_starts(self):
        reason = self.reason(self.stop([plan_parked("task-0001"), run("task-0003", "implement")]))
        self.assertIn("task-0003 is at stage 'implement'", reason)

    def test_memory_debt_still_gates_the_next_task(self):
        reason = self.reason(self.stop([plan_parked()], mem_debt=[{"task": "task-0099"}]))
        self.assertIn("completed task task-0099 has not been distilled", reason)
        self.assertNotIn("Start the next ready task", reason)


class BlockedRunTest(StopCase):

    def test_a_blocked_run_raises_no_card_and_is_marked_for_the_summary(self):
        blocked = run(stage="implement", status=state.ST_BLOCKED)
        set_fields = unittest.mock.MagicMock()
        output = self.stop([blocked], set_fields=set_fields)
        self.assertIsNone(self.reason(output))
        self.assertEqual(stop_gate.AWAITING_BLOCKED,
                         set_fields.call_args.kwargs["awaiting_human"])

    def test_the_same_run_raises_a_card_instruction_at_auto(self):
        blocked = run(stage="implement", status=state.ST_BLOCKED)
        self.assertIn("AskUserQuestion", self.reason(self.stop([blocked], level="auto")))

    def test_a_blocked_run_still_holds_the_queue(self):
        marked = run(stage="implement", status=state.ST_BLOCKED,
                     awaiting_human=stop_gate.AWAITING_BLOCKED)
        self.assertIsNone(self.reason(self.stop([marked])))


class HandOverTest(unittest.TestCase):

    def test_a_failing_demand_is_handed_to_the_journal_at_persistent(self):
        with unittest.mock.patch.object(approvals, "read", return_value=PERSISTENT):
            text = stop_gate.hand_over("the options")
        self.assertNotIn("AskUserQuestion", text)
        self.assertIn("approve.py --decide", text)

    def test_a_failing_demand_is_handed_to_a_card_below_persistent(self):
        for level in (approvals.MANUAL, approvals.ASSISTED, approvals.AUTO):
            with self.subTest(level=level), \
                    unittest.mock.patch.object(approvals, "read", return_value=level):
                text = stop_gate.hand_over("the options")
                self.assertIn("raise it with the User now (AskUserQuestion): the options.", text)


class SummaryTest(StopCase):

    def test_everything_parked_and_nothing_ready_allows_the_stop_with_a_summary(self):
        output = self.stop([plan_parked(), finished("task-0100")], backlog=())
        self.assertNotIn("decision", output)
        text = output["systemMessage"]
        self.assertIn("Done: task-0100", text)
        self.assertIn("Parked on you:", text)
        self.assertIn("- task-0001 at plan-approval: plan approval", text)
        self.assertIn("Decision journal: ", text)
        self.assertIn("decision-journal.md (0 decisions)", text)

    def test_nothing_in_flight_and_nothing_ready_still_prints_the_summary(self):
        text = self.stop([], backlog=())["systemMessage"]
        self.assertIn("Nothing is parked on you.", text)

    def test_a_blocked_and_a_paused_run_are_named_with_their_reason(self):
        runs = [run("task-0001", "implement", state.ST_BLOCKED,
                    awaiting_human=stop_gate.AWAITING_BLOCKED),
                run("task-0002", "review", state.ST_PAUSED, pause_reason="review cap reached")]
        text = self.stop(runs, backlog=())["systemMessage"]
        self.assertIn("- task-0001 at implement: blocked, nothing is driving it", text)
        self.assertIn("- task-0002 at review: paused (review cap reached)", text)

    def test_done_counts_only_runs_finished_since_the_level_was_set(self):
        old = finished("task-0090", updated="2026-12-14T03:00:00Z")
        gone = finished("task-0091", status=state.ST_ABANDONED)
        text = self.stop([old, gone, finished("task-0092")], backlog=())["systemMessage"]
        self.assertIn("Done: task-0092.", text)

    def test_a_finished_run_waiting_on_a_pull_request_merge_is_parked_not_done(self):
        waiting_on_merge = finished("task-0007", awaiting_human="merge")
        with unittest.mock.patch.object(stop_gate.pretool_gate, "workflow_mode",
                                        return_value=stop_gate.pretool_gate.WORKFLOW_PR):
            text = self.stop([waiting_on_merge, finished("task-0008")],
                             backlog=())["systemMessage"]
        self.assertIn("Done: task-0008.", text)
        self.assertIn("- task-0007 at done: merge the PR", text)

    def test_a_ready_task_that_was_not_started_is_named(self):
        # A run that holds code keeps the queue, so the ready task waits and the summary says so.
        blocked = run(stage="implement", status=state.ST_BLOCKED,
                      awaiting_human=stop_gate.AWAITING_BLOCKED)
        text = self.stop([blocked], backlog=("task-0002", "task-0003"))["systemMessage"]
        self.assertIn("Ready, not started: task-0002, task-0003.", text)

    def test_no_ready_line_when_nothing_is_waiting_to_start(self):
        text = self.stop([plan_parked()], backlog=())["systemMessage"]
        self.assertNotIn("Ready, not started", text)

    def test_a_journal_that_is_not_valid_utf8_does_not_break_the_summary(self):
        self.journal.write_bytes(b"# Decision journal\n\n\xff\xfe\n")
        text = self.stop([plan_parked()], backlog=())["systemMessage"]
        self.assertIn("Persistent run ended", text)

    def test_the_summary_names_the_users_own_terminal_command_with_its_absolute_path(self):
        text = self.stop([plan_parked()], backlog=())["systemMessage"]
        self.assertIn("from your own terminal", text)
        self.assertIn(approvals.user_command("auto"), text)

    def test_a_finished_run_is_not_listed_as_parked(self):
        text = self.stop([run("task-0005", "done")], backlog=())["systemMessage"]
        self.assertIn("Nothing is parked on you.", text)

    def test_the_summary_is_appended_to_the_journal_once(self):
        self.stop([plan_parked()], backlog=())
        self.stop([plan_parked()], backlog=())
        text = self.journal.read_text(encoding="utf-8")
        self.assertEqual(1, text.count(approvals.SESSION_END_HEADING))
        self.assertIn("- task-0001 at plan-approval: plan approval", text)

    def test_the_summary_does_not_count_itself_as_a_decision(self):
        approvals.journal_append("## 2026-12-15T02:14:07Z - task-0001 - Q?\n- Chosen: A")
        self.stop([plan_parked()], backlog=())
        self.assertEqual(1, approvals.journal_entries())

    def test_below_persistent_the_stop_prints_no_summary(self):
        output = self.stop([plan_parked()], level="auto", backlog=())
        self.assertNotIn("Persistent run ended", output["systemMessage"])
        self.assertFalse(self.journal.exists())


if __name__ == "__main__":
    unittest.main()
