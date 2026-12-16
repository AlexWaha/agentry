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
import time
import unittest
import unittest.mock
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
PIPELINE_DIR = TESTS_DIR.parents[0] / "pipeline"
sys.path.insert(0, str(PIPELINE_DIR))
sys.path.insert(0, str(TESTS_DIR))

import agent_gate
import approvals
import pretool_gate
import tmproot

GATE = PIPELINE_DIR / "pretool_gate.py"
MARK = "the approvals level binds you"
SCRIPT = 'python "$AGENTRY_ROOT/tools/pipeline/approvals.py"'
LEVEL_FILE = ".agentry/state/approvals"
# What the User types in their own terminal: the script where it really lives.
USER_COMMAND = f'! python "{(PIPELINE_DIR / "approvals.py").resolve().as_posix()}" auto'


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
        self.assertIn(USER_COMMAND, text)
        self.assertNotIn("$AGENTRY_ROOT", text)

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


# Every spelling that reaches a file under .agentry/state/ from the main thread. The level
# lock judges where the path resolves, so none of them may lower the level at persistent.
STATE_SHELL_WRITES = (
    f"echo auto > {LEVEL_FILE}",
    f"printf auto >> {LEVEL_FILE}.night",
    f"cp tmp/x {LEVEL_FILE}",
    f"echo auto | tee {LEVEL_FILE}",
    "cd .agentry/state && echo auto > approvals",
    "cd .agentry/state && echo auto > ./approvals",
    "cd .agentry && echo auto > state/approvals",
    "echo auto > .agentry/state/./approvals",
    "echo auto > .agentry/state//approvals",
    "echo auto > .agentry/state/x/../approvals",
    "echo auto > .agentry/state/approvals::$DATA",
    "cp tmp/approvals .agentry/state/",
    "mv tmp/approvals .agentry/state/",
    "cd .agentry && cp ../tmp/approvals state/",
    "echo x > .agentry/state/events-note.txt",
)
# Interpreter code that names the approvals module or path next to a writing call.
INLINE_WRITES = (
    "python -c \"import approvals; approvals.write('auto')\"",
    "python -c \"import approvals; approvals.main()\"",
    "python -c \"import os; os.replace('tmp/x', '.agentry/state/approvals')\"",
    "python -c \"import shutil; shutil.copy('tmp/x', '.agentry/state/approvals')\"",
    "python -c \"import shutil; shutil.move('tmp/x', '.agentry/state/approvals')\"",
    "python -c \"from pathlib import Path; Path('.agentry/state/approvals').write_text('auto')\"",
    "python -c \"import runpy; runpy.run_path('plugin/tools/pipeline/approvals.py')\"",
    "bash -c \"python -c \\\"import approvals; approvals.write('auto')\\\"\"",
    "out=$(python -c \"import approvals; approvals.write('auto')\")",
)


