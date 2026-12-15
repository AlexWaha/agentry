"""At the `persistent` level the main thread is refused AskUserQuestion.

Nobody is there to answer, so the deny text is the instruction: take the recommended
option and record it with `approve.py --decide`. At every other level the card is
allowed, a subagent's call is not judged, and an unreadable level file reads as
`manual`. The gate runs as a child process, the way the hook runs it, against a
sandbox project root.
"""

# ruff: noqa: E402  (sys.path is extended before the sibling imports resolve)

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
PLUGIN_DIR = TESTS_DIR.parents[1]
sys.path.insert(0, str(TESTS_DIR))

import tmproot

GATE = PLUGIN_DIR / "tools" / "pipeline" / "pretool_gate.py"
HOOKS = PLUGIN_DIR / "hooks" / "hooks.json"
CARD = {"tool_name": "AskUserQuestion", "tool_input": {"questions": []}}


class AskGateTest(unittest.TestCase):

    def setUp(self):
        self.root = tmproot.sandbox(self, "persistent_ask_")
        (self.root / ".agentry" / "state").mkdir(parents=True)

    def level(self, text: str | None) -> None:
        path = self.root / ".agentry" / "state" / "approvals"
        if text is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(text, encoding="utf-8")

    def gate(self, payload: dict) -> subprocess.CompletedProcess:
        env = dict(os.environ, CLAUDE_PROJECT_DIR=str(self.root))
        env.pop("PIPELINE_LANE", None)
        return subprocess.run([sys.executable, str(GATE)], input=json.dumps(payload).encode(),
                              capture_output=True, env=env, timeout=60)

    def test_the_card_is_denied_at_persistent_with_the_instruction(self):
        self.level("persistent\n")
        result = self.gate(CARD)
        self.assertEqual(2, result.returncode, result.stderr)
        text = result.stderr.decode("utf-8")
        for word in ("do not ask", "approve.py", "--decide", "--option", "--chosen", "--why",
                     "park the task and take the next ready one"):
            self.assertIn(word, text)

    def test_the_card_is_allowed_at_every_other_level(self):
        for level in ("manual", "assisted", "auto"):
            with self.subTest(level=level):
                self.level(f"{level}\n")
                self.assertEqual(0, self.gate(CARD).returncode)

    def test_the_card_is_allowed_with_no_level_file(self):
        self.level(None)
        self.assertEqual(0, self.gate(CARD).returncode)

    def test_the_card_is_allowed_when_the_level_file_is_garbage(self):
        self.level("persistent forever\n")
        self.assertEqual(0, self.gate(CARD).returncode)

    def test_a_subagent_call_is_not_judged_at_persistent(self):
        self.level("persistent\n")
        self.assertEqual(0, self.gate({**CARD, "agent_id": "agent-1",
                                       "agent_type": "senior-backend-dev"}).returncode)

    def test_other_tools_are_untouched_at_persistent(self):
        self.level("persistent\n")
        self.assertEqual(0, self.gate({"tool_name": "Read", "tool_input": {}}).returncode)

    def test_the_deny_text_carries_no_long_dash(self):
        self.level("persistent\n")
        text = self.gate(CARD).stderr.decode("utf-8")
        self.assertNotIn(chr(0x2014), text)
        self.assertNotIn(chr(0x2013), text)


class HookWiringTest(unittest.TestCase):

    def groups_for(self, script: str) -> list:
        groups = json.loads(HOOKS.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
        return [g for g in groups if any(script in h["command"] for h in g["hooks"])]

    def test_the_main_gate_matcher_names_the_card(self):
        groups = self.groups_for("pipeline/pretool_gate.py")
        self.assertEqual(1, len(groups))
        self.assertRegex("AskUserQuestion", f"^(?:{groups[0]['matcher']})$")

    def test_the_subagent_gate_matcher_does_not_name_the_card(self):
        groups = self.groups_for("pipeline/agent_gate.py")
        self.assertEqual(1, len(groups))
        self.assertNotRegex("AskUserQuestion", f"^(?:{groups[0]['matcher']})$")


if __name__ == "__main__":
    unittest.main()
