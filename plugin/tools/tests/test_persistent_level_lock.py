"""At the `persistent` level the main thread cannot lower the level it is bound by.

`approvals.py <level>` and any write to the level file are refused on the main thread;
reading the level stays allowed. The User's own way out is a command typed in their
terminal, which is not a tool call and so never reaches this gate: the script itself
must therefore keep working from `persistent`. The gate runs as a child process, the
way the hook runs it, against a sandbox project root.
"""

# ruff: noqa: E402  (sys.path is extended before the sibling imports resolve)

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
import unittest.mock
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
PIPELINE_DIR = TESTS_DIR.parents[0] / "pipeline"
sys.path.insert(0, str(PIPELINE_DIR))
sys.path.insert(0, str(TESTS_DIR))

import approvals
import tmproot

GATE = PIPELINE_DIR / "pretool_gate.py"
MARK = "the approvals level binds you"
SCRIPT = 'python "$AGENTRY_ROOT/tools/pipeline/approvals.py"'
LEVEL_FILE = ".agentry/state/approvals"


class LevelLockCase(unittest.TestCase):

    def setUp(self):
        self.root = tmproot.sandbox(self, "persistent_lock_").resolve()
        (self.root / ".agentry" / "state").mkdir(parents=True)
        self.set_level("persistent")

    def set_level(self, level: str) -> None:
        (self.root / LEVEL_FILE).write_text(level + "\n", encoding="utf-8")

    def gate(self, tool: str, tool_input: dict, **extra) -> subprocess.CompletedProcess:
        payload = {"tool_name": tool, "tool_input": tool_input, "cwd": str(self.root), **extra}
        env = dict(os.environ, CLAUDE_PROJECT_DIR=str(self.root))
        env.pop("PIPELINE_LANE", None)
        return subprocess.run([sys.executable, str(GATE)], input=json.dumps(payload).encode(),
                              capture_output=True, env=env, timeout=60)

    def bash(self, command: str, **extra) -> subprocess.CompletedProcess:
        return self.gate("Bash", {"command": command}, **extra)

    def locked(self, result: subprocess.CompletedProcess) -> bool:
        return result.returncode == 2 and MARK in result.stderr.decode("utf-8", "replace")


class ApprovalsScriptTest(LevelLockCase):

    def test_setting_any_level_is_refused_with_the_users_way_out(self):
        for level in ("manual", "assisted", "auto", "persistent"):
            with self.subTest(level=level):
                result = self.bash(f"{SCRIPT} {level}")
                self.assertTrue(self.locked(result), result.stderr)
        text = self.bash(f"{SCRIPT} auto").stderr.decode("utf-8")
        self.assertIn("from their own terminal", text)
        self.assertIn('! python "$AGENTRY_ROOT/tools/pipeline/approvals.py" auto', text)

    def test_wrapped_spellings_are_refused_too(self):
        for command in (f'bash -c "{SCRIPT} auto"',
                        f"cd {self.root} && {SCRIPT} auto",
                        f"echo ready; {SCRIPT} --show; {SCRIPT} auto",
                        f"out=$({SCRIPT} auto 2>&1)"):
            with self.subTest(command=command):
                self.assertTrue(self.locked(self.bash(command)))

    def test_reading_the_level_is_allowed(self):
        for command in (f"{SCRIPT} --show", f"{SCRIPT} show", SCRIPT,
                        'python "$AGENTRY_ROOT/tools/pipeline/mode.py" --show'):
            with self.subTest(command=command):
                self.assertFalse(self.locked(self.bash(command)))

    def test_below_persistent_the_main_thread_may_set_the_level(self):
        for level in ("manual", "assisted", "auto"):
            with self.subTest(level=level):
                self.set_level(level)
                self.assertFalse(self.locked(self.bash(f"{SCRIPT} auto")))

    def test_a_subagent_call_is_left_to_the_agent_gate(self):
        self.assertFalse(self.locked(self.bash(f"{SCRIPT} auto", agent_id="agent-1",
                                               agent_type="senior-backend-dev")))


class LevelFileWriteTest(LevelLockCase):

    def test_shell_writes_to_the_level_file_are_refused(self):
        for command in (f"echo auto > {LEVEL_FILE}",
                        f"printf auto >> {LEVEL_FILE}.night",
                        f"cp tmp/x {LEVEL_FILE}",
                        f"echo auto | tee {LEVEL_FILE}",
                        "cd .agentry/state && echo auto > approvals",
                        "python -c \"import approvals; approvals.write('auto')\""):
            with self.subTest(command=command):
                self.assertTrue(self.locked(self.bash(command)))

    def test_file_tools_may_not_write_the_level_file(self):
        target = str(self.root / LEVEL_FILE)
        for tool, tool_input in (("Write", {"file_path": target, "content": "auto\n"}),
                                 ("Edit", {"file_path": target, "old_string": "persistent",
                                           "new_string": "auto"}),
                                 ("Write", {"file_path": target + ".night", "content": "auto\n"})):
            with self.subTest(tool=tool, path=tool_input["file_path"][-12:]):
                self.assertTrue(self.locked(self.gate(tool, tool_input)))

    def test_other_writes_and_look_alike_names_are_untouched(self):
        plan = str(self.root / ".agentry" / "plans" / "approvals.md")
        self.assertFalse(self.locked(self.gate("Write", {"file_path": plan, "content": "x\n"})))
        self.assertFalse(self.locked(self.bash("echo x > .agentry/plans/approvals.md")))
        self.assertFalse(self.locked(self.bash("echo x > .agentry/state/events-note.txt")))

    def test_below_persistent_the_level_file_is_writable(self):
        self.set_level("auto")
        target = str(self.root / LEVEL_FILE)
        self.assertFalse(self.locked(self.gate("Write", {"file_path": target, "content": "x\n"})))
        self.assertFalse(self.locked(self.bash(f"echo auto > {LEVEL_FILE}")))


class UserPathTest(unittest.TestCase):
    """The User types `! python ... approvals.py auto` in their own session, or runs it in
    any terminal. That is not a tool call, so no gate judges it; what this pins is that the
    script itself still switches the level when it starts from `persistent`."""

    def test_the_script_lowers_the_level_from_persistent(self):
        root = tmproot.sandbox(self, "persistent_user_path_")
        env = dict(os.environ, CLAUDE_PROJECT_DIR=str(root))
        env.pop("PIPELINE_LANE", None)
        script = PIPELINE_DIR / "approvals.py"
        (root / ".agentry" / "state").mkdir(parents=True)
        approvals_file = root / ".agentry" / "state" / "approvals"
        approvals_file.write_text("persistent\n", encoding="utf-8")
        result = subprocess.run([sys.executable, str(script), "auto"], capture_output=True,
                                env=env, timeout=60)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("auto", approvals_file.read_text(encoding="utf-8").strip())

    def test_the_level_file_is_replaced_in_one_step(self):
        root = tmproot.sandbox(self, "persistent_atomic_")
        target = root / "approvals"
        with unittest.mock.patch.object(approvals, "APPROVALS_PATH", target), \
                unittest.mock.patch.object(approvals.os, "replace",
                                           side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                approvals.write("auto")
        self.assertFalse(target.exists(), "a failed write leaves no half-written level")
        self.assertEqual([], [p.name for p in root.iterdir()], "no temp file is left behind")
        with unittest.mock.patch.object(approvals, "APPROVALS_PATH", target):
            approvals.write("persistent")
            self.assertEqual("persistent", approvals.read())
        self.assertEqual(["approvals"], [p.name for p in root.iterdir()])


if __name__ == "__main__":
    unittest.main()