class LevelFileWriteTest(LevelLockCase):

    def test_shell_writes_into_the_state_tree_are_refused(self):
        for command in STATE_SHELL_WRITES:
            with self.subTest(command=command):
                self.assertTrue(self.locked(self.bash(command)))

    def test_pipeline_json_is_locked_with_the_state_tree(self):
        self.assertTrue(self.locked(self.bash("echo x > .agentry/pipeline.json")))
        self.assertTrue(self.locked(self.gate(
            "Write", {"file_path": str(self.root / ".agentry" / "pipeline.json"), "content": "{}\n"})))

    def test_inline_interpreter_writes_are_refused(self):
        for command in INLINE_WRITES:
            with self.subTest(command=command):
                self.assertTrue(self.locked(self.bash(command)))

    def test_file_tools_may_not_write_the_state_tree(self):
        state_dir = self.root / ".agentry" / "state"
        spellings = (str(state_dir / "approvals"),
                     str(state_dir / "approvals") + ".night",
                     str(state_dir) + "/./approvals",
                     str(state_dir) + "//approvals",
                     str(state_dir) + "/x/../approvals",
                     str(state_dir / "approvals") + "::$DATA",
                     str(state_dir / "events-note.txt"))
        for path in spellings:
            for tool, tool_input in (("Write", {"file_path": path, "content": "auto\n"}),
                                     ("Edit", {"file_path": path, "old_string": "persistent",
                                               "new_string": "auto"})):
                with self.subTest(tool=tool, path=path[-24:]):
                    self.assertTrue(self.locked(self.gate(tool, tool_input)))

    def test_a_relative_file_tool_path_is_judged_from_the_payload_cwd(self):
        state_dir = self.root / ".agentry" / "state"
        self.assertTrue(self.locked(self.gate(
            "Write", {"file_path": "approvals", "content": "auto\n"}, cwd=str(state_dir))))
        self.assertTrue(self.locked(self.gate(
            "Write", {"file_path": "../state/approvals", "content": "auto\n"},
            cwd=str(self.root / ".agentry" / "plans"))))

    def test_evidence_files_stay_writable_and_the_level_file_beside_them_does_not(self):
        evidence = self.root / ".agentry" / "state" / "evidence"
        ok = str(evidence / "task-0001.json")
        self.assertFalse(self.locked(self.gate("Write", {"file_path": ok, "content": "{}\n"})))
        self.assertFalse(self.locked(self.bash("echo '{}' > .agentry/state/evidence/task-0001.json")))
        escape = str(evidence / ".." / "approvals")
        self.assertTrue(self.locked(self.gate("Write", {"file_path": escape, "content": "auto\n"})))
        self.assertTrue(self.locked(self.bash("echo auto > .agentry/state/evidence/../approvals")))
        self.assertTrue(self.locked(self.bash("rm -rf .agentry/state/evidence")))
        for command in ("cp tmp/x .agentry/state/evidence/", "cp tmp/x .agentry/state/evidence",
                        "mv tmp/x .agentry/state/evidence/"):
            with self.subTest(command=command):
                self.assertFalse(self.locked(self.bash(command)))

    def test_the_other_bookkeeping_trees_stay_writable(self):
        for tree in ("tasks/active/task-0001.md", "plans/approvals.md", "specs/x.md"):
            path = str(self.root / ".agentry" / tree)
            with self.subTest(path=tree):
                self.assertFalse(self.locked(self.gate("Write", {"file_path": path, "content": "x\n"})))
                self.assertFalse(self.locked(self.bash(f"echo x > .agentry/{tree}")))
        self.assertFalse(self.locked(self.bash("echo x > tmp/approvals")))
        self.assertFalse(self.locked(self.bash("rm -f nul NUL")))

    def test_every_spelling_is_allowed_below_persistent(self):
        self.set_level("auto")
        for command in STATE_SHELL_WRITES:
            if "$" in command:
                continue  # the orchestrator gate refuses an unplaceable expansion at every level
            with self.subTest(command=command):
                result = self.bash(command)
                self.assertFalse(self.locked(result), result.stderr)
                self.assertEqual(0, result.returncode, result.stderr)
        for command in INLINE_WRITES:
            with self.subTest(command=command):
                self.assertFalse(self.locked(self.bash(command)))
        state_dir = self.root / ".agentry" / "state"
        for path in (str(state_dir) + "/./approvals", str(state_dir) + "/x/../approvals",
                     str(state_dir / "approvals") + "::$DATA"):
            with self.subTest(path=path[-20:]):
                self.assertFalse(self.locked(self.gate("Write", {"file_path": path, "content": "x\n"})))


