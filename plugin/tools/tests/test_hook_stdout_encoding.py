"""task-0160: a hook that prints plain text must not lose it on a cp1252 stdout.

On Windows, with neither PYTHONUTF8 nor PYTHONIOENCODING set, Python opens stdout as cp1252.
print() of a character that codec lacks (the arrow and box-drawing characters that reach the
text from codegraph, task titles and source lines) raises UnicodeEncodeError, the hook still
exits 0, and nothing reaches the session. Each test runs the real script as a subprocess with
that stdout and reads the bytes it wrote, because the contract is stdout bytes read as UTF-8.
"""

# ruff: noqa: E402  (sys.path is extended before the sibling imports resolve)

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import unittest
import unittest.mock
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
TOOLS_DIR = TESTS_DIR.parent
sys.path.insert(0, str(TOOLS_DIR))
sys.path.insert(0, str(TOOLS_DIR / "pipeline"))
sys.path.insert(0, str(TESTS_DIR))

import paths
import state
import supervisor
import tmproot

BOX = "└"      # U+2514, not in cp1252: the character codegraph's tree output carries
ARROW = "→"    # U+2192, not in cp1252


class Cp1252StdoutTest(unittest.TestCase):

    def setUp(self):
        self.project = tmproot.sandbox(self, "hook_encoding_")
        self.empty_path = tmproot.sandbox(self, "hook_encoding_path_")
        state_dir = self.project / ".agentry" / "state"
        state_dir.mkdir(parents=True)
        conn = sqlite3.connect(state_dir / "run.db")
        try:
            state.init_db(conn)
            conn.execute("INSERT INTO runs (task, type, stage, stage_status, awaiting_human, pipeline, "
                         "updated) VALUES ('task-0160', 'bugfix', 'implement', 'in_progress', ?, 'build', "
                         "'2026-12-05T10:00:00Z')", (f"{BOX} checked {ARROW} done",))
            conn.commit()
        finally:
            conn.close()
        # A statusLine of the project's own keeps session_start quiet about wiring, so its output
        # is the plain-text shape and not the JSON envelope (which is ASCII-escaped and safe).
        (self.project / ".claude" / "agents").mkdir(parents=True)
        (self.project / ".claude" / "agents" / "senior-backend-dev.md").write_text(
            "---\nname: senior-backend-dev\nprofile: dev\n---\n", encoding="utf-8")
        (self.project / ".claude" / "settings.json").write_text(
            json.dumps({"statusLine": {"type": "command", "command": "mine"}}), encoding="utf-8")

    def env(self) -> dict:
        env = {**os.environ, "CLAUDE_PROJECT_DIR": str(self.project), "PYTHONIOENCODING": "cp1252",
               "PATH": str(self.empty_path)}   # no codegraph on the path: its line is not under test
        for name in ("PYTHONUTF8", "CLAUDE_ENV_FILE", "AGENTRY_ROOT"):
            env.pop(name, None)
        return env

    def run_script(self, relative, *args, payload=b""):
        done = subprocess.run([sys.executable, str(TOOLS_DIR / relative), *args], input=payload,
                              env=self.env(), capture_output=True, timeout=120)
        self.assertEqual(0, done.returncode, done.stderr.decode("utf-8", "replace"))
        return done.stdout.decode("utf-8")

    def test_session_start_resume_text_with_non_cp1252_characters_arrives(self):
        out = self.run_script("hooks/session_start.py")
        self.assertIn(f"{BOX} checked {ARROW} done", out)

    def test_state_resume_for_precompact_arrives(self):
        out = self.run_script("pipeline/state.py", "--resume")
        self.assertIn(f"{BOX} checked {ARROW} done", out)

    def test_dangerous_patterns_warning_with_a_non_cp1252_source_line_arrives(self):
        sample = self.project / "sample.py"
        sample.write_text(f"breakpoint()  # {BOX} {ARROW}\n", encoding="utf-8")
        payload = json.dumps({"tool_name": "Write", "tool_input": {"file_path": str(sample)},
                              "agent_type": "senior-backend-dev", "agent_id": "a1"}).encode("utf-8")
        out = self.run_script("hooks/dangerous_patterns.py", payload=payload)
        self.assertIn(f"breakpoint()  # {BOX} {ARROW}", out)

    def test_subagent_stop_reminder_with_a_non_cp1252_agent_name_arrives(self):
        payload = json.dumps({"agent_type": f"agent-{BOX}"}).encode("utf-8")
        out = self.run_script("hooks/subagent_stop.py", payload=payload)
        self.assertIn(f"Subagent agent-{BOX} finished.", out)


class Utf8StdoutTest(unittest.TestCase):

    def test_supervisor_ensure_running_failure_line_with_a_non_cp1252_character_arrives(self):
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="cp1252", newline="")
        failure = (False, f"cannot start {BOX}")
        with unittest.mock.patch.object(sys, "stdout", stream), \
                unittest.mock.patch.object(sys, "argv", ["supervisor.py", "--ensure-running"]), \
                unittest.mock.patch.object(supervisor, "ensure_running", return_value=failure), \
                unittest.mock.patch.object(supervisor, "log"):
            exit_code = supervisor.main()
            stream.flush()
        self.assertEqual(0, exit_code)
        self.assertEqual(f"supervisor: cannot start {BOX}\n".encode(), raw.getvalue())

    def test_a_cp1252_stdout_is_switched_to_utf8(self):
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="cp1252", newline="")
        with unittest.mock.patch.object(sys, "stdout", stream):
            paths.utf8_stdout()
            print(BOX)
            stream.flush()
        self.assertEqual(f"{BOX}\n".encode(), raw.getvalue())

    def test_a_closed_stdout_is_left_alone(self):
        stream = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        stream.close()
        with unittest.mock.patch.object(sys, "stdout", stream):
            paths.utf8_stdout()

    def test_a_stdout_that_cannot_be_reconfigured_is_left_alone(self):
        with unittest.mock.patch.object(sys, "stdout", io.StringIO()):
            paths.utf8_stdout()


if __name__ == "__main__":
    unittest.main()
