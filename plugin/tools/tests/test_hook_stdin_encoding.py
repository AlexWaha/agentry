"""task-0161: a hook must decode its stdin payload as UTF-8 whatever the code page is.

On Windows a hook's stdin is a pipe that Python opens with the ANSI code page. Claude Code writes
UTF-8, so json.load(sys.stdin) decodes it as cp1252, and the UTF-8 continuation bytes 0x81, 0x8D,
0x8F, 0x90 (the Cyrillic letters below) are undefined there: UnicodeDecodeError, which each hook's
fail-open handler turned into "no payload". Every test runs the real entry point as a subprocess
with a cp1252 stdin and a payload carrying those letters, and asserts the hook ACTS on it.
"""

# ruff: noqa: E402  (sys.path is extended before the sibling imports resolve)

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import unittest
import unittest.mock
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
TOOLS_DIR = TESTS_DIR.parent
sys.path.insert(0, str(TOOLS_DIR))
sys.path.insert(0, str(TESTS_DIR))

import paths
import tmproot

CYRILLIC = "сэяА"   # UTF-8: D1 81, D1 8D, D1 8F, D0 90: all undefined in cp1252
SMALL_RULE = "rule body that must arrive\n"


class Cp1252StdinTest(unittest.TestCase):

    def setUp(self):
        self.project = tmproot.sandbox(self, "hook_stdin_")
        self.empty_path = tmproot.sandbox(self, "hook_stdin_path_")
        agents = self.project / ".claude" / "agents"
        agents.mkdir(parents=True)
        (agents / "senior-backend-dev.md").write_text(
            "---\nname: senior-backend-dev\nprofile: dev\nrules: [alpha.md]\n---\n", encoding="utf-8")
        self.rules = self.project / ".claude" / "rules"
        self.rules.mkdir()
        (self.rules / "alpha.md").write_text(SMALL_RULE, encoding="utf-8")

    def env(self) -> dict:
        env = {**os.environ, "CLAUDE_PROJECT_DIR": str(self.project), "PYTHONIOENCODING": "cp1252",
               "PYTHONUTF8": "0", "PATH": str(self.empty_path)}
        env.pop("AGENTRY_ROOT", None)
        return env

    def payload(self, **fields) -> bytes:
        return json.dumps({**fields, "cwd": f"C:/Users/{CYRILLIC}"}, ensure_ascii=False).encode("utf-8")

    def run_command(self, argv, payload):
        done = subprocess.run([sys.executable, *argv], input=payload, env=self.env(),
                              capture_output=True, timeout=120)
        return done.returncode, done.stdout.decode("utf-8"), done.stderr.decode("utf-8", "replace")

    def test_the_payload_really_holds_bytes_cp1252_cannot_decode(self):
        with self.assertRaises(UnicodeDecodeError):
            self.payload().decode("cp1252")

    def test_dangerous_patterns_acts_on_a_payload_with_cyrillic(self):
        sample = self.project / "sample.py"
        sample.write_text("breakpoint()\n", encoding="utf-8")
        payload = self.payload(tool_name="Write", tool_input={"file_path": str(sample)},
                               agent_type="senior-backend-dev", agent_id="a1")
        code, out, err = self.run_command([str(TOOLS_DIR / "hooks" / "dangerous_patterns.py")], payload)
        self.assertEqual((0, ""), (code, err))
        self.assertIn("sample.py:1: breakpoint()", out)

    def test_subagent_stop_acts_on_a_payload_with_cyrillic(self):
        code, out, err = self.run_command([str(TOOLS_DIR / "hooks" / "subagent_stop.py")],
                                          self.payload(agent_type="reviewer"))
        self.assertEqual((0, ""), (code, err))
        self.assertIn("Subagent reviewer finished.", out)

    def test_stop_gate_arms_the_backstop_from_a_payload_with_cyrillic(self):
        script = ("import sys; sys.path.insert(0, sys.argv[1]); import stop_gate; "
                  "stop_gate.decide = lambda: print(stop_gate.STOP_HOOK_ACTIVE) or 0; stop_gate.main()")
        code, out, err = self.run_command(["-c", script, str(TOOLS_DIR / "pipeline")],
                                          self.payload(hook_event_name="Stop", stop_hook_active=True))
        self.assertEqual((0, "True"), (code, out.strip()), err)

    def test_inject_rules_reads_the_agent_type_from_a_payload_with_cyrillic(self):
        agents = self.project / ".claude" / "agents"
        argv = [str(TOOLS_DIR / "hooks" / "inject_rules.py"), "--agents-dir", str(agents),
                "--rules-dir", str(self.rules), "--chunk", "1"]
        code, out, err = self.run_command(argv, self.payload(agent_type="senior-backend-dev"))
        self.assertEqual(0, code, err)
        self.assertIn(SMALL_RULE.strip(), json.loads(out)["hookSpecificOutput"]["additionalContext"])

    def test_main_thread_rules_recognises_a_subagent_payload_with_cyrillic(self):
        # A subagent payload delivers nothing (the agent_type guard). With the payload lost the hook
        # took the sender for the main thread and delivered the rules, after a stderr warning.
        argv = [str(TOOLS_DIR / "hooks" / "main_thread_rules.py"), "--chunk", "1"]
        code, out, err = self.run_command(argv, self.payload(agent_type="senior-backend-dev"))
        self.assertEqual((0, "", ""), (code, out, err))


    def test_both_edit_gates_still_refuse_a_real_em_dash_beside_cyrillic(self):
        # pretool_gate and agent_gate read the payload through pretool_gate.read_payload, which now
        # delegates to paths.read_stdin_text. A lost payload would fail open (exit 0); a refusal
        # (exit 2) proves the gate parsed the Cyrillic payload and acted on it.
        content = f"{CYRILLIC} note " + chr(0x2014) + " with a real dash"
        payload = self.payload(tool_name="Write",
                               tool_input={"file_path": ".agentry/tasks/note.md", "content": content})
        for script, args in (("pretool_gate.py", []), ("agent_gate.py", ["--profile", "dev"])):
            with self.subTest(script=script):
                code, _, err = self.run_command([str(TOOLS_DIR / "pipeline" / script), *args], payload)
                self.assertEqual(2, code, err)
                self.assertIn("em dash", err)

    def entry_points(self):
        """Every hook that parses its stdin payload, as (name, argv) for run_command."""
        stop_gate = ("import sys; sys.path.insert(0, sys.argv[1]); import stop_gate; "
                     "stop_gate.decide = lambda: print(stop_gate.STOP_HOOK_ACTIVE) or 0; stop_gate.main()")
        agents = self.project / ".claude" / "agents"
        return [
            ("dangerous_patterns", [str(TOOLS_DIR / "hooks" / "dangerous_patterns.py")]),
            ("subagent_stop", [str(TOOLS_DIR / "hooks" / "subagent_stop.py")]),
            ("stop_gate", ["-c", stop_gate, str(TOOLS_DIR / "pipeline")]),
            ("inject_rules", [str(TOOLS_DIR / "hooks" / "inject_rules.py"), "--agents-dir", str(agents),
                              "--rules-dir", str(self.rules), "--chunk", "1"]),
            ("pretool_gate", [str(TOOLS_DIR / "pipeline" / "pretool_gate.py")]),
            ("agent_gate", [str(TOOLS_DIR / "pipeline" / "agent_gate.py"), "--profile", "dev"]),
        ]

    def assert_fails_open(self, payload):
        for name, argv in self.entry_points():
            with self.subTest(hook=name):
                code, _, err = self.run_command(argv, payload)
                self.assertEqual(0, code, err)
                self.assertNotIn("Traceback", err)

    def test_every_hook_fails_open_on_an_empty_stdin(self):
        self.assert_fails_open(b"")

    def test_every_hook_fails_open_on_a_payload_that_is_not_utf8(self):
        self.assert_fails_open(b'{"agent_type": "\xff\xfe"}')

    def test_every_hook_fails_open_on_a_payload_with_a_utf8_bom(self):
        # json refuses a leading BOM; before the fix the cp1252 decode refused it too. Claude Code
        # never writes one, so the pinned behaviour is the quiet fail-open, not a decode.
        self.assert_fails_open(b"\xef\xbb\xbf" + self.payload(agent_type="reviewer"))


class ReadStdinTextTest(unittest.TestCase):

    def test_bytes_from_the_binary_buffer_are_decoded_as_utf8(self):
        stream = io.TextIOWrapper(io.BytesIO(CYRILLIC.encode("utf-8")), encoding="cp1252")
        with unittest.mock.patch.object(sys, "stdin", stream):
            self.assertEqual(CYRILLIC, paths.read_stdin_text())

    def test_a_stdin_without_a_buffer_is_read_as_text(self):
        with unittest.mock.patch.object(sys, "stdin", io.StringIO(CYRILLIC)):
            self.assertEqual(CYRILLIC, paths.read_stdin_text())

    def test_bytes_that_are_not_utf8_raise_a_value_error(self):
        stream = io.TextIOWrapper(io.BytesIO(b"\xff\xfe"), encoding="cp1252")
        with unittest.mock.patch.object(sys, "stdin", stream), self.assertRaises(ValueError):
            paths.read_stdin_text()


if __name__ == "__main__":
    unittest.main()