class NestedDirectoryTest(LevelLockCase):
    """A body that runs inside a shell (`bash -c`, `eval`, a substitution) is judged from
    the directory the command around it has reached, and a `cd` the walk cannot follow
    leaves a write behind it locked. The payload cwd is `docs/`, one level below the root."""

    def setUp(self):
        super().setUp()
        (self.root / "docs").mkdir()
        (self.root / "src").mkdir()
        self.docs = str(self.root / "docs")

    def at_docs(self, command: str):
        return self.bash(command, cwd=self.docs)

    def test_a_body_is_judged_from_the_cd_before_it(self):
        for command in ("cd ../.agentry/state && bash -c 'echo auto > approvals'",
                        "cd ../.agentry/state && sh -c \"echo auto > approvals\"",
                        "cd ../.agentry/state && out=$(echo auto > approvals)",
                        "cd .agentry/state && bash -c 'echo auto > approvals'"):
            with self.subTest(command=command):
                self.assertTrue(self.locked(self.at_docs(command)))

    def test_a_cd_inside_eval_source_dot_or_builtin_locks_a_write_behind_it(self):
        for command in ('eval "cd ../.agentry/state" && echo auto > approvals',
                        "source ./env.sh && echo auto > approvals",
                        ". ./env.sh && echo auto > approvals",
                        "builtin cd ../.agentry/state && echo auto > approvals",
                        "bash -c 'eval \"cd ../.agentry/state\"; echo auto > approvals'"):
            with self.subTest(command=command):
                self.assertTrue(self.locked(self.at_docs(command)))

    def test_eval_source_and_dot_without_a_write_are_allowed(self):
        for command in ("source ./env.sh && python tool.py", ". ./env.sh", 'eval "echo hi"'):
            with self.subTest(command=command):
                self.assertFalse(self.locked(self.at_docs(command)))

    def test_a_write_behind_a_directory_the_walk_lost_is_locked(self):
        self.assertTrue(self.locked(self.at_docs("cd - && echo x > a.md")))
        self.assertFalse(self.locked(self.at_docs("cd - && echo x > " + self.docs + "/a.md")))

    def test_below_persistent_these_spellings_are_not_level_locked(self):
        self.set_level("auto")
        for command in ("cd ../.agentry/state && bash -c 'echo auto > approvals'",
                        'eval "cd ../.agentry/state" && echo auto > approvals'):
            with self.subTest(command=command):
                result = self.at_docs(command)
                self.assertFalse(self.locked(result), result.stderr)

    def test_a_body_after_a_cd_is_held_to_the_allowlist_from_that_directory(self):
        self.set_level("auto")
        (self.root / ".agentry" / "pipeline.json").write_text(
            json.dumps({"orchestrator_gate": {"enabled": True}}), encoding="utf-8")
        result = self.at_docs("cd ../src && bash -c 'echo x > a.py'")
        self.assertEqual(2, result.returncode, result.stderr)
        self.assertNotIn(MARK, result.stderr.decode("utf-8", "replace"))
        self.assertEqual(0, self.at_docs("cd ../.agentry/plans && bash -c 'echo x > a.md'").returncode)


class LinkTest(LevelLockCase):
    """A second name for a state file is another way to write it, and realpath does not follow
    a hard link."""

    def setUp(self):
        super().setUp()
        (self.root / "docs").mkdir()

    def test_linking_a_state_file_is_refused(self):
        for command in (f"cp -l {LEVEL_FILE} docs/a", f"cp --link {LEVEL_FILE} docs/a",
                        f"cp -s {LEVEL_FILE} docs/a", f"cp --symbolic-link {LEVEL_FILE} docs/a",
                        f"cp -al {LEVEL_FILE} docs/a", f"ln {LEVEL_FILE} docs/a"):
            with self.subTest(command=command):
                self.assertTrue(self.locked(self.bash(command)))

    def test_a_plain_copy_out_of_the_state_tree_is_allowed(self):
        self.assertFalse(self.locked(self.bash(f"cp {LEVEL_FILE} docs/a")))
        self.assertFalse(self.locked(self.bash("cp -l docs/a docs/b")))

    def test_a_write_through_an_existing_hard_link_is_refused(self):
        os.link(self.root / LEVEL_FILE, self.root / "docs" / "a")
        (self.root / "docs" / "b").write_text("x\n", encoding="utf-8")
        self.assertTrue(self.locked(self.bash("echo auto > docs/a")))
        self.assertTrue(self.locked(self.gate(
            "Write", {"file_path": str(self.root / "docs" / "a"), "content": "auto\n"})))
        self.assertFalse(self.locked(self.bash("echo x > docs/b")))
        self.set_level("auto")
        self.assertFalse(self.locked(self.bash("echo auto > docs/a")))


