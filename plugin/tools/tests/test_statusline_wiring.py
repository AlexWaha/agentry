"""The plugin's SessionStart hook gives a project its own status line (task-0158).

A plugin cannot set `statusLine`, so session_start.status_line_setup() copies the
status line into <project>/.claude/statusline/ and points the project's
settings.local.json at the copy. Every test builds a throwaway project and a throwaway
plugin tree under the suite's temp root; nothing here touches the live workspace.
"""

# ruff: noqa: E402  (sys.path is extended before the sibling imports resolve)

from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import unittest
import unittest.mock
from pathlib import Path
from typing import ClassVar

TESTS_DIR = Path(__file__).resolve().parent
TOOLS_DIR = TESTS_DIR.parent
sys.path.insert(0, str(TOOLS_DIR / "pipeline"))
sys.path.insert(0, str(TOOLS_DIR / "hooks"))
sys.path.insert(0, str(TESTS_DIR))

import session_start
import state
import tmproot

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
FILES = session_start.STATUS_LINE_FILES


class Case(unittest.TestCase):

    def setUp(self):
        base = tmproot.sandbox(self, "statusline_wiring_")
        self.project = base / "project"
        self.plugin = base / "plugin"
        (self.project / ".claude").mkdir(parents=True)
        self.tools = self.plugin / "tools"
        self.version = "1.0.0"
        for rel in FILES:
            (self.tools / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.tools / rel).write_bytes((TOOLS_DIR / rel).read_bytes())
        self.set_version(self.version)
        self.copy = self.project / ".claude" / "statusline"
        self.local = self.project / ".claude" / "settings.local.json"
        self.shared = self.project / ".claude" / "settings.json"

    def set_version(self, version):
        manifest = self.plugin / ".claude-plugin" / "plugin.json"
        manifest.parent.mkdir(exist_ok=True)
        manifest.write_text(json.dumps({"name": "agentry", "version": version}), encoding="utf-8")

    def run_setup(self):
        """The lines the step printed."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            session_start.status_line_setup(self.project, self.tools)
        return out.getvalue()

    def snapshot(self):
        """Every file under .claude/ as (bytes, mtime_ns), to prove a run changed nothing."""
        root = self.project / ".claude"
        return {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in sorted(root.rglob("*")) if p.is_file()}

    def settings(self, path=None):
        return json.loads((path or self.local).read_text(encoding="utf-8"))


class WiringTest(Case):

    def test_a_project_without_a_status_line_gets_the_copy_the_stamp_and_the_key(self):
        printed = self.run_setup()
        self.assertEqual(session_start.STATUS_LINE, self.settings()["statusLine"])
        self.assertEqual(sorted([Path(r).name for r in FILES] + [".version", ".gitignore"]),
                         sorted(p.name for p in self.copy.iterdir()))
        self.assertEqual("*\n", (self.copy / ".gitignore").read_text(encoding="utf-8"))
        self.assertEqual("1.0.0", (self.copy / ".version").read_text(encoding="utf-8"))
        self.assertIn("wired", printed)

    def test_the_command_names_only_the_project_copy_never_a_plugin_or_development_path(self):
        self.run_setup()
        command = self.settings()["statusLine"]["command"]
        self.assertEqual('python "$CLAUDE_PROJECT_DIR/.claude/statusline/status_line.py"', command)
        for forbidden in (str(self.plugin), self.plugin.as_posix(), str(TOOLS_DIR), TOOLS_DIR.as_posix(),
                          "plugins/cache", "CLAUDE_PLUGIN_ROOT", "AGENTRY_ROOT"):
            self.assertNotIn(forbidden, command)

    def test_a_second_run_changes_no_byte_and_no_modification_time(self):
        self.run_setup()
        before = self.snapshot()
        printed = self.run_setup()
        self.assertEqual(before, self.snapshot())
        self.assertEqual("", printed)

    def test_other_keys_of_settings_local_json_survive(self):
        self.local.write_text(json.dumps({"permissions": {"allow": ["Bash(ls:*)"]}, "model": "xé"}),
                              encoding="utf-8")
        self.run_setup()
        data = self.settings()
        self.assertEqual({"allow": ["Bash(ls:*)"]}, data["permissions"])
        self.assertEqual("xé", data["model"])
        self.assertEqual(["permissions", "model", "statusLine"], list(data))

    def test_a_project_with_no_claude_directory_gets_one(self):
        (self.project / ".claude").rmdir()
        self.run_setup()
        self.assertEqual(session_start.STATUS_LINE, self.settings()["statusLine"])
        self.assertTrue((self.copy / "status_line.py").is_file())

    def test_an_empty_json_object_and_an_absent_file_are_both_wired(self):
        for raw in (None, "{}"):
            with self.subTest(raw=raw):
                self.local.unlink(missing_ok=True)
                if raw is not None:
                    self.local.write_text(raw, encoding="utf-8")
                self.run_setup()
                self.assertEqual({"statusLine": session_start.STATUS_LINE}, self.settings())

    def test_a_write_the_filesystem_refuses_is_reported_and_leaves_settings_and_no_temp_file(self):
        self.local.write_text('{"model": "x"}', encoding="utf-8")
        real = os.replace

        def refuse_settings_local(src, dst):
            if Path(dst).name == "settings.local.json":
                raise PermissionError("denied")
            return real(src, dst)

        with unittest.mock.patch.object(session_start.os, "replace", side_effect=refuse_settings_local):
            printed = self.run_setup()
        self.assertEqual("status line: could not set it up: denied\n", printed)
        self.assertEqual(b'{"model": "x"}', self.local.read_bytes())
        self.assertEqual([], [p.name for p in (self.project / ".claude").rglob("*.tmp")])
        self.assertTrue((self.copy / "status_line.py").is_file())

    def test_a_write_that_fails_halfway_removes_its_temp_file(self):
        target = self.project / ".claude" / "secret.json"

        def half_written(tmp):
            tmp.write_text("partial", encoding="utf-8")
            raise OSError("disk full")

        with self.assertRaises(OSError):
            session_start.replace_atomically(target, half_written)
        self.assertEqual([], list(target.parent.glob("*.tmp")))
        self.assertFalse(target.exists())

    def test_the_temp_name_is_unique_to_the_process_so_racing_sessions_do_not_collide(self):
        seen = []
        real = os.replace

        def spy(src, dst):
            seen.append(Path(src).name)
            return real(src, dst)

        with unittest.mock.patch.object(session_start.os, "replace", side_effect=spy):
            self.run_setup()
        self.assertTrue(seen)
        self.assertTrue(all(f".{os.getpid()}.tmp" in name for name in seen), seen)

    def test_no_temp_file_is_left_behind(self):
        self.run_setup()
        self.assertEqual([], [p.name for p in (self.project / ".claude").rglob("*.tmp")])


class ForeignStatusLineTest(Case):

    FOREIGN: ClassVar[dict] = {"statusLine": {"type": "command", "command": "my-own-line"}}

    def test_a_foreign_status_line_in_settings_local_json_is_untouched_and_nothing_is_copied(self):
        text = json.dumps(self.FOREIGN, indent=4)
        self.local.write_text(text, encoding="utf-8")
        before = self.local.read_bytes()
        self.assertEqual("", self.run_setup())
        self.assertEqual(before, self.local.read_bytes())
        self.assertFalse(self.copy.exists())

    def test_a_status_line_in_settings_json_wins_even_when_it_is_ours(self):
        for value in (self.FOREIGN["statusLine"], session_start.STATUS_LINE):
            with self.subTest(value=value):
                self.shared.write_text(json.dumps({"statusLine": value}), encoding="utf-8")
                self.assertEqual("", self.run_setup())
                self.assertFalse(self.local.exists())
                self.assertFalse(self.copy.exists())

    def test_ours_already_in_settings_local_json_is_left_alone_but_its_copy_is_restored(self):
        self.run_setup()
        written = self.local.read_bytes()
        (self.copy / "state.py").unlink()
        self.run_setup()
        self.assertEqual(written, self.local.read_bytes())
        self.assertTrue((self.copy / "state.py").is_file())


class UnreadableSettingsTest(Case):

    def test_malformed_settings_local_json_is_left_byte_identical_and_reported(self):
        for name, raw in (("truncated", b'{"permissions": {'), ("a list", b"[1, 2]"), ("empty", b"")):
            with self.subTest(name):
                self.local.write_bytes(raw)
                printed = self.run_setup()
                self.assertEqual(raw, self.local.read_bytes())
                self.assertIn("settings.local.json is unreadable", printed)
                self.assertEqual(1, len(printed.strip().splitlines()))
                self.assertFalse(self.copy.exists())

    def test_malformed_settings_json_stops_the_wiring_and_is_left_alone(self):
        self.shared.write_bytes(b"{not json")
        printed = self.run_setup()
        self.assertEqual(b"{not json", self.shared.read_bytes())
        self.assertIn("settings.json is unreadable", printed)
        self.assertFalse(self.local.exists())

    def test_the_hook_still_exits_zero_when_a_settings_file_is_malformed(self):
        self.local.write_bytes(b"{")
        env = {**os.environ, "CLAUDE_PROJECT_DIR": str(self.project), "PYTHONIOENCODING": "utf-8"}
        env.pop("CLAUDE_ENV_FILE", None)
        done = subprocess.run([sys.executable, str(TOOLS_DIR / "hooks" / "session_start.py")], env=env,
                              capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual(b"{", self.local.read_bytes())
        out = json.loads(done.stdout)
        self.assertIn("settings.local.json is unreadable", out["systemMessage"])
        self.assertIn("settings.local.json is unreadable", out["hookSpecificOutput"]["additionalContext"])

    def test_json_nested_too_deep_for_the_parser_is_unreadable_not_a_crash(self):
        self.local.write_bytes(b"[" * 200000)
        printed = self.run_setup()
        self.assertIn("settings.local.json is unreadable", printed)
        self.assertEqual(b"[" * 200000, self.local.read_bytes())

    def test_a_settings_file_that_is_not_utf8_is_unreadable_not_a_crash(self):
        self.local.write_bytes(b"\xff\xfe{}")
        self.assertIn("settings.local.json is unreadable", self.run_setup())
        self.assertEqual(b"\xff\xfe{}", self.local.read_bytes())


class MainTest(Case):
    """session_start.main() with every other step replaced by a mock."""

    STEPS = ("export_roots", "cleanup_nul", "pipeline_mode", "codegraph_sync", "codebase_memory_check")

    def run_main(self, setup=None):
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(unittest.mock.patch.object(session_start, "ROOT", self.project))
            stack.enter_context(unittest.mock.patch.object(session_start, "TOOLS_DIR", self.tools))
            steps = {name: stack.enter_context(unittest.mock.patch.object(session_start, name))
                     for name in self.STEPS}
            stack.enter_context(unittest.mock.patch.object(session_start, "pipeline_resume", return_value=""))
            if setup is not None:
                stack.enter_context(unittest.mock.patch.object(session_start, "status_line_setup",
                                                               side_effect=setup))
            stack.enter_context(contextlib.redirect_stdout(out))
            code = session_start.main()
        return code, steps, out.getvalue()

    def test_the_wired_line_reaches_the_user_as_the_system_message_and_the_model_as_context(self):
        code, _, raw = self.run_main()
        line = ("status line: wired into .claude/settings.local.json (copy in .claude/statusline/); "
                "it shows from the next session start")
        out = json.loads(raw)
        self.assertEqual(0, code)
        self.assertEqual(line, out["systemMessage"])
        self.assertEqual(line, out["hookSpecificOutput"]["additionalContext"])

    def test_a_quiet_second_start_prints_nothing(self):
        self.run_main()
        code, _, raw = self.run_main()
        self.assertEqual((0, ""), (code, raw))

    def test_a_status_line_step_that_raises_is_reported_and_the_other_steps_still_run(self):
        def boom(*_):
            raise RuntimeError("boom\nsecond line")

        code, steps, raw = self.run_main(setup=boom)
        self.assertEqual(0, code)
        self.assertEqual("status line: setup failed (RuntimeError: boom second line)",
                         json.loads(raw)["systemMessage"])
        for name, step in steps.items():
            self.assertTrue(step.called, f"{name} did not run after the status line step raised")


class RefreshTest(Case):

    def test_a_new_plugin_version_replaces_the_copy_and_the_stamp(self):
        self.run_setup()
        (self.copy / "status_line.py").write_text("# stale\n", encoding="utf-8")
        self.set_version("1.1.0")
        self.run_setup()
        self.assertEqual((TOOLS_DIR / "hooks" / "status_line.py").read_bytes(),
                         (self.copy / "status_line.py").read_bytes())
        self.assertEqual("1.1.0", (self.copy / ".version").read_text(encoding="utf-8"))

    def test_a_new_plugin_version_replaces_every_one_of_the_copied_files(self):
        self.run_setup()
        for path in self.copy.glob("*.py"):
            path.write_text("# stale\n", encoding="utf-8")
        self.set_version("1.1.0")
        self.run_setup()
        for rel in FILES:
            with self.subTest(rel):
                self.assertEqual((TOOLS_DIR / rel).read_bytes(), (self.copy / Path(rel).name).read_bytes())

    def test_the_same_version_leaves_a_hand_edited_copy_alone(self):
        self.run_setup()
        (self.copy / "status_line.py").write_text("# mine\n", encoding="utf-8")
        self.run_setup()
        self.assertEqual("# mine\n", (self.copy / "status_line.py").read_text(encoding="utf-8"))

    def test_a_missing_file_is_restored_at_the_same_version(self):
        self.run_setup()
        (self.copy / "waiting.py").unlink()
        self.run_setup()
        self.assertTrue((self.copy / "waiting.py").is_file())

    def test_a_missing_gitignore_is_restored_at_the_same_version(self):
        self.run_setup()
        (self.copy / ".gitignore").unlink()
        self.run_setup()
        self.assertEqual("*\n", (self.copy / ".gitignore").read_text(encoding="utf-8"))

    def test_a_corrupt_stamp_makes_the_copy_stale_instead_of_crashing(self):
        self.run_setup()
        (self.copy / ".version").write_bytes(b"\xff\xfe\xfd")
        (self.copy / "status_line.py").write_text("# stale\n", encoding="utf-8")
        self.assertEqual("", self.run_setup())
        self.assertEqual("1.0.0", (self.copy / ".version").read_text(encoding="utf-8"))
        self.assertEqual((TOOLS_DIR / "hooks" / "status_line.py").read_bytes(),
                         (self.copy / "status_line.py").read_bytes())


def local_imports(path: Path, known: set[str], functions: bool) -> set[str]:
    """Names of local modules `path` imports at module level (and inside functions when
    `functions`). An import inside a `try` body is optional by design (state.py wraps
    events.py that way) and is not counted."""
    found: set[str] = set()

    def visit(node, in_function: bool, optional: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Import):
                names = [alias.name.split(".")[0] for alias in child.names]
            elif isinstance(child, ast.ImportFrom) and child.level == 0 and child.module:
                names = [child.module.split(".")[0]]
            else:
                names = []
            if not optional and (functions or not in_function):
                found.update(n for n in names if n in known)
            if isinstance(child, ast.Try):
                for stmt in child.body:
                    visit_one(stmt, in_function, True)
                for stmt in [*child.handlers, *child.orelse, *child.finalbody]:
                    visit_one(stmt, in_function, optional)
            else:
                is_def = isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                visit(child, in_function or is_def, optional)

    def visit_one(stmt, in_function: bool, optional: bool) -> None:
        holder = ast.Module(body=[stmt], type_ignores=[])
        visit(holder, in_function, optional)

    visit(ast.parse(path.read_text(encoding="utf-8")), False, False)
    return found


class CopyTest(Case):

    def test_the_copied_files_are_exactly_the_local_modules_status_line_imports_transitively(self):
        dirs = (TOOLS_DIR, TOOLS_DIR / "hooks", TOOLS_DIR / "pipeline")
        where = {p.stem: p for d in dirs for p in d.glob("*.py")}
        known = set(where)
        closure, todo = set(), ["status_line"]
        while todo:
            name = todo.pop()
            if name in closure:
                continue
            closure.add(name)
            # status_line.py imports its helpers inside functions, on the render path
            todo.extend(local_imports(where[name], known, functions=name == "status_line"))
        self.assertEqual({Path(rel).stem for rel in FILES}, closure)

    def test_every_copied_file_is_byte_equal_to_its_plugin_source(self):
        session_start.refresh_status_line_copy(self.project, TOOLS_DIR)
        for rel in FILES:
            with self.subTest(rel):
                self.assertEqual((TOOLS_DIR / rel).read_bytes(), (self.copy / Path(rel).name).read_bytes())

    def test_the_copy_alone_renders_the_status_line_with_no_plugin_on_the_path(self):
        self.run_setup()
        db = self.project / ".agentry" / "state" / "run.db"
        db.parent.mkdir(parents=True)
        conn = sqlite3.connect(db)
        try:
            state.init_db(conn)
            conn.execute("INSERT INTO runs (task, type, stage, stage_status, awaiting_human, pipeline, "
                         "updated) VALUES ('task-0900', 'feature', 'review', 'in_progress', '', "
                         "'build', 'now')")
            conn.commit()
        finally:
            conn.close()
        env = {k: v for k, v in os.environ.items()
               if k not in ("PYTHONPATH", "PIPELINE_LANE", "AGENTRY_ROOT", "CLAUDE_PLUGIN_ROOT")}
        env["CLAUDE_PROJECT_DIR"] = str(self.project)
        # PYTHONPATH and the plugin variables are gone and cwd is not the project: only the copy is left
        done = subprocess.run([sys.executable, str(self.copy / "status_line.py")], env=env,
                              cwd=self.project.parent, input="{}", capture_output=True, text=True, timeout=60)
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual("", done.stderr)
        self.assertEqual("Task: task-0900 (review) | Mode: build | Approvals: manual | Swarm: off",
                         ANSI_RE.sub("", done.stdout.strip()))
        self.assertIn("\x1b[", done.stdout)


if __name__ == "__main__":
    unittest.main()
