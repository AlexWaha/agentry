"""A run leaving its plan checkpoint does not start editing on top of another run.

Runs parked at a plan checkpoint hold no code, so several may wait at once, and the
Stop hook starts further tasks past them. When their plans are approved they must still
take the editing stages one at a time: advance.py refuses the move into `implement` for
a run without a worktree while another live run holds the checkout.
"""

# ruff: noqa: E402  (sys.path is extended before the sibling imports resolve)

from __future__ import annotations

import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR.parent / "pipeline"))
sys.path.insert(0, str(TESTS_DIR))

import advance
import state
import tmproot
from test_build_plan_step import BUILD_PIPELINE, Harness

FIRST, SECOND, THIRD = "task-0810", "task-0811", "task-0812"


class CheckoutHolderTest(Harness):

    def approved_plan(self, task: str, **fields) -> None:
        self.seed(task, stage="plan-approval", plan_approved=1, awaiting_human="plan", **fields)

    def stage_of(self, task: str) -> str:
        return self.row(task)["stage"]

    def test_two_plan_parked_runs_take_the_editing_stage_one_at_a_time(self):
        self.approved_plan(FIRST)
        self.approved_plan(SECOND)

        moved = self.advance(task=FIRST)
        self.assertEqual("advanced", moved["action"])
        self.assertEqual("implement", self.stage_of(FIRST))

        held = self.advance(task=SECOND)
        self.assertEqual("park", held["action"])
        self.assertIn(FIRST, held["message"])
        self.assertIn("holds the working tree", held["message"])
        self.assertEqual("plan-approval", self.stage_of(SECOND))
        self.assertEqual(1, self.row(SECOND)["plan_approved"], "the approval is kept")

    def test_the_second_run_moves_once_the_first_is_out_of_the_way(self):
        self.approved_plan(FIRST)
        self.approved_plan(SECOND)
        self.advance(task=FIRST)
        self.advance(task=SECOND)
        conn = state.connect()
        try:
            state.set_fields(conn, FIRST, stage="done")
        finally:
            conn.close()
        self.assertEqual("advanced", self.advance(task=SECOND)["action"])
        self.assertEqual("implement", self.stage_of(SECOND))

    def test_another_plan_parked_run_does_not_hold_the_checkout(self):
        self.approved_plan(FIRST)
        self.seed(SECOND, stage="plan-approval", plan_approved=0, awaiting_human="plan")
        self.assertEqual("advanced", self.advance(task=FIRST)["action"])

    def test_each_kind_of_holder_stops_the_move(self):
        holders = {
            "editing stage": dict(stage="implement"),
            "commit checkpoint": dict(stage="ready", awaiting_human="commit"),
            "blocked": dict(stage="implement", stage_status=state.ST_BLOCKED),
            "paused with uncommitted work": dict(
                stage="implement", stage_status=state.ST_PAUSED,
                paused_status=state.ST_IN_PROGRESS, pause_kind=state.PAUSE_DIRTY),
        }
        for name, fields in holders.items():
            with self.subTest(holder=name):
                self.approved_plan(FIRST)
                self.seed(THIRD, **fields)
                result = self.advance(task=FIRST)
                self.assertEqual("park", result["action"])
                self.assertIn(THIRD, result["message"])
                self.assertEqual("plan-approval", self.stage_of(FIRST))
                conn = state.connect()
                conn.execute("DELETE FROM runs")
                conn.commit()
                conn.close()

    def test_a_paused_run_with_a_clean_tree_and_a_finished_run_hold_nothing(self):
        self.approved_plan(FIRST)
        self.seed(SECOND, stage="implement", stage_status=state.ST_PAUSED,
                  paused_status=state.ST_IN_PROGRESS, pause_kind="clean")
        self.seed(THIRD, stage="done")
        self.assertEqual("advanced", self.advance(task=FIRST)["action"])

    def test_a_run_with_its_own_worktree_is_not_held_by_one_without(self):
        self.approved_plan(FIRST, worktree="src-wt/task-0810")
        self.seed(THIRD, stage="implement")
        holder = advance.checkout_holder(self.conn(), self.row(FIRST), BUILD_PIPELINE,
                                         ["plan"])
        self.assertEqual("", holder)

    def test_a_run_in_another_worktree_does_not_hold_the_shared_checkout(self):
        self.approved_plan(FIRST)
        self.seed(THIRD, stage="implement", worktree="src-wt/task-0812")
        self.assertEqual("advanced", self.advance(task=FIRST)["action"])

    def test_the_run_store_of_these_cases_lives_inside_the_project_temp_root(self):
        self.assertTrue(tmproot.inside_project(self.tmp))

    def conn(self):
        connection = state.connect()
        self.addCleanup(connection.close)
        return connection


if __name__ == "__main__":
    unittest.main()