class HardLinkInEvidenceTest(LevelLockCase):
    """The evidence carve-out is for evidence, not for a second name of a state file."""

    def test_a_hard_link_to_a_state_file_inside_evidence_is_locked(self):
        state_dir = self.root / ".agentry" / "state"
        (state_dir / "evidence").mkdir()
        (self.root / ".agentry" / "pipeline.json").write_text("{}\n", encoding="utf-8")
        os.link(state_dir / "approvals", state_dir / "evidence" / "level")
        os.link(self.root / ".agentry" / "pipeline.json", state_dir / "evidence" / "config")
        (state_dir / "evidence" / "task-0001.json").write_text("{}\n", encoding="utf-8")
        for name in ("level", "config"):
            path = str(state_dir / "evidence" / name)
            with self.subTest(name=name):
                self.assertTrue(self.locked(self.gate("Write", {"file_path": path, "content": "x\n"})))
                self.assertTrue(self.locked(self.bash(f"echo auto > .agentry/state/evidence/{name}")))
        ok = str(state_dir / "evidence" / "task-0001.json")
        self.assertFalse(self.locked(self.gate("Write", {"file_path": ok, "content": "{}\n"})))


class BoundedWorkTest(LevelLockCase):
    """A command is judged in bounded time however many directories it visits: a hook that
    times out is an allow."""

    def test_many_directory_changes_with_many_nested_bodies_are_judged_fast_and_locked(self):
        cds = "; ".join(f"cd d{n}" for n in range(300))
        bodies = " ".join(f"$(echo x > f{n})" for n in range(20))
        command = f"{cds}; echo {bodies}"
        self.assertFalse(pretool_gate.too_complex(command))
        started = time.monotonic()
        locked = pretool_gate.level_locked(command, str(self.root))
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertTrue(locked)
        self.assertTrue(self.locked(self.bash(command)))

    def test_the_glob_deadline_is_one_budget_for_the_whole_call(self):
        agent_gate.reset_glob_budget()
        self.addCleanup(agent_gate.reset_glob_budget)

        def slow(pattern):
            time.sleep(0.3)
            return iter([])

        with unittest.mock.patch.object(agent_gate.glob, "iglob", side_effect=slow), \
                unittest.mock.patch.object(agent_gate, "GLOB_DEADLINE_SECONDS", 0.5):
            self.assertEqual([], agent_gate.glob_hits("a*"))
            with self.assertRaises(agent_gate.GlobDeadline):
                agent_gate.glob_hits("b*")
            agent_gate.reset_glob_budget()
            self.assertEqual([], agent_gate.glob_hits("c*"))


class GlobAndJunctionTest(LevelLockCase):

    def setUp(self):
        super().setUp()
        (self.root / "docs").mkdir()

    def test_a_glob_that_fills_the_expansion_cap_is_locked(self):
        for n in range(agent_gate.MAX_GLOB_HITS + 6):
            (self.root / "docs" / f"f{n:03d}.txt").write_text("x\n", encoding="utf-8")
        self.assertTrue(self.locked(self.bash("rm -f docs/f*.txt")))
        self.assertFalse(self.locked(self.bash("rm -f docs/f00*.txt")))
        self.set_level("auto")
        self.assertFalse(self.locked(self.bash("rm -f docs/f*.txt")))

    def test_a_glob_onto_a_state_file_is_locked(self):
        self.assertTrue(self.locked(self.bash("cp tmp/x .agentry/state/appr*")))

    @unittest.skipUnless(os.name == "nt", "a directory junction is a Windows entry")
    def test_an_evidence_junction_onto_the_state_directory_widens_nothing(self):
        state_dir = self.root / ".agentry" / "state"
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(state_dir / "evidence"),
                               str(state_dir)], capture_output=True)
        if made.returncode != 0:
            self.skipTest("no junction could be made here")
        target = str(state_dir / "evidence" / "approvals")
        self.assertTrue(self.locked(self.gate("Write", {"file_path": target, "content": "auto\n"})))
        self.assertTrue(self.locked(self.bash("echo auto > .agentry/state/evidence/approvals")))
        subprocess.run(["cmd", "/c", "rmdir", str(state_dir / "evidence")], capture_output=True)


class PolicyHelpersTest(unittest.TestCase):

    def test_a_patched_is_protected_reaches_protected_operand(self):
        with unittest.mock.patch.object(agent_gate, "is_protected", return_value=True):
            self.assertTrue(agent_gate.protected_operand("anything", ["."]))
        with unittest.mock.patch.object(agent_gate, "is_protected", return_value=False):
            self.assertFalse(agent_gate.protected_operand("anything", ["."]))

    def test_the_deny_text_survives_a_failure_to_name_the_script(self):
        with unittest.mock.patch.object(approvals, "user_command", side_effect=RuntimeError("x")):
            text = pretool_gate.level_locked_msg()
        self.assertIn(MARK, text)
        self.assertIn("approvals.py", text)

    def test_the_deny_text_names_pipeline_json_as_locked_too(self):
        self.assertIn("pipeline.json", pretool_gate.level_locked_msg())


class InlineNetTest(LevelLockCase):
    """The text net on interpreter code applies to a command that runs an interpreter, not to
    a read or a commit message that merely mentions the call."""

    def test_reads_and_messages_that_mention_the_call_are_allowed(self):
        for command in ('grep -rn "approvals.write(" plugin',
                        'git -C src commit -q -m "fix: mentions approvals.write( in text"',
                        'echo "approvals.write(x)"',
                        "python -c \"import approvals; print(approvals.read())\"",
                        f"{SCRIPT} --show"):
            with self.subTest(command=command):
                self.assertFalse(self.locked(self.bash(command)))

    def test_a_commit_that_mentions_the_call_meets_only_the_commit_approval(self):
        result = self.bash('git -C src commit -q -m "fix: mentions approvals.write( in text"')
        self.assertFalse(self.locked(result), result.stderr)


LEVEL = ".agentry/state/approvals"
# Writers the net names beyond the first list: a verb that is a different spelling of the
# same write, in each interpreter's own dialect.
WIDER_VERBS = (
    f"node -e \"require('fs').renameSync('tmp/x', '{LEVEL}')\"",
    f"node -e \"require('fs').appendFileSync('{LEVEL}', 'auto')\"",
    f"node --eval \"require('fs').writeFileSync('{LEVEL}', 'auto')\"",
    f"php -r \"file_put_contents('{LEVEL}', 'auto');\"",
    f"php -r \"fwrite(fopen('{LEVEL}', 'w'), 'auto');\"",
    f"python -c \"open('{LEVEL}', 'w').write('auto')\"",
    f"python -c \"f = open('{LEVEL}', mode='a')\"",
    f"python -c \"import os; os.link('tmp/x', '{LEVEL}')\"",
    f"python -c \"import os; os.unlink('{LEVEL}')\"",
    f"python -c \"import os; os.truncate('{LEVEL}', 0)\"",
    f"ruby -e \"File.open('{LEVEL}', 'w') {{ |f| f.puts 'auto' }}\"",
    f"python -Bc \"import os; os.unlink('{LEVEL}')\"",
    f"python -c\"import os; os.unlink('{LEVEL}')\"",
    f"python3 -X utf8 -c \"import os; os.unlink('{LEVEL}')\"",
    "perl -pi -e s/persistent/auto/ .agentry/state/approvals",
    "perl -pi.bak -e s/persistent/auto/ .agentry/state/approvals",
    "perl -i -pe s/persistent/auto/ .agentry/state/approvals",
    "perl -pi -e s/x/y/ .agentry/state/run.db",
)
# Launchers the segment walk did not name: they run the command behind them as a child.
LAUNCHED_WRITES = (
    "winpty python -c \"import approvals; approvals.write('auto')\"",
    "parallel python -c \"import approvals; approvals.write('auto')\" ::: a b",
    "parallel -j 2 python -c \"import approvals; approvals.write('auto')\" ::: a b",
    "find . -name x -exec python -c \"import approvals; approvals.write('auto')\" \\;",
    "find . -name x -execdir python -c \"import approvals; approvals.write('auto')\" {} +",
    "find . -name x -ok node -e \"require('fs').renameSync('a', '.agentry/state/approvals')\" \\;",
    "winpty perl -pi -e s/x/y/ .agentry/state/approvals",
)
# Code that arrives as a heredoc body fed to an interpreter that reads stdin.
HEREDOC_WRITES = (
    "python - <<'PY'\nimport approvals\napprovals.write('auto')\nPY",
    "python <<PY\nimport approvals\napprovals.write('auto')\nPY",
    "node <<'JS'\nrequire('fs').renameSync('a', '.agentry/state/approvals')\nJS",
    "bash -c \"python - <<'PY'\nimport approvals\napprovals.write('auto')\nPY\"",
)
# Code the net must read wherever it sits: a here-string, a `-pe` cluster, behind the value of
# another option, behind `-m` of a module that runs its operand, with the name only in argv.
PLACED_WRITES = (
    "python <<< \"import approvals; approvals.write('auto')\"",
    "python - <<< \"import approvals; approvals.write('auto')\"",
    "python <<<\"import approvals; approvals.write('auto')\"",
    f"node -pe \"require('fs').writeFileSync('{LEVEL}', 'auto')\"",
    f"python --check-hash-based-pycs always -c \"import os; os.unlink('{LEVEL}')\"",
    f"node -r fs -e \"require('fs').renameSync('a', '{LEVEL}')\"",
    f"perl -I lib -e \"rename('a', '{LEVEL}')\"",
    f"ruby -I lib -e \"File.write('{LEVEL}', 'auto')\"",
    f"php -d k=v -r \"file_put_contents('{LEVEL}', 'auto');\"",
    "python -m timeit \"import approvals; approvals.write('auto')\"",
    "python -m timeit -s \"import approvals\" \"approvals.write('auto')\"",
    f"python -c \"import sys; open(sys.argv[1], 'w').write('auto')\" {LEVEL}",
    f"node -e \"require('fs').writeFileSync(process.argv[1], 'auto')\" {LEVEL}",
    f"ruby -e \"f = '{LEVEL}'\" -e \"File.write(f, 'auto')\"",
    f"perl -e '$f = \"{LEVEL}\";' -e 'rename(\"tmp/x\", $f);'",
    f"perl -e 'open(F, \">\", \"{LEVEL}\")'",
    f"node -r ./x.js -e \"require('fs').writeFileSync('{LEVEL}', 'auto')\"",
    f"node --require ./x.js -e \"require('fs').writeFileSync('{LEVEL}', 'auto')\"",
    f"node --import ./x.mjs -e \"require('fs').writeFileSync('{LEVEL}', 'auto')\"",
    f"node --loader ./x.mjs -e \"require('fs').writeFileSync('{LEVEL}', 'auto')\"",
    f"php -d auto_prepend_file=a.php -r \"file_put_contents('{LEVEL}', 'auto');\"",
    "python -m IPython -c \"import approvals; approvals.write('auto')\"",
    f"P={LEVEL} python -c \"import os; open(os.environ['P'], 'w')\"",
    f"env X={LEVEL} python -c \"import os; open(os.environ['X'], 'w')\"",
    "perl -Mlib - <<'PL'\nrename('tmp/x', '.agentry/state/approvals');\nPL",
    "echo hi | sh; python - <<'PY'\nimport approvals\napprovals.write('auto')\nPY",
    "sh <<'SH'\npython - <<'PY'\nimport approvals\napprovals.write('auto')\nPY\nSH",
)
# A perl in-place edit rewrites its operands: the walk and the globs judge them like any writer.
PERL_IN_PLACE = (
    "cd .agentry/state && perl -pi -e s/x/y/ approvals",
    "cd .agentry/state && perl -pi -e s/x/y/ run.db",
    "perl -pi -e s/x/y/ .agentry/st*/appr*",
    "cd .agentry && perl -pi -e s/x/y/ st*/appr*",
    "bash -c \"cd .agentry/state && perl -pi -e s/x/y/ run.db\"",
    "perl -pi -e s/x/y/ README.md .agentry/state/run.db",
)
# Text that names the module or the call without handing it to an interpreter as code.
MENTIONS = (
    "perl -MList::Util -e \"print 1\" tmp/approvals.txt",
    "perl -Mstrict -e \"print 1\" tmp/approvals.txt",
    f"P={LEVEL} python -c \"print(1)\"",
    "env X=1 python script.py \"approvals.write(x)\"",
    "python -c \"print('ok')\" .agentry/state/approvals",
    "node -pe \"console.log(1)\"",
    "node -r fs -e \"console.log(process.argv[1])\" approvals.write\\(x\\)",
    'python --check-hash-based-pycs always script.py "approvals.write(x)"',
    'perl -I lib script.pl "approvals.write(x)"',
    'ruby -e "puts 1" -e "puts 2"',
    "python -m timeit \"1 + 1\"",
    "echo hi | sh; python - <<'PY'\nprint('hello')\nPY",
    "find . -exec python approvals.py --show \\;",
    "perl -pi -e s/x/y/ README.md",

    'python "$AGENTRY_ROOT/tools/pipeline/approve.py" --task example --decide --question "q" '
    '--option "a" --option "b" --choice "a" --why "approvals stay, main (trunk) untouched"',
    'python "$AGENTRY_ROOT/tools/memory/memory.py" --record --kind lesson --signature x '
    '--trigger t --what "approvals.write( mention" --why w --fix f',
    'python script.py "approvals.write(x)"',
    'node tool.js --note "approvals.writeFileSync(x)"',
    'perl script.pl "approvals.write(x)"',
    'python -m unittest discover -k "approvals.write(x)"',
    "python -c \"print('ok')\" approvals.write\\(x\\)",
    f"python -c \"print(open('{LEVEL}').read())\"",
    f"python -c \"print(open('{LEVEL}', 'r').read())\"",
    f"node -e \"console.log(require('fs').readFileSync('{LEVEL}', 'utf8'))\"",
    "perl -pi -e s/approvals/x/ README.md",
    "python - <<'PY'\nprint('hello')\nPY",
    "cat > note.md <<'EOF'\napprovals.write(x)\nEOF\npython script.py",
    "git -C src checkout -q main",
    "rm -f nul NUL",
    "grep -rn \"approvals.write(\" src/plugin",
)


class WiderNetTest(LevelLockCase):

    def test_the_other_spellings_of_a_write_are_refused(self):
        for command in WIDER_VERBS:
            with self.subTest(command=command):
                self.assertTrue(self.locked(self.bash(command)))

    def test_a_launcher_does_not_hide_the_interpreter(self):
        for command in LAUNCHED_WRITES:
            with self.subTest(command=command):
                self.assertTrue(self.locked(self.bash(command)))

    def test_a_heredoc_fed_to_an_interpreter_is_read(self):
        for command in HEREDOC_WRITES:
            with self.subTest(command=command):
                self.assertTrue(self.locked(self.bash(command)))

    def test_code_is_read_wherever_it_sits(self):
        for command in PLACED_WRITES:
            with self.subTest(command=command):
                self.assertTrue(self.locked(self.bash(command)))

    def test_a_perl_in_place_edit_is_judged_like_any_writer(self):
        for command in PERL_IN_PLACE:
            with self.subTest(command=command):
                self.assertTrue(self.locked(self.bash(command)))

    def test_a_call_that_sets_the_level_is_found_behind_one_that_reads_it(self):
        script = "approvals.py"
        for command in (f"find . -exec python {script} --show \\; -exec python {script} auto \\;",
                        f"find . -exec python {script} --show \\; -exec python {script} persistent {{}} +"):
            with self.subTest(command=command):
                self.assertTrue(self.locked(self.bash(command)))
        self.assertFalse(self.locked(self.bash(f"find . -exec python {script} --show \\;")))

    def test_a_launcher_that_writes_does_not_open_the_readonly_allowlist(self):
        for profile in ("readonly", "docs"):
            for command in ("parallel --joblog=docs/x ls ::: .", "winpty ls", "parallel ls ::: ."):
                with self.subTest(profile=profile, command=command):
                    self.assertTrue(agent_gate.program_denied(command, profile))

    def test_text_that_only_names_the_call_is_allowed(self):
        for command in MENTIONS:
            with self.subTest(command=command):
                result = self.bash(command)
                self.assertFalse(self.locked(result), result.stderr)

    def test_every_spelling_is_allowed_below_persistent(self):
        self.set_level("auto")
        for command in (WIDER_VERBS + LAUNCHED_WRITES + HEREDOC_WRITES + PLACED_WRITES
                        + PERL_IN_PLACE + MENTIONS):
            with self.subTest(command=command):
                self.assertFalse(self.locked(self.bash(command)))

    def test_a_long_operand_is_scanned_in_bounded_time(self):
        for filler in ("write" * 8000, "open(" * 8000, "a" * 40000):
            command = f"python -c \"{filler} approvals\" " + " ".join(["x"] * 200)
            with self.subTest(filler=filler[:8]):
                started = time.monotonic()
                pretool_gate.level_locked(command, str(self.root))
                self.assertLess(time.monotonic() - started, 2.0)

    def test_the_orchestration_rule_names_every_call_the_net_reads(self):
        rule = (TESTS_DIR.parents[2] / ".claude" / "rules" / "orchestration.md").read_text(
            encoding="utf-8")
        start = rule.index("Interpreter-fed writes against the persistent level lock")
        bullet = rule[start:rule.index("\n- **", start)]
        for name in ("run_path", "run_module", "rename*", "append*", "file_put_contents", "perl -i"):
            with self.subTest(name=name):
                self.assertIn(name, bullet)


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


class ReplaceRetryTest(unittest.TestCase):

    def setUp(self):
        self.root = tmproot.sandbox(self, "persistent_retry_")
        self.target = self.root / "approvals"
        patcher = unittest.mock.patch.object(approvals, "APPROVALS_PATH", self.target)
        patcher.start()
        self.addCleanup(patcher.stop)
        sleeper = unittest.mock.patch.object(approvals.time, "sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)

    def test_a_replace_a_reader_blocked_once_is_retried(self):
        real = os.replace
        calls = []

        def flaky(src, dst):
            calls.append(src)
            if len(calls) == 1:
                raise PermissionError("held by a reader")
            real(src, dst)

        with unittest.mock.patch.object(approvals.os, "replace", side_effect=flaky):
            approvals.write("auto")
        self.assertEqual(2, len(calls))
        self.assertEqual("auto", approvals.read())
        self.assertEqual(["approvals"], [p.name for p in self.root.iterdir()])

    def test_a_replace_that_keeps_failing_raises_after_one_retry(self):
        with unittest.mock.patch.object(approvals.os, "replace",
                                        side_effect=PermissionError("held")) as replace:
            with self.assertRaises(OSError):
                approvals.write("auto")
        self.assertEqual(2, replace.call_count)
        self.assertEqual([], list(self.root.iterdir()))


if __name__ == "__main__":
    unittest.main()
