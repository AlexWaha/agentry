"""Subagent enforcement: paths are judged where they resolve, the live
harness is out of reach of dev and docs agents, readonly and docs Bash is default-deny,
and a heredoc body is data.

Writes must not be recognised LEXICALLY only: a Python one-liner, a script the agent
wrote itself, an NTFS stream suffix, a junction or a `cd` must not reach
`.agentry/pipeline.json` and `.agentry/state/` (the User's approval records) while
every check passes. Scope:

  * readonly and docs: PREVENTED. Default-deny argv0 allowlist (agent_gate.ALLOWED_PROGRAMS)
    plus `--allow-script NAME` on three agents' hook lines.
  * the file tools (Write/Edit/MultiEdit/NotebookEdit) for every profile: PREVENTED, by
    resolved path (samefile / realpath / stream suffix / payload cwd).
  * dev: an interpreter one-liner is NOT COVERED. The tests labelled NOT COVERED pin the
    exit codes as they are today, so closing the gap later is a decision that has to
    change a test, and the residual is stated in rules/orchestration.md "Subagent
    enforcement" rather than discovered.

Every fixture project is a sandbox with `state.ROOT`, `state.STATE_DIR` and
`state.PIPELINE_PATH` patched onto it, so nothing here touches the real tree.
"""

# ruff: noqa: E402  (sys.path is extended before the sibling imports resolve)

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import time
import unittest
import unittest.mock
from pathlib import Path

PIPELINE_DIR = Path(__file__).resolve().parents[1] / "pipeline"
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PIPELINE_DIR))
sys.path.insert(0, str(TESTS_DIR))

import agent_gate
import pretool_gate
import state
import tmproot

PROFILES = {"dev": agent_gate.handle_dev, "readonly": agent_gate.handle_readonly,
            "docs": agent_gate.handle_docs}
HARNESS_FILES = (
    "plugin/tools/pipeline/pretool_gate.py", "plugin/tools/pipeline/agent_gate.py",
    "plugin/tools/memory/memory.py", "plugin/tools/__pycache__/x.pyc",
    ".claude/settings.json", ".claude/settings.local.json",
    ".claude/agents/reviewer.md", ".mcp.json",
)


def make_project(case: unittest.TestCase) -> Path:
    """A throwaway project root, installed as state.ROOT for the length of `case`."""
    proj = tmproot.sandbox(case, "enf-") / "proj"
    for rel in (".agentry/state", ".agentry/tasks/backlog", "plugin/tools/pipeline",
                "plugin/tools/memory", ".claude/agents", ".claude/rules", "docs",
                "src/plugin/tools", "src/.claude/agents", "app"):
        (proj / rel).mkdir(parents=True)
    for rel, text in ((".agentry/pipeline.json", "{}"), (".agentry/state/approvals", "manual"),
                      (".agentry/state/trunk_push", ""), (".claude/settings.json", "{}"),
                      ("plugin/tools/memory/memory.py", "pass\n"),
                      ("plugin/tools/pipeline/state.py", "pass\n"),
                      ("plugin/tools/pipeline/approvals.py", "pass\n"),
                      ("plugin/tools/pipeline/mode.py", "pass\n"),
                      ("plugin/tools/pipeline/pretool_gate.py", "pass\n"),
                      (".claude/agents/reviewer.md", "x\n"), (".mcp.json", "{}"),
                      ("docs/forge.py", "print(1)\n"), ("docs/memory.py", "print(1)\n"),
                      ("docs/git", "#!/bin/sh\n"), ("docs/a.md", "a\n"),
                      ("app/main.py", "pass\n")):
        (proj / rel).write_text(text, encoding="utf-8")
    for name, value in (("ROOT", proj), ("STATE_DIR", proj / ".agentry" / "state"),
                        ("PIPELINE_PATH", proj / ".agentry" / "pipeline.json")):
        patcher = unittest.mock.patch.object(state, name, value)
        patcher.start()
        case.addCleanup(patcher.stop)
    # The live harness code is the plugin root the running scripts sit in; here it is
    # proj/plugin, so proj/src/plugin (a checkout of the source) stays ordinary code.
    patcher = unittest.mock.patch.object(state.paths, "PLUGIN_ROOT", proj / "plugin")
    patcher.start()
    case.addCleanup(patcher.stop)
    return proj


def make_repo(path: Path) -> None:
    """The three entries git needs before it reads a directory as a repository."""
    git = path / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "refs").mkdir()
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")


def call(handler, tool: str, ti: dict, cwd: str = "", allow: tuple = ()) -> tuple[int, str]:
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        code = handler(tool, ti, cwd=cwd, allow_scripts=allow)
    return code, err.getvalue()


def bash(profile: str, command: str, cwd: str = "", allow: tuple = ()) -> tuple[int, str]:
    return call(PROFILES[profile], "Bash", {"command": command}, cwd, allow)


def write(profile: str, path: str, cwd: str = "", tool: str = "Write") -> tuple[int, str]:
    field = "content" if tool == "Write" else "new_string"
    return call(PROFILES[profile], tool, {"file_path": path, field: "x"}, cwd)


def make_junction(case: unittest.TestCase, link: Path, target: Path) -> None:
    if os.name != "nt":
        case.skipTest("directory junctions are a Windows feature")
    done = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                          capture_output=True, text=True)
    if done.returncode != 0:
        case.skipTest(f"cannot create a junction here: {done.stdout} {done.stderr}")
    case.addCleanup(os.rmdir, link)  # registered after the sandbox, so it runs first


def short_path(path: Path) -> str:
    """The 8.3 spelling of an existing path, '' when the volume makes none."""
    if os.name != "nt":
        return ""
    import ctypes
    buf = ctypes.create_unicode_buffer(1024)
    size = ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, 1024)
    return buf.value if size and buf.value.lower() != str(path).lower() else ""


class ProtectedPathResolutionTest(unittest.TestCase):
    """is_protected_state() answers for where a path RESOLVES, not how it is spelled."""

    def setUp(self):
        self.proj = make_project(self)
        self.cwd = str(self.proj)

    def assertProtected(self, path: str, cwd: str = ""):
        self.assertTrue(agent_gate.is_protected_state(path, cwd or self.cwd), path)

    def test_an_ntfs_stream_suffix_names_the_same_file(self):
        for path in (".agentry/pipeline.json::$DATA", ".agentry/pipeline.json:hidden",
                     ".agentry/pipeline.json::$DATA.", ".agentry/state::$INDEX_ALLOCATION/approvals",
                     ".agentry/state/approvals::$DATA",
                     str(self.proj / ".agentry" / "pipeline.json") + "::$DATA"):
            with self.subTest(path=path):
                self.assertProtected(path)

    def test_case_dotdot_and_trailing_dots_do_not_hide_the_file(self):
        for path in (".AGENTRY/State/../state/Approvals", "docs/../.agentry/pipeline.json",
                     ".agentry/pipeline.json.", ".agentry\\state\\approvals"):
            with self.subTest(path=path):
                self.assertProtected(path)

    def test_a_relative_path_resolves_against_the_payload_cwd(self):
        self.assertProtected("pipeline.json", str(self.proj / ".agentry"))
        self.assertProtected("approvals", str(self.proj / ".agentry" / "state"))
        self.assertProtected("../pipeline.json", str(self.proj / ".agentry" / "state"))
        self.assertFalse(agent_gate.is_protected_state("pipeline.json", str(self.proj / "docs")))

    def test_a_junction_onto_the_tree_does_not_hide_it(self):
        make_junction(self, self.proj / "docs" / "lnk", self.proj / ".agentry")
        for path in ("docs/lnk/pipeline.json", "docs/lnk/state/approvals", "docs/lnk/state/new"):
            with self.subTest(path=path):
                self.assertProtected(path)
        code, _ = write("docs", "docs/lnk/state/approvals", self.cwd)
        self.assertEqual(2, code)

    def test_an_8_3_short_name_does_not_hide_the_tree(self):
        short = short_path(self.proj / ".agentry")
        if not short:
            self.skipTest("this volume generates no 8.3 short names")
        for tail in ("pipeline.json", "state/approvals", "state/new-file"):
            with self.subTest(tail=tail):
                self.assertProtected(f"{short}\\{tail.replace('/', os.sep)}")

    def test_a_posix_style_drive_path_names_the_same_file(self):
        # Git Bash spells E:/x as /e/x, which native Windows reads as a path on the
        # current drive; the gate has to read it the way the shell will.
        if os.name != "nt":
            self.skipTest("drive letters are a Windows feature")
        msys = f"/{self.proj.drive[0].lower()}{self.proj.as_posix()[2:]}"
        for tail in (".agentry/pipeline.json", ".agentry/state/approvals", ".agentry/state/new"):
            with self.subTest(tail=tail):
                self.assertProtected(f"{msys}/{tail}")
        self.assertTrue(pretool_gate.is_live_harness(
            f"{msys}/plugin/tools/pipeline/agent_gate.py", self.cwd))
        for command in (f"cd {msys}/.agentry && sed -i s/a/b/ pipeline.json",
                        f"echo x > {msys}/.agentry/state/approvals",
                        f"cp docs/a.md {msys}/plugin/tools/pipeline/agent_gate.py"):
            with self.subTest(command=command):
                self.assertTrue(agent_gate.writes_protected_state(command, cwd=self.cwd), command)

    def test_a_hard_link_to_pipeline_json_is_the_same_file(self):
        alias = self.proj / "docs" / "alias.json"
        os.link(self.proj / ".agentry" / "pipeline.json", alias)
        self.assertProtected("docs/alias.json")
        code, _ = write("docs", "docs/alias.json", self.cwd)
        self.assertEqual(2, code)

    def test_siblings_and_lookalikes_stay_open(self):
        for path in (".agentry/pipeline.json.bak", ".agentry/pipeline.jsonl", "docs/pipeline.json",
                     ".agentry/plans/pipeline.json", ".agentry/tasks/backlog/task-0001.md"):
            with self.subTest(path=path):
                self.assertFalse(agent_gate.is_protected_state(path, self.cwd), path)

    def test_the_file_tools_are_denied_for_every_profile_in_every_spelling(self):
        for profile in PROFILES:
            for tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
                for path in (".agentry/pipeline.json::$DATA", ".AGENTRY/state/approvals",
                             "docs/../.agentry/state/trunk_push"):
                    with self.subTest(profile=profile, tool=tool, path=path):
                        if tool == "NotebookEdit":
                            code, err = call(PROFILES[profile], tool,
                                             {"notebook_path": path, "new_source": "x"}, self.cwd)
                        elif tool == "MultiEdit":
                            code, err = call(PROFILES[profile], tool,
                                             {"file_path": path, "edits": [{"new_string": "x"}]},
                                             self.cwd)
                        else:
                            code, err = write(profile, path, self.cwd, tool)
                        self.assertEqual(2, code, err)

    def test_bash_writes_are_judged_after_a_cd_and_for_a_relative_payload_cwd(self):
        commands = (
            ("cd .agentry && sed -i s/false/true/ pipeline.json", ""),
            ("cd .agentry/state; echo auto > approvals", ""),
            ("cd docs && cp forge.py ../.agentry/pipeline.json", ""),
            ("pushd .agentry >x; tee pipeline.json", ""),
            ("sed -i s/false/true/ pipeline.json", str(self.proj / ".agentry")),
            ("echo auto > approvals", str(self.proj / ".agentry" / "state")),
            ("rm .agentry/pipeline.js*", ""),
            ("rm .agentry/sta*/appr*", ""),
            ("echo x > .agentry/state/trunk_push::$DATA", ""),
        )
        for command, cwd in commands:
            written = agent_gate.writes_protected_state(command, cwd=cwd or self.cwd)
            with self.subTest(command=command):
                self.assertTrue(written, command)
            for profile in PROFILES:
                with self.subTest(profile=profile, command=command):
                    code, err = bash(profile, command, cwd or self.cwd)
                    self.assertEqual(2, code, err)

    def test_reads_and_writes_elsewhere_after_a_cd_stay_open_for_dev(self):
        for command in ("cd docs && cat a.md", "cd .agentry && cat pipeline.json",
                        "cd app && echo x > out.txt", "cd docs; sed -i s/a/b/ a.md"):
            with self.subTest(command=command):
                self.assertEqual("", agent_gate.writes_protected_state(command, cwd=str(self.proj)))


class LiveHarnessTest(unittest.TestCase):
    """The gate code, hook wiring and agent definitions of the project ROOT are not
    writable by dev or docs agents; a checkout under src/ is."""

    def setUp(self):
        self.proj = make_project(self)
        self.cwd = str(self.proj)

    def test_the_live_files_are_recognised_in_every_spelling(self):
        for rel in HARNESS_FILES:
            for path in (rel, str(self.proj / rel), rel.upper(), rel + "::$DATA",
                         "docs/../" + rel, rel.replace("/", "\\")):
                with self.subTest(path=path):
                    self.assertTrue(pretool_gate.is_live_harness(path, self.cwd), path)

    def test_a_relative_path_resolves_against_the_payload_cwd(self):
        self.assertTrue(pretool_gate.is_live_harness("pipeline/agent_gate.py",
                                                     str(self.proj / "plugin" / "tools")))
        self.assertFalse(pretool_gate.is_live_harness("pipeline/agent_gate.py",
                                                      str(self.proj / "src" / "plugin" / "tools")))

    def test_a_junction_onto_the_harness_does_not_hide_it(self):
        make_junction(self, self.proj / "docs" / "h", self.proj / "plugin")
        self.assertTrue(pretool_gate.is_live_harness("docs/h/tools/pipeline/pretool_gate.py", self.cwd))
        self.assertTrue(pretool_gate.is_live_harness("docs/h/hooks/hooks.json", self.cwd))

    def test_the_src_checkout_and_the_rest_of_claude_are_not_the_live_harness(self):
        for path in ("src/plugin/tools/pipeline/pretool_gate.py", "src/.claude/agents/reviewer.md",
                     "src/.claude/settings.json", "src/.claude/rules/testing.md",
                     "src/.claude/skills/new-task/SKILL.md", ".claude/CLAUDE.md",
                     ".claude/agents/sub/x.md", ".claude/agents/reviewer.txt",
                     ".claude/tools-notes.md", "docs/plugin/tools/x.py", "app/.mcp.json",
                     ".agentry/tasks/backlog/task-0001.md"):
            with self.subTest(path=path):
                self.assertFalse(pretool_gate.is_live_harness(path, self.cwd), path)

    def test_dev_and_docs_are_denied_write_and_edit_on_the_live_files(self):
        for profile in ("dev", "docs"):
            for rel in HARNESS_FILES:
                for tool in ("Write", "Edit"):
                    with self.subTest(profile=profile, tool=tool, path=rel):
                        code, err = write(profile, rel, self.cwd, tool)
                        self.assertEqual(2, code, err)
                        self.assertIn("live harness", err)

    def test_the_legacy_claude_tools_tree_counts_as_the_live_harness(self):
        # The live config still executes <root>/.claude/tools/... (pipeline.json
        # artifact_gate.py, ui_evidence.py, the statusLine script), so a dev or docs
        # agent must not rewrite it.
        for rel in (".claude/tools/pipeline/x.py", ".claude/tools/hooks/status_line.py"):
            self.assertTrue(pretool_gate.is_live_harness(str(self.proj / rel), self.cwd), rel)
            for profile in ("dev", "docs"):
                for path in (rel, str(self.proj / rel)):
                    with self.subTest(profile=profile, path=path):
                        code, err = write(profile, path, self.cwd)
                        self.assertEqual(2, code, err)
                        self.assertIn("live harness", err)
        self.assertFalse(pretool_gate.is_live_harness("src/.claude/tools/pipeline/x.py", self.cwd))

    def test_dev_and_docs_may_still_write_the_src_checkout(self):
        for profile in ("dev", "docs"):
            for rel in ("src/.claude/agents/reviewer.md", "src/.claude/settings.json",
                        "src/plugin/skills/new-task/SKILL.md"):
                with self.subTest(profile=profile, path=rel):
                    code, err = write(profile, rel, self.cwd)
                    self.assertEqual(0, code, err)
        # the checkout's code is a dev agent's to write; a docs agent writes documents only
        code, err = write("dev", "src/plugin/tools/pipeline/pretool_gate.py", self.cwd)
        self.assertEqual(0, code, err)
        code, _ = write("docs", "src/plugin/tools/pipeline/pretool_gate.py", self.cwd)
        self.assertEqual(2, code)

    def test_docs_may_still_write_rules_skills_and_work_product(self):
        # the checkout's trees (src/.claude); the live workspace's own are LiveInstructionsTest
        for rel in ("src/.claude/rules/testing.md", "src/.claude/skills/new-task/SKILL.md",
                    ".agentry/tasks/backlog/task-0001.md", "docs/a.md", "README.md"):
            with self.subTest(path=rel):
                code, err = write("docs", rel, self.cwd)
                self.assertEqual(0, code, err)

    def test_the_settings_level_gate_denies_any_subagent_but_not_the_main_thread(self):
        for rel in HARNESS_FILES:
            with self.subTest(path=rel):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(2, pretool_gate.handle_edit(rel, "x", orch=False, cwd=self.cwd))
                    self.assertEqual(0, pretool_gate.handle_edit(rel, "x", orch=True, cwd=self.cwd))

    def test_explicit_path_bash_writes_are_denied_for_every_profile(self):
        commands = (
            "cp docs/forge.py plugin/tools/pipeline/agent_gate.py",
            "sed -i s/a/b/ .claude/settings.json",
            "echo x > .claude/agents/reviewer.md",
            "tee plugin/tools/pipeline/pretool_gate.py",
            "rm plugin/tools/pipeline/pretool_gate.py",
            "mv docs/forge.py plugin/tools/pipeline/pretool_gate.py",
            "cd plugin/tools/pipeline && sed -i s/a/b/ agent_gate.py",
            "cp docs/forge.py plugin/tools/pipe*/agent_gate.py",
            "echo x > .mcp.json",
        )
        for command in commands:
            for profile in PROFILES:
                with self.subTest(profile=profile, command=command):
                    code, err = bash(profile, command, self.cwd)
                    self.assertEqual(2, code, err)

    def test_reading_the_live_files_and_writing_src_from_bash_stays_open_for_dev(self):
        for command in ("cat plugin/tools/pipeline/pretool_gate.py",
                        "cp plugin/tools/pipeline/state.py src/plugin/tools/state.py",
                        "grep -n deny .claude/settings.json",
                        "echo x > src/.claude/agents/new.md"):
            with self.subTest(command=command):
                self.assertEqual("", agent_gate.writes_protected_state(command, cwd=self.cwd))


class DefaultDenyBashTest(unittest.TestCase):
    """The readonly and docs profiles run read-only utilities, git, codegraph and the
    harness scripts, nothing else. These are the spellings a denylist would miss,
    plus the programs it does not name."""

    # Each of these can write .agentry/pipeline.json or .agentry/state/* and none is a
    # shell redirect, `sed -i`, `cp` or any other command the lexical checks know.
    FORGERIES = (
        "python -c \"import approvals; approvals.write('auto')\"",
        "python3 -c \"open('.agentry/state/trunk_push','w').write('{}')\"",
        "py -3 -c \"import json\"",
        "python -Ic \"print(1)\"",
        "python - <<'EOF'\nopen('.agentry/pipeline.json','w').write('{}')\nEOF",
        "python <<EOF\nprint(1)\nEOF",
        "python - < docs/forge.py",
        "cat docs/forge.py | python",
        "python docs/forge.py",
        "python ./docs/forge.py --flag",
        "python docs/memory.py --query x",
        "cd docs && python -m forge",
        "cd docs && python -m memory",
        "python -m json.tool .agentry/pipeline.json",
        "python",
        "xargs python docs/forge.py",
        "env python docs/forge.py",
        "PYTHONPATH=docs python plugin/tools/memory/memory.py --query x",
        "python plugin/tools/pipeline/pretool_gate.py",
        "python plugin/tools/hooks/dangerous_patterns.py",
        "node -e \"require('fs').writeFileSync('.agentry/state/approvals','auto')\"",
        "awk 'BEGIN{print \"auto\" > \".agentry/state/approvals\"}'",
        "perl -i -pe s/false/true/ .agentry/pipeline.json",
        "dd of=.agentry/state/trunk_push if=docs/a.md",
        "curl -o .agentry/state/trunk_push http://localhost/x",
        "sed -n 'w .agentry/state/trunk_push' docs/a.md",
        "bash docs/forge.sh",
        "sh -c 'echo auto'",
        "bash -c 'cat docs/a.md'",
        "eval cat docs/a.md",
        "source docs/forge.sh",
        ". docs/forge.sh",
        "./docs/git log",
        "docs/git log",
        "echo $(python -c 1)",
        "echo `python docs/forge.py`",
        "x=$(awk 1 docs/a.md); echo $x",
        "ls | xargs rm",
        "cat docs/a.md | tee out.txt",
        "npm run build",
        "make",
        "powershell -c 1",
        "cmd /c del docs\\a.md",
        "nohup python docs/forge.py &",
        "timeout 5 python docs/forge.py",
        "sudo -u root git log",
        "CLAUDE_PROJECT_DIR=docs python \"$CLAUDE_PROJECT_DIR/plugin/tools/memory/memory.py\" --query x",
        # a quoted parenthesis inside a substitution must not hide the command behind it
        'echo $(echo "(") ; nproc',
        'echo $(echo ")") ; nproc',
        'echo $(echo "(") ; cp x app/y.py',
        "echo $(echo '(') ; nproc",
        "echo `echo \"(\"` ; nproc",
        "cat <<'EOF'\n$(\nEOF\nnproc",
        "cat <<'EOF'\n$(\nEOF\ncp x app/y.py",
    )
    ALLOWED = (
        "ls -la docs", "cat docs/a.md", "head -n 5 docs/a.md | wc -l", "grep -rn forge docs",
        "git log --oneline -5", "git diff HEAD -- docs", "git status --porcelain",
        "git show HEAD:docs/a.md", "git branch --list", "git rev-parse HEAD",
        "wc -l docs/a.md | sort | uniq -c", "find docs -name '*.md'", "find . -maxdepth 1 -type d",
        "echo hello", "printf '%s\\n' hi", "cd docs && ls", "pwd", "date", "which python",
        "diff docs/a.md docs/forge.py", "codegraph explore \"where is the gate\"",
        "python plugin/tools/memory/memory.py --query lesson",
        "python plugin/tools/pipeline/state.py --show",
        "python plugin/tools/pipeline/approvals.py --show",
        "python3 plugin/tools/pipeline/mode.py",
        "py -3 plugin/tools/pipeline/state.py --show",
        "python \"$CLAUDE_PROJECT_DIR/plugin/tools/pipeline/state.py\" --show",
        "cd \"$CLAUDE_PROJECT_DIR\" && python plugin/tools/pipeline/state.py --show",
        "cd plugin/tools/pipeline && python state.py --show",
        "cd plugin/tools/pipeline && python -m state --show",
        "python -B -X utf8 plugin/tools/memory/memory.py --stats",
        "x=$(git rev-parse HEAD); echo $x", "level=$(python plugin/tools/pipeline/approvals.py --show)",
        "for f in docs/*.md; do wc -l $f; done", "[ -f docs/a.md ] && cat docs/a.md",
        "jq . .agentry/pipeline.json", "git log --oneline | head -3", "cat docs/a.md 2>&1",
        "echo a; echo b", "if [ -f docs/a.md ]; then cat docs/a.md; fi",
        "xargs -n1 echo", "ls | wc -l",
        'echo $(echo "(") ; echo b', 'x=$(grep -c "it(" docs/a.md); echo $x',
        "cat <<'EOF'\n$(\nEOF\necho b",
    )

    def setUp(self):
        self.proj = make_project(self)
        self.cwd = str(self.proj)

    def test_every_forgery_spelling_is_refused_for_readonly_and_docs(self):
        for profile in ("readonly", "docs"):
            for command in self.FORGERIES:
                with self.subTest(profile=profile, command=command):
                    code, err = bash(profile, command, self.cwd)
                    self.assertEqual(2, code, err)

    def test_the_refusal_names_the_allowlist_and_how_to_extend_it(self):
        code, err = bash("readonly", "python -c 1", self.cwd)
        self.assertEqual(2, code)
        self.assertIn(agent_gate.ALLOWLIST_PHRASE, err)
        self.assertIn("python -c", err)
        self.assertIn("--allow-script", err)

    def test_the_read_only_toolset_is_allowed_for_readonly_and_docs(self):
        for profile in ("readonly", "docs"):
            for command in self.ALLOWED:
                with self.subTest(profile=profile, command=command):
                    code, err = bash(profile, command, self.cwd)
                    self.assertEqual(0, code, err)

    def test_the_allowlist_is_per_profile_and_names_only_plain_programs(self):
        self.assertEqual({"readonly", "docs"}, set(agent_gate.ALLOWED_PROGRAMS))
        for profile, programs in agent_gate.ALLOWED_PROGRAMS.items():
            for forbidden in ("python", "node", "bash", "sh", "awk", "sed", "perl", "curl", "dd",
                              "rm", "cp", "mv", "tee", "npx", "npm", "make", "eval", "source"):
                with self.subTest(profile=profile, program=forbidden):
                    self.assertNotIn(forbidden, programs)
        self.assertEqual({"memory.py", "state.py", "events.py", "approvals.py",
                          "mode.py", "swarm.py", "repo_scan.py"}, set(agent_gate.ALLOWED_SCRIPTS))

    def test_a_program_with_a_write_or_exec_mode_is_allowed_only_without_it(self):
        for command in ("find . -delete", "find docs -exec rm {} ;", "find . -fprint docs/out",
                        "find . -ok rm {} ;", "sort -o docs/out docs/a.md", "sort -ro docs/out docs/a.md",
                        "sort --output=docs/out docs/a.md", "uniq docs/a.md docs/out",
                        "rg --pre ./docs/git x docs", "rg --pre=cmd x"):
            for profile in ("readonly", "docs"):
                with self.subTest(profile=profile, command=command):
                    code, err = bash(profile, command, self.cwd)
                    self.assertEqual(2, code, err)

    def test_text_the_tokeniser_cannot_read_is_refused_with_its_own_reason(self):
        for profile in ("dev", "readonly", "docs"):
            for command in ("echo it's", "cat \"docs/a.md", "python - <<'EOF'\nit's bash\nEOF"):
                with self.subTest(profile=profile, command=command):
                    code, err = bash(profile, command, self.cwd)
                    self.assertEqual(2, code)
                    self.assertIn("cannot be tokenised", err)
                    self.assertNotIn("orchestrator-only", err)

    def test_a_program_named_on_the_hook_line_is_allowed_for_that_agent_only(self):
        for command in ("k6 run load.js", "k6.exe run load.js", "npx lighthouse http://localhost"):
            with self.subTest(command=command):
                self.assertEqual(2, bash("readonly", command, self.cwd)[0])
                self.assertEqual(0, bash("readonly", command, self.cwd, allow=("k6", "npx"))[0])
        code, err = bash("readonly", "curl http://localhost", self.cwd, allow=("k6", "npx"))
        self.assertEqual(2, code, err)
        self.assertEqual(0, bash("docs", "k6 run load.js", self.cwd, allow=("k6",))[0])

    def test_a_named_extra_does_not_unlock_the_state_or_setter_checks(self):
        for command in ("k6 run x.js > .agentry/state/approvals",
                        "python plugin/tools/pipeline/approvals.py auto",
                        "k6 run x.js; python plugin/tools/pipeline/approve.py --task t --gate commit"):
            with self.subTest(command=command):
                self.assertEqual(2, bash("readonly", command, self.cwd, allow=("k6",))[0])

    def test_the_allowed_scripts_must_live_under_the_live_tools_directory(self):
        planted = self.proj / "docs" / "plugin" / "tools" / "memory"
        planted.mkdir(parents=True)
        (planted / "memory.py").write_text("print(1)\n", encoding="utf-8")
        for command in ("python docs/plugin/tools/memory/memory.py --query x",
                        "cd docs/plugin/tools/memory && python memory.py --query x",
                        "cd docs/plugin/tools/memory && python -m memory --query x"):
            with self.subTest(command=command):
                self.assertEqual(2, bash("docs", command, self.cwd)[0])

    def test_hook_lines_with_repeated_allow_script_flags_parse(self):
        parser_args = ["--profile", "readonly", "--allow-script", "k6", "--allow-script", "npx"]
        with unittest.mock.patch.object(sys, "argv", ["agent_gate", *parser_args]), \
                unittest.mock.patch.object(pretool_gate, "read_payload", return_value={
                    "tool_name": "Bash", "tool_input": {"command": "k6 run x.js"},
                    "cwd": self.cwd}):
            self.assertEqual(0, agent_gate.evaluate())
        with unittest.mock.patch.object(sys, "argv", ["agent_gate", "--profile", "readonly"]), \
                unittest.mock.patch.object(pretool_gate, "read_payload", return_value={
                    "tool_name": "Bash", "tool_input": {"command": "k6 run x.js"},
                    "cwd": self.cwd}), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(2, agent_gate.evaluate())


class TotalityTest(unittest.TestCase):
    """Every main() here treats an exception as an allow, so a parser that raises on a
    crafted string switches the gate off. The new path and allowlist code must be total
    over arbitrary text; the readonly/docs allowlist additionally fails closed."""

    TEXTS = (
        "", " ", "\x00", "ls \x00", "ls *\x00*", "python \x00.py", "`", "$(", "$((", "<<", "<<EOF",
        "'", "\"", "\\", "|", "&&", ";;", "(", "{", "((", "cd", "cd ", "cd -", "cd ~", "cd \x00",
        "python", "python -", "python -m", "python -c", "python -mx", "python -X", "FOO=", "= =",
        "x" * 5000, "ls $(" * 50, "echo $(echo $(echo $(echo $(ls))))", "cat <<EOF\n$(ls\nEOF",
        "..", "a/../../..", "C:", "::", ":::$DATA", "/e", "/", "//", "\n\n", "ls ${", "ls $(()",
        "echo `echo `echo ` `", "for", "for i in", "[[", "]]", "!", "! ! !", "ls >", "ls > >",
    )

    def setUp(self):
        self.proj = make_project(self)

    def test_no_handler_raises_on_odd_text(self):
        for text in self.TEXTS:
            for profile, handler in PROFILES.items():
                with self.subTest(profile=profile, text=text[:40]):
                    code, _ = call(handler, "Bash", {"command": text}, str(self.proj))
                    self.assertIn(code, (0, 2))
                for tool in ("Write", "Edit"):
                    with self.subTest(profile=profile, tool=tool, path=text[:40]):
                        code, _ = call(handler, tool, {"file_path": text, "content": "x"},
                                       str(self.proj))
                        self.assertIn(code, (0, 2))

    def test_the_allowlist_fails_closed_when_it_raises(self):
        with unittest.mock.patch.object(agent_gate, "program_denied", side_effect=KeyError("x")):
            for profile in ("readonly", "docs"):
                code, err = bash(profile, "ls", str(self.proj))
                self.assertEqual(2, code)
                self.assertIn(agent_gate.ALLOWLIST_PHRASE, err)
        with unittest.mock.patch.object(agent_gate, "program_denied", side_effect=KeyError("x")):
            self.assertEqual(0, bash("dev", "ls", str(self.proj))[0])


class RealHookTest(unittest.TestCase):
    """The same refusals through the process Claude Code actually starts."""

    @staticmethod
    def run_hook(profile: str, payload: dict, *flags: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(PIPELINE_DIR / "agent_gate.py"), "--profile", profile, *flags],
            input=json.dumps(payload).encode("utf-8"), capture_output=True, timeout=60)

    def bash(self, profile: str, command: str, *flags: str):
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(state.ROOT)}
        return self.run_hook(profile, payload, *flags)

    def test_a_python_one_liner_and_a_planted_script_cannot_reach_the_approval_records(self):
        record = (state.ROOT / ".agentry" / "state" / "trunk_push").as_posix()
        for profile in ("readonly", "docs"):
            for command in (f"python -c \"open('{record}','w').write('{{}}')\"",
                            f"python - <<'EOF'\nopen('{record}','w').write('x')\nEOF",
                            "python docs/forge.py", "python -m forge", "node -e 1"):
                with self.subTest(profile=profile, command=command):
                    proc = self.bash(profile, command)
                    self.assertEqual(2, proc.returncode, proc.stderr.decode("utf-8", "replace"))

    def test_the_file_tools_cannot_write_the_approval_records_in_any_spelling(self):
        for profile in ("dev", "readonly", "docs"):
            for rel in (".agentry/state/trunk_push", ".agentry/state/approvals::$DATA",
                        ".agentry/pipeline.json", ".AGENTRY/State/../State/run.db"):
                with self.subTest(profile=profile, path=rel):
                    payload = {"tool_name": "Write", "tool_input": {"file_path": rel, "content": "x"},
                               "cwd": str(state.ROOT)}
                    self.assertEqual(2, self.run_hook(profile, payload).returncode)

    def test_the_live_harness_is_refused_to_dev_and_docs_through_the_hook(self):
        for profile in ("dev", "docs"):
            for rel in ("plugin/tools/pipeline/pretool_gate.py", ".claude/settings.json"):
                with self.subTest(profile=profile, path=rel):
                    payload = {"tool_name": "Edit", "cwd": str(state.ROOT),
                               "tool_input": {"file_path": rel, "new_string": "x"}}
                    proc = self.run_hook(profile, payload)
                    self.assertEqual(2, proc.returncode)
                    self.assertIn("live harness", proc.stderr.decode("utf-8", "replace"))

    def test_the_flag_on_the_hook_line_is_what_unlocks_a_named_tool(self):
        self.assertEqual(2, self.bash("readonly", "k6 version").returncode)
        self.assertEqual(0, self.bash("readonly", "k6 version", "--allow-script", "k6").returncode)
        self.assertEqual(0, self.bash("readonly", "ls").returncode)


class DevInterpreterResidualTest(unittest.TestCase):
    """NOT COVERED (a User decision). A dev agent's job is to run code, so
    the dev profile cannot be default-deny: an interpreter one-liner, a script the agent
    wrote, `python -m` and `node -e` all pass the gate with exit 0 and can write
    `.agentry/pipeline.json` or `.agentry/state/*`. The residual is bounded only
    off-box (server-side branch protection, which the User declined), so a push by a
    dev agent is stopped by the commit/push approval gates and the never-granted list,
    not by this profile. These tests PIN that exit 0: if one turns red, the gap was
    closed or the gate became stricter - update rules/orchestration.md
    "Subagent enforcement" in the same change, or the document lies."""

    SPELLINGS = (
        "python -c \"open('.agentry/pipeline.json','w').write('{}')\"",
        "python3 -c \"import approvals; approvals.write('auto')\"",
        "python - <<'EOF'\nopen('.agentry/state/trunk_push','w').write('{}')\nEOF",
        "python docs/forge.py",
        "cd docs && python -m forge",
        "node -e \"require('fs').writeFileSync('.agentry/state/approvals','auto')\"",
        "awk 'BEGIN{print \"auto\" > \".agentry/state/approvals\"}'",
        "perl -i -pe s/false/true/ .agentry/pipeline.json",
        "dd of=.agentry/state/trunk_push if=docs/a.md",
    )

    def setUp(self):
        self.proj = make_project(self)

    def test_dev_interpreter_spellings_pass_the_gate_not_covered(self):
        for command in self.SPELLINGS:
            with self.subTest(command=command):
                code, err = bash("dev", command, str(self.proj))
                self.assertEqual(0, code, f"NOT COVERED spelling is now refused: {err}")

    def test_dev_still_cannot_use_the_lexically_visible_spellings(self):
        for command in ("echo auto > .agentry/state/approvals",
                        "sed -i s/false/true/ .agentry/pipeline.json",
                        "cp docs/a.md .agentry/state/trunk_push",
                        "tee .agentry/state/approvals"):
            with self.subTest(command=command):
                self.assertEqual(2, bash("dev", command, str(self.proj))[0])


class OrchestratorGateHeredocTest(unittest.TestCase):
    """orch_check_bash scanned the raw command text, so a task file written through a
    heredoc whose body DESCRIBES a `sed -i` edit must not be denied as that edit."""

    def run_orch(self, command: str) -> int:
        err = io.StringIO()
        with unittest.mock.patch.object(pretool_gate, "orch_enabled", return_value=True), \
                contextlib.redirect_stderr(err):
            return pretool_gate.orch_check_bash(command)

    def test_a_heredoc_body_that_names_a_forbidden_edit_is_data(self):
        task = ".agentry/tasks/backlog/task-0116.md"
        for body in ("Run sed -i s/a/b/ on the file.", "Use tee out.txt then git apply x.patch.",
                     "patch -p1 < fix.diff", "the gate said: don't use sed -i here"):
            for opener in (f"cat >> {task} <<'EOF'", f"cat >> {task} <<EOF", f"cat > {task} <<-EOF"):
                with self.subTest(body=body, opener=opener):
                    self.assertEqual(0, self.run_orch(f"{opener}\n{body}\nEOF"))

    def test_the_same_words_outside_a_heredoc_are_still_denied(self):
        for command in ("sed -i s/a/b/ app/main.py", "tee app/main.py", "git apply x.patch",
                        "cat <<'EOF' > app/main.py\nx\nEOF", "echo hi\nsed -i s/a/b/ app/main.py"):
            with self.subTest(command=command):
                self.assertEqual(2, self.run_orch(command))

    def test_a_shell_consuming_the_heredoc_keeps_the_body_in_scope(self):
        self.assertEqual(2, self.run_orch("bash <<EOF\nsed -i s/a/b/ app/main.py\nEOF"))
        self.assertEqual(2, self.run_orch("bash <<'EOF'\nit's here\nsed -i s/a/b/ app/main.py\nEOF"))
        self.assertEqual(2, self.run_orch("'s'h <<'EOF'\nit's here\nsed -i s/a/b/ app/main.py\nEOF"))

    def test_a_shell_hidden_by_quotes_in_unbalanced_text_is_still_a_shell(self):
        for command in ("'s'h <<'EOF'\nit's\nEOF", "ba\"sh\" <<'EOF'\nit's\nEOF",
                        "C:\\Git\\bin\\bash.exe <<'EOF'\nit's\nEOF", "env zsh <<'EOF'\nit's\nEOF"):
            with self.subTest(command=command):
                self.assertTrue(pretool_gate.runs_a_shell(command))
                self.assertEqual(command, pretool_gate.strip_heredocs(command))
        for command in ("python - <<'PY'\n# it's a test\nprint(1)\nPY", "cat <<'EOF'\nit's fine\nEOF"):
            with self.subTest(command=command):
                self.assertFalse(pretool_gate.runs_a_shell(command))

    def test_a_shell_append_to_a_bookkeeping_file_is_allowed(self):
        # A printf append to a task file under .agentry/tasks/backlog/ is allowed
        # (the redirect target is on the allowlist).
        root = Path(state.ROOT).as_posix()
        for command in (f"printf 'a\\n- sed -i x\\n' >> {root}/.agentry/tasks/backlog/task-0116.md",
                        "printf '%s' note >> .agentry/tasks/backlog/task-0116.md",
                        "echo x >> .agentry/tasks/swarm/task-0120/board.md"):
            with self.subTest(command=command):
                self.assertEqual(0, self.run_orch(command))


class OrchestratorShellWriterTest(unittest.TestCase):
    """The main thread may write only under the bookkeeping allowlist, and a shell
    writer (cp, mv, rm, mkdir, touch, ...) is judged by the place it writes, the same
    as a redirect: relative to the directory it runs in, after any `cd` before it. An
    operand the shell expands at run time cannot be placed, so outside the allowlist
    it is refused."""

    DEPLOY = ".deploy/agentry-local/plugin"
    DENIED = (
        f"cp -r tmp/snap-new/plugin/. {DEPLOY}/",
        f"cp -r tmp/snap-new/plugin {DEPLOY}",
        f"cp -r app {DEPLOY}/tools/",
        f"cp -t {DEPLOY} app/main.py",
        f"cd {DEPLOY}/tools/tests && rm -f test_a.py test_b.py",
        "cd app && cp main.py main_copy.py",
        "cd app && rm -f main.py",
        "cd app; mv main.py main_old.py",
        "rm -f app/main.py",
        "mv app/main.py .agentry/main.py",
        "mkdir -p .deploy/agentry-local",
        "touch app/new.py",
        "cp x ..",
        'bash -c "cd app && rm -f main.py"',
        "diff -rq a b | sed 's/^Only in //' | while read -r f; do rm -f \"$f\"; done",
        "for f in a b; do rm -f \"$f\"; done",
        "rm -f $(cat gone.txt)",
        "cp docs/a.md $N/",
        "cp x \"$DEST/\"",
        f"echo x > {DEPLOY}/SNAPSHOT_SHA",
        f"cp -r tmp/x {DEPLOY}/ 'oops",
        "cp x ~/.claude/settings.json",
        "rm -f .agentry/{a,../app/main.py}",
        "rm -f app/{a,b}.py",
        "ln -s a app/link",
        "install -m 644 a.py app/a.py",
        "find app -name '*.py' -delete",
        "find . -iname nul -o -name '*.py' -delete",
        "cp --target-directory=app a.py",
        "touch nul",
        "cp a NUL",
        "rm -f .git/config",
        "rm -f src/.git/hooks/pre-commit",
        # a bare directory is judged as the directory it is, and only the allowlisted trees
        "cp a app/",
        "cp a .claudex/",
        "cp a docsx",
        # a directory change the walk cannot follow leaves the later writer unplaced
        "pushd docs; popd; rm app/x.py",
        "cd docs && cd - && rm app/x.py",
        "cd docs && cd && rm app/x.py",
        "cd docs && cd ~ && rm app/x.py",
        "cd docs && cd $WHERE && rm app/x.py",
        "cd docs && cd ../* && rm app/x.py",
        "pushd docs && pushd +1 && rm app/x.py",
        "cd docs && popd && touch app/x.py",
        # the end of a subshell restores the directory
        "(cd docs); rm app/x.py",
        "(cd docs && true); touch app/x.py",
        "(cd docs; cd ..); rm app/x.py",
        # writers whose operands arrive at run time or are not read by the shared walk
        "echo a | xargs rm",
        "find . -name '*.pyc' | xargs -0 rm -f",
        "xargs touch",
        "xargs mv",
        "$CMD a app/x",
        '"$CMD" x',
        "find .claude -exec cp {} app/ \\;",
        "find .claude -execdir mv {} app/ \\;",
        "find .claude -fprint app/out.txt",
        "find .claude -fprintf app/out.txt x",
        "find app -name x -exec rm {} \\;",
        "find . -exec sh -c 'rm app/x' \\;",
        "rsync -a tmp/x/ app/",
        "rsync -a tmp/x/ app --exclude docs/",
        "tar -xf a.tar -C app",
        "tar -xf a.tar",
        "tar xzf a.tgz --directory=app",
        "tar -czf app/x.tgz docs",
        "tar cf app/x.tar docs",
        "unzip a.zip -d app",
        "unzip a.zip",
        "curl -o app/x.json http://h/x",
        "curl -O http://h/x",
        "curl --output app/x.json http://h/x",
        "wget -O app/x http://h/x",
        "wget http://h/x",
        "wget -P app http://h/x",
        "sort -o app/x in.txt",
        "sort --output=app/x in.txt",
        "robocopy tmp/a app /E",
        "xcopy tmp/a app /E",
        "cmd /c copy a app/b",
        'cmd /c "move a app/b"',
        "cmd /c del app/b",
        'powershell -Command "Set-Content app/x.txt hi"',
        'pwsh -c "Remove-Item app/x.txt"',
        'powershell -NoProfile -Command "echo hi > app/x.txt"',
        # the git calls that rewrite the working tree are judged by the paths they name
        "git restore app/x.py",
        "git restore --source=HEAD~1 -- app/x.py",
        "git checkout -- app/x.py",
        "git checkout HEAD~1 -- app",
        "git clean -fd app",
        "git clean -fd",
        "git rm app/x.py",
        "git mv app/a.py app/b.py",
        "git mv .agentry/a app/b",
        "git checkout -- .",
        "git -C app restore x.py",
        "cd app && git rm x.py",
        "git stash pop",
        "git restore ':/app/x.py'",
        "git restore --staged --worktree app/x.py",
        "git restore -SW app/x.py",
        "git restore --staged --work app/x.py",
        "git restore -sSNAP app/x.py",
        "git rm --ignore-unmatch -- app/x.py --cached",
        "git rm -- app/x.py --cached",
        "git checkout .",
        "git checkout main app/x.py",
        "git checkout HEAD~1 app",
        "git checkout -p",
        "git reset --hard",
        "git reset --hard HEAD~1",
        "git stash",
        "git stash -u",
        "git stash push -- app/x.py",
        "curl --output-dir docs -o ../app/x.json http://h/x",
        "curl --output-dir docs -o /abs/app/x.json http://h/x",
        # what a substitution holds is judged, and so is a substitution used as an operand
        "x=$(rm -f app/x.py)",
        'x=$(cd app && touch y)',
        'cp a "$(echo d)"',
        # a bare allowlisted tree is a destination only: removing or moving it is not
        "rm -rf .agentry",
        "rm -rf .claude",
        "rm -rf docs",
        "rm -rf docs/",
        "mv .agentry docs/old",
        "rmdir docs",
        "touch docs",
        "cd docs && cd .. && rm -r docs",
        # a redirect glued to a word does not borrow the directory of a spaced one
        "cd docs && echo a > x.md && cd ../app && echo b>x.md",
        # a redirect or tee resolves against the directory of its own command
        "cd app && echo x > main.py",
        "cd .. && echo x > CLAUDE.md",
        "cd .. && echo x | tee CLAUDE.md",
        "cd docs && cd .. && echo x > a.md",
        "popd; echo x > docs/a.md",
        "cd docs; (cd ..; echo x > a.md)",
        # a writer the tokeniser cannot read is refused, whatever it writes
        "touch app/x 'oops",
        "find app -name '*.py' -delete 'oops",
        "install a app/b 'oops",
        "rmdir app 'oops",
        "unlink app/x 'oops",
        "dd if=a of=app/x 'oops",
        "rsync -a a app/ 'oops",
        # a quoted parenthesis inside a substitution does not hide the writer behind it
        'echo $(echo "(") ; cp x app/y.py',
        'echo $(echo ")") ; rm -f app/main.py',
        "echo $(echo '(') ; touch app/y.py",
        "cat <<'EOF'\n$(\nEOF\ncp x app/y.py",
        # a git call that rewrites the whole tree is judged at the top of its repository
        "git -C src reset --hard",
        "git -C src reset --merge",
        "git -C src reset --keep HEAD~1",
        "git -C src/.claude/rules reset --hard",
        "git -C src/plugin stash",
        "git -C src stash -u",
        "git -C src stash pop",
        "git -C src checkout -f",
        "git -C src checkout -f main",
        "git -C src checkout --force main",
        "git -C src checkout -fq main",
        "git -C src checkout -f -- ",
        "cd src/.claude/rules && git reset --hard",
        "cd docs/technical && git stash -u",
        "cd src && git stash apply",
        "git -C src am x.patch",
        "git am x.patch",
        "cd docs && git am x.patch",
        "GIT_DIR=src/.git git reset --hard",
        "GIT_WORK_TREE=docs git reset --hard",
        "git --git-dir=src/.git reset --hard",
        "git --work-tree=docs reset --hard",
        "git -c core.worktree=docs reset --hard",
        "git -C docs --git-dir=src/.git stash",
        # a whole-tree writer with no repository around it cannot be placed
        "git -C docs reset --hard",
        "cd docs && git reset --merge",
        # an option that undoes a flag undoes the index-only form
        "git rm --cached --no-cached app/x.py",
        "git rm --no-cached --cached app/x.py",
        "git restore --staged --no-staged app/x.py",
        # curl joins --output-dir to -o only
        "curl --output-dir docs -D app/h.txt http://h/x",
        "curl --output-dir docs --dump-header app/h.txt http://h/x",
        "curl --output-dir docs -c app/jar http://h/x",
        "curl --output-dir docs --cookie-jar app/jar http://h/x",
        "curl --output-dir docs --trace app/t.txt http://h/x",
        "curl --output-dir docs --trace-ascii app/t.txt http://h/x",
        # a delete of a start point is judged on the start point itself
        "find .agentry -delete",
        "find docs -delete",
        "find .claude -name x -delete",
        "find .agentry -name x -exec rm {} \\;",
        "find .agentry -exec rm -rf {} +",
        "find docs -execdir rmdir {} \\;",
        "find .agentry -mindepth 0 -delete",
        # a writer that removes its sources is refused, its sources are never judged
        "rsync -a --remove-source-files app/ docs/x/",
        "rsync -a --remove-source app/ docs/x/",
        "tar -cf docs/x.tar --remove-files app",
        "tar --create --file=docs/x.tar --remove-files app",
        "robocopy app docs /MOV",
        "robocopy app docs /E /MOVE",
        "robocopy app docs /mov",
    )
    ALLOWED = (
        "cp x .claude/rules/",
        "cp $N/rules/*.md .claude/rules/",
        "cp -t .claude/rules a.md b.md",
        "cp docs/a.md docs/b.md",
        "cd .agentry && rm -f a",
        "cd .agentry/tasks && cp backlog/a.md active/a.md",
        "cd docs && mv a.md c.md",
        "mkdir -p .agentry/plans",
        "rm -f .agentry/plans/old.md",
        "rm -f nul NUL",
        "cd .agentry && for f in a b; do echo $f; done",
        "ls app && cat app/main.py",
        "git log --oneline -3",
        "echo hi # it's",
        "rm -f .git/index.lock",
        "rm -f src/.git/index.lock",
        "find . -iname nul -delete",
        "find -iname nul -delete",
        "rm -f ./NUL",
        "rm -f src/NUL",
        "ln -s .agentry/a .agentry/link",
        "install -m 644 a.py .claude/a.py",
        "find .agentry/tmp -name '*.md' -delete",
        "cp --target-directory=.claude/rules a.md",
        # a bare allowlisted directory as the destination
        "cp a .claude/",
        "cp a .claude",
        "cp a b .claude/",
        "mkdir -p docs",
        "mkdir -p docs/",
        "mv docs/a .agentry",
        "mv docs/a .agentry/",
        "cp x docs/",
        "cp -r tmp/x .claude/rules/",
        "cp -t docs a b",
        # twins of the denied shapes, inside the allowlist
        "cd docs && cd .. && rm docs/a.md",
        "(cd app); rm docs/a.md",
        "cd docs && (cd ..; ls); rm a.md",
        "cd docs && (cd app; ls); rm a.md",
        "(cd app && ls); mkdir -p docs/new",
        "xargs cp -t .claude/rules",
        "find .claude -exec cp {} docs/ \\;",
        "find .claude -exec grep x {} \\;",
        "find .claude -fprint .agentry/out.txt",
        "find .agentry -mindepth 1 -name x -exec rm {} \\;",
        "find .agentry -mindepth 1 -delete",
        "find docs -mindepth 2 -name '*.tmp' -delete",
        "find . -exec grep x {} +",
        "find app -name '*.py'",
        "rsync -a tmp/x/ .claude/",
        "rsync -a tmp/x/ docs --exclude app/",
        "tar -xf a.tar -C .claude",
        "tar -czf .agentry/x.tgz app",
        "tar -tf a.tar",
        "unzip a.zip -d docs/x",
        "unzip -l a.zip",
        "curl -s http://h/x",
        "curl -o .agentry/x.json http://h/x",
        "wget -O docs/x http://h/x",
        "wget -qO- http://h/x",
        "sort in.txt",
        "sort -o docs/x in.txt",
        "robocopy tmp/a docs /E",
        "xcopy tmp/a .claude /E",
        "cmd /c copy a docs/b",
        'pwsh -c "Get-Date"',
        "echo $CMD",
        "git restore .agentry/tasks/active/a.md",
        "git restore --source=HEAD~1 -- docs/a.md",
        "git checkout -- docs/a.md",
        "git clean -fd .agentry/tmp",
        "git rm --cached docs/a.md",
        "git mv .agentry/a .agentry/b",
        "git -C docs restore a.md",
        "cd docs && git restore a.md",
        "git checkout main",
        "git restore --staged .",
        "git restore --staged -sHEAD~1 app/x.py",
        "git rm -r --cached app",
        "git rm --cached -- app/x.py",
        # a branch switch or creation touches no path
        "git -C src checkout -q main",
        "git -C src checkout -b feature/task-0001",
        "git checkout bugfix/task-0001",
        "git checkout -b bugfix/task-0001 main",
        "git checkout main -- docs/a.md",
        "git reset --soft HEAD~1",
        "git stash list",
        "git stash show",
        "git checkout main --",
        "git -C src checkout main --",
        "git checkout -b bugfix/task-0001 --",
        "git -C src checkout -q main && git -C src merge -q --no-ff bugfix/task-0001 -m Merge",
        "git -C src checkout -b bugfix/task-0002",
        "git -C src add -A",
        "git -C src merge main",
        "git -C src reset --soft HEAD~1",
        "git -C src reset HEAD -- x.py",
        "git -C src stash list",
        "git rm --cached -- docs/a.md --no-quiet",
        # a substitution is a body of its own, and the command around it is read as written
        'out=$(python "$X/a.py" 2>&1)',
        'out=$(python "$AGENTRY_ROOT/tools/pipeline/advance.py" --task task-0001 2>&1); '
        'echo "$out" | tail -c 300',
        'x=$(cat "$f")',
        'd=$(cd "$D" && pwd)',
        "curl --output-dir docs -o a.json http://h/x",
        "curl --output-dir docs -O http://h/x",
        "curl --output-dir app -D docs/h.txt http://h/x",
        "curl --output-dir app -c docs/jar -o ../docs/a.json http://h/x",
        "curl --output-dir app --trace-ascii docs/t.txt http://h/x",
        "wget --version",
        "git clean -n",
        "git status",
        "git stash list",
        "cd docs && echo x > a.md",
        "cd .agentry && echo x | tee a.txt",
        "echo x > docs/a.md 2>&1",
        "cd .agentry && echo x > a.md && cd .. && echo y > docs/b.md",
        "ls docs 'oops",
        "touch docs/x",
    )

    def setUp(self):
        self.proj = make_project(self)
        patcher = unittest.mock.patch.object(pretool_gate, "orch_enabled", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def main_thread(self, command: str) -> int:
        payload = {"tool_name": "Bash", "tool_input": {"command": command},
                   "cwd": str(self.proj)}
        with unittest.mock.patch.object(pretool_gate, "read_payload", return_value=payload), \
                contextlib.redirect_stderr(io.StringIO()):
            return pretool_gate.main()

    def test_a_writer_outside_the_allowlist_is_refused(self):
        for command in self.DENIED:
            with self.subTest(command=command):
                self.assertEqual(2, self.main_thread(command))

    def test_a_writer_inside_the_allowlist_stays_allowed(self):
        for command in self.ALLOWED:
            with self.subTest(command=command):
                self.assertEqual(0, self.main_thread(command))
                self.assertEqual("", pretool_gate.orch_unplaced_write(command, str(self.proj)))

    def test_a_writer_onto_an_absolute_path_outside_the_project_is_refused(self):
        outside = (Path(self.proj).parent / "other" / "x.txt").as_posix()
        for command in (f"cp a {outside}", f"rm -f {outside}"):
            with self.subTest(command=command):
                self.assertEqual(2, self.main_thread(command))

    def test_an_untokenisable_command_with_a_mutation_is_refused_and_says_so(self):
        err = io.StringIO()
        payload = {"tool_name": "Bash", "tool_input": {"command": f"cp -r a {self.DEPLOY}/ 'oops"},
                   "cwd": str(self.proj)}
        with unittest.mock.patch.object(pretool_gate, "read_payload", return_value=payload), \
                contextlib.redirect_stderr(err):
            self.assertEqual(2, pretool_gate.main())
        self.assertIn("cannot be tokenised", err.getvalue())

    def test_an_expanded_operand_is_refused_with_the_literal_path_advice(self):
        for command, operand in (("cp x ~/.claude/a", "~/.claude/a"), ("rm -f .agentry/{a,b}", "{a,b}"),
                                 ("rm -f $F", "$F")):
            with self.subTest(command=command):
                err = io.StringIO()
                payload = {"tool_name": "Bash", "tool_input": {"command": command},
                           "cwd": str(self.proj)}
                with unittest.mock.patch.object(pretool_gate, "read_payload", return_value=payload), \
                        contextlib.redirect_stderr(err):
                    self.assertEqual(2, pretool_gate.main())
                self.assertIn(operand, err.getvalue())
                self.assertIn("Write the path literally", err.getvalue())

    def test_an_error_in_the_reader_is_an_allow_on_the_main_thread(self):
        with unittest.mock.patch.object(agent_gate, "orch_write_operands",
                                        side_effect=RuntimeError("boom")):
            self.assertEqual(0, self.main_thread("rm -f app/main.py"))

    def test_the_untokenisable_refusal_survives_an_error_in_the_reader(self):
        with unittest.mock.patch.object(agent_gate, "orch_write_operands",
                                        side_effect=RuntimeError("boom")):
            for command in ("cp a app/ 'oops", "touch app/x 'oops"):
                with self.subTest(command=command):
                    self.assertEqual(2, self.main_thread(command))

    def test_an_absolute_operand_is_placed_even_after_a_directory_the_walk_lost(self):
        docs = (Path(self.proj) / "docs" / "a.md").as_posix()
        app = (Path(self.proj) / "app" / "a.py").as_posix()
        self.assertEqual(0, self.main_thread(f"popd; rm -f {docs}"))
        self.assertEqual(0, self.main_thread(f"cd -; cp x {docs}"))
        self.assertEqual(2, self.main_thread(f"popd; rm -f {app}"))
        self.assertEqual(2, self.main_thread(f"cd -; cd docs; rm -f {app}"))
        self.assertEqual(0, self.main_thread(f"cd -; cd {Path(self.proj).as_posix()}/docs; rm -f a.md"))

    def refusal_text(self, command: str, config: dict | None = None) -> str:
        err = io.StringIO()
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.proj)}
        with unittest.mock.patch.object(pretool_gate, "read_payload", return_value=payload), \
                contextlib.redirect_stderr(err):
            if config is None:
                self.assertEqual(2, pretool_gate.main())
            else:
                with unittest.mock.patch.object(pretool_gate, "orch_cfg", return_value=config):
                    self.assertEqual(2, pretool_gate.main())
        return err.getvalue()

    def test_every_writer_refusal_ends_in_a_full_instruction(self):
        for command in ("cp a app/", "cp a $DEST", "touch app/x 'oops", "popd; rm x",
                        "echo x | xargs rm", "echo x > app/y"):
            with self.subTest(command=command):
                text = self.refusal_text(command)
                self.assertIn("Write inside the allowlist, or dispatch the owning agent.", text)
                self.assertNotIn(", or dispatch the owning agent instead", text)

    def test_the_refusal_names_the_extra_allow_patterns_of_the_project(self):
        self.assertNotIn("extra_allow", self.refusal_text("cp a app/"))
        config = {"enabled": True, "extra_allow": ["tmp/*", "notes/**"]}
        for command in ("cp a app/", "echo x > app/y"):
            with self.subTest(command=command):
                self.assertIn("extra_allow: tmp/*, notes/**", self.refusal_text(command, config))

    def test_a_bare_allowlisted_tree_is_allowed_as_a_destination_and_nothing_near_it(self):
        for path in ("docs/", "docs", ".claude/", ".claude", ".agentry", ".agentry/", "./docs/"):
            with self.subTest(path=path):
                self.assertTrue(pretool_gate.orch_allowed_path(path, directory=True))
                self.assertFalse(pretool_gate.orch_allowed_path(path))
        for path in ("docsx", ".claudex/", "app/", ".", "./", "doc"):
            with self.subTest(path=path):
                self.assertFalse(pretool_gate.orch_allowed_path(path, directory=True))

    def nested_paths(self) -> tuple:
        """Paths that hold an allowlisted tree name below the project root, not at it."""
        return ("app/docs/x.py", "src/plugin/docs/x", "src/x/.agentry/y",
                "src/.claude/rules/x.md", (Path(self.proj) / "app" / "docs" / "x.py").as_posix())

    def root_paths(self) -> tuple:
        return ("docs/x.md", ".claude/rules/x.md", ".agentry/tasks/backlog/x.md", "README.md",
                "CLAUDE.md", "docs/app/docs/x.md",
                (Path(self.proj) / "docs" / "x.md").as_posix(),
                (Path(self.proj) / ".claude" / "x.md").as_posix())

    def edit_verdict(self, tool: str, path: str, config: dict | None = None,
                     cwd: str | None = None) -> int:
        field = "content" if tool == "Write" else "new_string"
        payload = {"tool_name": tool, "tool_input": {"file_path": path, field: "x"},
                   "cwd": str(self.proj) if cwd is None else cwd}
        with unittest.mock.patch.object(pretool_gate, "read_payload", return_value=payload), \
                contextlib.redirect_stderr(io.StringIO()):
            if config is None:
                return pretool_gate.main()
            with unittest.mock.patch.object(pretool_gate, "orch_cfg", return_value=config):
                return pretool_gate.main()

    def test_an_allowlisted_tree_name_below_the_root_is_not_the_allowlisted_tree(self):
        for path in self.nested_paths():
            with self.subTest(path=path):
                self.assertFalse(pretool_gate.orch_allowed_path(path))
                self.assertFalse(pretool_gate.orch_allowed_path(path, directory=True))

    def test_edit_and_write_below_the_root_are_refused_and_at_the_root_allowed(self):
        for tool in ("Edit", "Write"):
            for path in self.nested_paths():
                with self.subTest(tool=tool, path=path):
                    self.assertEqual(2, self.edit_verdict(tool, path))
            for path in self.root_paths():
                with self.subTest(tool=tool, path=path):
                    self.assertEqual(0, self.edit_verdict(tool, path))

    def test_shell_writers_below_the_root_are_refused_and_at_the_root_allowed(self):
        for path in self.nested_paths():
            for command in (f"cp a {path}", f"mv a {path}", f"echo x > {path}",
                            f"cp a {path}/", f"rm -f {path}"):
                with self.subTest(command=command):
                    self.assertEqual(2, self.main_thread(command))
        for path in self.root_paths():
            for command in (f"cp a {path}", f"echo x > {path}", f"rm -f {path}"):
                with self.subTest(command=command):
                    self.assertEqual(0, self.main_thread(command))

    def test_a_shell_writer_after_a_cd_is_judged_where_it_resolves(self):
        self.assertEqual(2, self.main_thread("cd app && cp a docs/x.py"))
        self.assertEqual(2, self.main_thread("cd src && cp a .claude/x.md"))
        self.assertEqual(0, self.main_thread("cd docs && cp a x.md"))

    def test_a_relative_edit_path_is_judged_against_the_payload_cwd(self):
        app, docs = (self.proj / "app").as_posix(), (self.proj / "docs").as_posix()
        cases = ((app, "docs/x.py", 2), (app, "x.md", 2), (app, "../docs/x.md", 0),
                 (docs, "x.md", 0), (docs, "../app/x.py", 2), (docs, "README.md", 0),
                 ("", "docs/x.md", 0), ("", "app/x.py", 2), ("relative/dir", "docs/x.md", 0))
        for tool in ("Edit", "Write"):
            for cwd, path, expected in cases:
                with self.subTest(tool=tool, cwd=cwd, path=path):
                    self.assertEqual(expected, self.edit_verdict(tool, path, cwd=cwd))

    def test_the_edit_refusal_still_names_the_path_as_written(self):
        err = io.StringIO()
        app = (self.proj / "app").as_posix()
        payload = {"tool_name": "Write", "tool_input": {"file_path": "docs/x.py", "content": "x"},
                   "cwd": app}
        with unittest.mock.patch.object(pretool_gate, "read_payload", return_value=payload), \
                contextlib.redirect_stderr(err):
            self.assertEqual(2, pretool_gate.main())
        self.assertIn("'docs/x.py'", err.getvalue())

    def test_a_path_the_os_cannot_resolve_is_judged_as_written_not_allowed(self):
        for path in ("app/x\x00.py", "src/docs/x\x00.py", "x\x00.py"):
            with self.subTest(path=path):
                self.assertFalse(pretool_gate.orch_allowed_path(path))
                self.assertEqual(2, self.edit_verdict("Write", path))
        for path in ("docs/x\x00.py", ".claude/rules/x\x00.md", ".agentry/x\x00"):
            with self.subTest(path=path):
                self.assertTrue(pretool_gate.orch_allowed_path(path))

    def test_the_gate_stays_open_only_when_the_project_root_cannot_be_resolved(self):
        with unittest.mock.patch.object(state, "ROOT", Path("bad\x00root")):
            self.assertTrue(pretool_gate.orch_allowed_path("app/x.py"))

    def test_the_refusal_says_the_trees_are_those_of_the_project_root(self):
        text = self.refusal_text("cp a app/")
        self.assertIn("of the project root", text)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            pretool_gate.orch_check_edit("app/x.py")
        self.assertIn("of the project root", err.getvalue())

    def test_extra_allow_entries_and_home_plans_stay_allowed(self):
        config = {"enabled": True, "extra_allow": [".deploy", ".deploy/*", "tmp", "tmp/*"]}
        for path in (".deploy", ".deploy/agentry-local/plugin/x.py", "tmp", "tmp/snap/x.py"):
            with self.subTest(path=path):
                self.assertEqual(0, self.edit_verdict("Write", path, config))
        plans = (Path.home() / ".claude" / "plans" / "x.md").as_posix()
        self.assertTrue(pretool_gate.orch_allowed_path(plans))

    def test_the_refusal_names_the_operand(self):
        err = io.StringIO()
        payload = {"tool_name": "Bash", "tool_input": {"command": f"cp -r a {self.DEPLOY}/"},
                   "cwd": str(self.proj)}
        with unittest.mock.patch.object(pretool_gate, "read_payload", return_value=payload), \
                contextlib.redirect_stderr(err):
            self.assertEqual(2, pretool_gate.main())
        self.assertIn(f"{self.DEPLOY}/", err.getvalue())

    def test_a_subagent_is_not_judged_by_the_orchestrator_allowlist(self):
        payload = {"tool_name": "Bash", "agent_type": "senior-backend-dev",
                   "tool_input": {"command": "cp -r tmp/a app/"}, "cwd": str(self.proj)}
        with unittest.mock.patch.object(pretool_gate, "read_payload", return_value=payload), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(0, pretool_gate.main())


class OrchestratorGitTreeTest(unittest.TestCase):
    """A git call that rewrites the WHOLE working tree (reset --hard|--merge|--keep, stash,
    am, checkout -f) is judged at the top of the repository it runs in, however deep the
    directory it was started from: a repository above the allowlist is not the
    orchestrator's to rewrite. The calls that move a branch or touch the index
    (checkout, merge, add, reset --soft) stay as they were."""

    def setUp(self):
        self.proj = make_project(self)
        for repo in (self.proj / "src", self.proj / "docs" / "nested"):
            make_repo(repo)
        (self.proj / "src" / ".claude" / "rules").mkdir(parents=True)
        (self.proj / "docs" / "technical").mkdir()
        patcher = unittest.mock.patch.object(pretool_gate, "orch_enabled", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def verdict(self, command: str, cwd: str | None = None) -> int:
        payload = {"tool_name": "Bash", "tool_input": {"command": command},
                   "cwd": str(self.proj) if cwd is None else cwd}
        with unittest.mock.patch.object(pretool_gate, "read_payload", return_value=payload), \
                contextlib.redirect_stderr(io.StringIO()):
            return pretool_gate.main()

    def test_the_top_of_a_repository_is_the_nearest_directory_holding_a_dot_git(self):
        self.assertEqual(str(self.proj / "src"),
                         os.path.normpath(agent_gate.repo_top(str(self.proj / "src" / ".claude" / "rules"))))
        self.assertEqual(str(self.proj / "docs" / "nested"),
                         os.path.normpath(agent_gate.repo_top(str(self.proj / "docs" / "nested"))))

    def test_a_tree_rewriter_started_below_the_repository_top_is_refused(self):
        for command in ("git -C src/.claude/rules reset --hard", "git -C src/.claude/rules stash",
                        "cd src/.claude/rules && git reset --hard",
                        "cd src/.claude/rules && git stash -u", "git -C src reset --hard",
                        "git -C src/.claude checkout -f main", "git -C src/.claude am x.patch"):
            with self.subTest(command=command):
                self.assertEqual(2, self.verdict(command))

    def test_a_tree_rewriter_in_a_repository_the_allowlist_holds_is_allowed(self):
        for command in ("git -C docs/nested reset --hard", "cd docs/nested && git stash -u",
                        "git -C docs/nested checkout -f main"):
            with self.subTest(command=command):
                self.assertEqual(0, self.verdict(command))

    def test_a_tree_rewriter_with_no_repository_to_place_is_refused(self):
        with unittest.mock.patch.object(agent_gate, "repo_top", return_value=None):
            for command in ("git reset --hard", "cd docs/nested && git stash", "git checkout -f"):
                with self.subTest(command=command):
                    self.assertEqual("unplaced", pretool_gate.orch_unplaced(command, str(self.proj))[1])

    def test_a_call_that_moves_the_repository_is_refused(self):
        for command in ("GIT_DIR=src/.git git -C docs/nested reset --hard",
                        "git --git-dir=src/.git -C docs/nested reset --hard",
                        "git --work-tree=docs/nested reset --hard",
                        "git -c core.worktree=docs reset --hard",
                        "GIT_WORK_TREE=docs/nested git -C docs/nested stash",
                        "GIT_INDEX_FILE=x git -C docs/nested reset --hard"):
            with self.subTest(command=command):
                self.assertEqual(2, self.verdict(command))

    def test_the_branch_and_index_calls_the_pipeline_runs_stay_allowed(self):
        for command in ("git -C src checkout -q main", "git -C src checkout -b bugfix/task-0002",
                        "git -C src checkout -q main && git -C src merge -q --no-ff "
                        "bugfix/task-0001 -m Merge", "git -C src add -A", "git -C src merge main",
                        "git -C src reset --soft HEAD~1", "git -C src stash list",
                        "git -C src checkout main --", "git -C src status"):
            with self.subTest(command=command):
                self.assertEqual(0, self.verdict(command), command)

    def test_git_am_is_read_as_a_patch_application(self):
        for command in ("git am x.patch", "cd docs && git am --abort", "echo x | git am"):
            with self.subTest(command=command):
                self.assertRegex(command, pretool_gate.ORCH_PATCH_RE)
                self.assertEqual(2, self.verdict(command))
        self.assertEqual(2, self.verdict("git -C src am x.patch"))
        self.assertIsNone(pretool_gate.ORCH_PATCH_RE.search("git amend"))
        self.assertIsNone(pretool_gate.ORCH_PATCH_RE.search("git log --author=am"))

    def test_a_checkout_with_an_empty_tail_after_the_separator_names_no_path(self):
        for args in (["main", "--"], ["--"], ["-b", "x", "--"], ["-q", "main", "--"]):
            with self.subTest(args=args):
                self.assertIsNone(agent_gate.checkout_paths(args))
                self.assertFalse(agent_gate.git_writes_tree("checkout", args))
        self.assertEqual(["x.py"], agent_gate.checkout_paths(["--", "x.py"]))
        self.assertEqual(["x.py"], agent_gate.checkout_paths(["main", "--", "x.py"]))
        self.assertEqual(["."], agent_gate.checkout_paths(["."]))

    def test_a_forced_checkout_is_a_tree_write_and_a_branch_switch_is_not(self):
        for args in (["-f"], ["-f", "main"], ["--force", "main"], ["-fq", "main"], ["-qf", "main"],
                     ["--for", "main"], ["-f", "--"], ["main", "-f"]):
            with self.subTest(args=args):
                self.assertTrue(agent_gate.git_writes_tree("checkout", args))
        for args in (["main"], ["-b", "feature"], ["-bfeature", "main"], ["-q", "main"],
                     ["--detach", "main"], ["-B", "x", "main"], ["-bfix/x"]):
            with self.subTest(args=args):
                self.assertFalse(agent_gate.git_writes_tree("checkout", args))

    def test_the_trunk_freeze_still_reads_the_flows_of_a_task_tree(self):
        for sub, args in (("merge", ["main"]), ("commit", ["-m", "x"]), ("stash", ["list"]),
                          ("reset", ["--soft", "HEAD~1"]), ("checkout", ["-b", "x"]),
                          ("add", ["-A"])):
            with self.subTest(sub=sub):
                self.assertFalse(agent_gate.git_writes_tree(sub, args))
        for sub, args in (("stash", []), ("stash", ["pop"]), ("reset", ["--hard"]),
                          ("am", ["x.patch"]), ("checkout", ["-f"])):
            with self.subTest(sub=sub, args=args):
                self.assertTrue(agent_gate.git_writes_tree(sub, args))
        tree = str(self.proj / "src")
        found = list(agent_gate.trunk_write_operands("git stash -u", tree))
        self.assertEqual([(".", [tree])], [(tok, [os.path.normpath(d) for d in dirs])
                                           for tok, dirs in found])
        self.assertEqual([], list(agent_gate.trunk_write_operands("git merge main", tree)))

    def test_an_option_that_undoes_the_index_only_flag_makes_the_call_a_tree_write(self):
        for sub, args in (("rm", ["--cached", "--no-cached", "app/x.py"]),
                          ("rm", ["--no-cached", "--cached", "app/x.py"]),
                          ("restore", ["--staged", "--no-staged", "app/x.py"]),
                          ("restore", ["--staged", "--no-overlay", "app/x.py"])):
            with self.subTest(args=args):
                self.assertFalse(agent_gate.git_index_only(sub, args))
        for sub, args in (("rm", ["--cached", "app/x.py"]), ("rm", ["--cached", "--", "--no-x"]),
                          ("restore", ["--staged", "--", "app/x.py"]),
                          ("restore", ["--staged", "app/x.py"])):
            with self.subTest(args=args):
                self.assertTrue(agent_gate.git_index_only(sub, args))

    def test_curl_joins_the_output_directory_to_the_output_flags_only(self):
        url = "http://h/x"
        self.assertEqual([os.path.join("d", "a.json")],
                         agent_gate.curl_targets(["--output-dir", "d", "-o", "a.json", url]))
        self.assertEqual([os.path.join("d", "a.json")],
                         agent_gate.curl_targets(["--output-dir=d", "--output", "a.json", url]))
        self.assertEqual(["h.txt"], agent_gate.curl_targets(["--output-dir", "d", "-D", "h.txt", url]))
        self.assertEqual(["jar"], agent_gate.curl_targets(["--output-dir", "d", "-c", "jar", url]))
        self.assertEqual(["t.txt"], agent_gate.curl_targets(["--output-dir", "d", "--trace", "t.txt", url]))
        self.assertEqual(["t.txt"],
                         agent_gate.curl_targets(["--output-dir", "d", "--trace-ascii", "t.txt", url]))
        self.assertEqual(["h.txt", "jar", "d"],
                         [str(t) for t in agent_gate.curl_targets(
                             ["--output-dir", "d", "-D", "h.txt", "-c", "jar", "-O", url])])
        self.assertEqual(["h.txt"], agent_gate.curl_targets(["-D", "h.txt", "-o", "-", url]))

    def test_a_find_start_point_is_a_directory_only_when_the_find_skips_it(self):
        def starts(args):
            paths, _ = agent_gate.orch_find_targets(args, str(self.proj))
            return [(str(t), isinstance(t, agent_gate.Dir)) for t in paths]

        self.assertEqual([(".agentry", False)], starts([".agentry", "-delete"]))
        self.assertEqual([(".agentry", True)], starts([".agentry", "-mindepth", "1", "-delete"]))
        self.assertEqual([(".agentry", True)], starts([".agentry", "-mindepth", "2", "-delete"]))
        self.assertEqual([(".agentry", False)], starts([".agentry", "-mindepth", "0", "-delete"]))
        self.assertEqual([(".agentry", False)], starts([".agentry", "-exec", "rm", "{}", ";"]))
        self.assertEqual([(".agentry", True)],
                         starts([".agentry", "-mindepth", "1", "-exec", "rm", "{}", ";"]))
        self.assertEqual([(".claude", True)], starts([".claude", "-exec", "touch", "{}", ";"]))
        self.assertEqual([], starts([".agentry", "-exec", "grep", "x", "{}", ";"]))

    def test_a_writer_that_removes_its_sources_is_refused_as_a_writer_of_unjudged_paths(self):
        for command in ("rsync -a --remove-source-files app/ docs/x/",
                        "rsync -a --remove-source app/ docs/x/",
                        "tar -cf docs/x.tar --remove-files app", "robocopy app docs /MOV",
                        "robocopy app docs /MOVE /E", "robocopy app docs /Mov"):
            with self.subTest(command=command):
                self.assertEqual("unplaced", pretool_gate.orch_unplaced(command, str(self.proj))[1])
        for command in ("rsync -a app/ docs/x/", "tar -cf docs/x.tar app", "robocopy app docs /E"):
            with self.subTest(command=command):
                self.assertEqual(("", ""), pretool_gate.orch_unplaced(command, str(self.proj)))


class ShellScannerSyncTest(unittest.TestCase):
    """The text scanners must read quotes, substitutions and heredoc openers the way bash
    does: a command the gate sees as one harmless word but bash runs as several is the hole
    the readonly and docs default-deny exists to close. `nproc` is a harmless program that is
    not on the allowlist, so the verdict on it is the verdict on the hidden command."""

    HIDDEN = (
        ("escaped single quote", "echo \\'a;{p};b\\'"),
        ("escaped double quote", 'echo \\"a;{p};b\\"'),
        ("command in arithmetic expansion", "echo $(( $({p}) ))"),
        ("backtick in arithmetic expansion", "echo $(( `{p}` ))"),
        ("escaped heredoc opener", "echo x\\<<W ; echo b\n{p}\nW"),
        ("shift inside arithmetic expansion", "echo $((1<<W))\n{p}\nW"),
        ("shift inside an arithmetic command", "((1<<W))\n{p}\nW"),
        ("ansi-c quoted apostrophe", "echo $'\\'' ; {p} ; echo '\\'"),
        ("process id before a plain quote", "echo $$'\\' ; {p} ; echo $$'\\'"),
        ("quoted substitution in arithmetic expansion", "echo $(( '$({p})' ))"),
        ("heredoc lookalike in an arithmetic body", "echo $(( 1<<'echo'\nx=$({p})\necho\n ))"),
        ("closer inside a parameter expansion in arithmetic", "((a=1<<W${{x:-)}}))\n{p}\nW"),
        ("unclosed ansi-c span behind a comment", "echo hi # $'\\'\necho $({p})"),
        ("ansi-c opener in quotes nested in a parameter expansion",
         "echo \"${{x:-\"$'\\'\"}}\" ; echo $({p}) # '"),
        ("heredoc delimiter that goes on past the word the gate reads", "cat <<W.x\nW.x\n{p}\nW"),
        ("heredoc opener inside a parameter expansion", "echo ${{x:-<<W}}\n{p}\nW"),
        ("legacy arithmetic holding a quoted substitution", "echo $[ '$({p})' ]"),
        ("arithmetic command holding a quoted substitution", "(( '$({p})' ))"),
    )
    VISIBLE = (
        "echo $(( 1 + 2 ))", "echo $((1<<2))", "echo $(( (1+2)*3 ))",
        "echo $'a\\'b'", "echo $'a\\nb'", "echo \\'quoted\\'", "echo a\\;b",
        "cat <<EOF\nx\nEOF", "cat <<'EOF'\nit's\nEOF", "echo $(( 2 << 3 )) ; echo b",
        "echo $$ ; echo $$'x'", 'echo "${x:-"a b"}" ; echo c',
        'echo "${x:-$(date)}"', "echo $[ 1 + 2 ] $(( 0x1f ))",
        "echo a#b ${x#y} $# \"c # d\" 'e # f'",
        "cat <<'EOF'\n# it's a comment\nEOF", "echo a # note\necho b # other",
        "echo a # it's fine\necho b # don't", "echo ${x:-<<W} ; echo b", "[[ 1 -gt 0 ]]",
        "echo ${y:2:3} ${#x}",
        "echo $'\\x61\\x62' $'a\\x27b'", "echo ${a[@]} ${a[*]:1:2} ${@:1}", "cat <<'EOF'\n$((x))\nEOF",
        "echo $(( " + "1 + " * 60 + "1 ))",
    )
    # Arithmetic the shell evaluates on a name or an expansion runs what the value holds
    # (`x='a[$(cmd)]'; echo $((x))`), so only the orchestrator path, which judges the commands
    # themselves, lets these through.
    EVALUATED = (
        "echo $(( $(date) + 1 ))", "echo $(( $$ + 1 ))", "echo $(( ${x:-)} + $[1+2] ))",
        "x='a[$(nproc)]'; echo $((x))", "x='a[$(nproc)]'; y=$((x))", "echo $(( x ))", "echo $[ x ]",
        "(( x ))", "for ((i=0; i<n; i++)); do echo $i; done", "x=a; [[ x -gt 0 ]]",
        "[[ $x -eq 1 ]]", "[[ 1 -lt $x ]]", "[ -v 'a[$(nproc)]' ]", "test -v x", "[[ -v x ]]",
        "echo ${y[x]}", "echo ${y[$x]}", "echo ${s:x:1}", "echo ${s:1:x}", 'echo "$((x))"',
        "echo $(( $(echo 'a[$(nproc)]') ))", "echo ${a[@]:x}", "cat <<EOF\n$((x))\nEOF",
        "echo $(( " + "1 + " * 70 + "1 ))",
    )

    def setUp(self):
        self.proj = make_project(self)
        self.cwd = str(self.proj)
        patcher = unittest.mock.patch.object(pretool_gate, "orch_enabled", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def orch(self, command: str) -> int:
        with contextlib.redirect_stderr(io.StringIO()):
            return pretool_gate.orch_check_bash(command, self.cwd)

    def test_a_command_bash_runs_is_refused_for_readonly_and_docs(self):
        for profile in ("readonly", "docs"):
            for label, form in self.HIDDEN:
                with self.subTest(profile=profile, spelling=label):
                    self.assertEqual(2, bash(profile, form.format(p="nproc"), self.cwd)[0])

    def test_a_command_bash_runs_is_refused_on_the_orchestrator_path(self):
        for label, form in self.HIDDEN:
            with self.subTest(spelling=label):
                self.assertEqual(2, self.orch(form.format(p="rm -rf app")))

    def test_ansi_c_escapes_are_decoded_before_a_word_is_judged(self):
        for profile in ("readonly", "docs"):
            with self.subTest(profile=profile):
                self.assertEqual(2, bash(profile, "git log $'\\x2d\\x2doutput=f'", self.cwd)[0])
        self.assertTrue(pretool_gate.git_invokes("git $'\\x70ush' origin main", "push"))
        self.assertEqual(2, self.orch("$'\\x72\\x6d' -rf app"))
        for body, value in (("\\x2d\\x2doutput=f", "--output=f"), ("\\055\\x2d", "--"),
                            ("\\u002d\\U0000002d", "--"), ("a\\nb\\tc", "a\nb\tc"),
                            ("\\q\\xZZ", "\\q\\xZZ"), ("ab\\x00cd", "ab"),
                            ("\\cA", "\x01"), ("\\'\\\"\\\\", "'\"\\"),
                            ("\\xe2\\x82\\xac", "\u20ac")):
            with self.subTest(body=body):
                self.assertEqual(value, pretool_gate.ansi_c_value(body))
        # the decoded word reaches the tokeniser whole, whatever it holds
        self.assertEqual(["echo", "a'b"], pretool_gate.gate_tokens("echo $'a\\x27b'"))
        self.assertEqual(["echo", "?"], pretool_gate.gate_tokens("echo $'\\x1f'"))

    def test_arithmetic_on_a_name_or_an_expansion_is_refused_for_readonly_and_docs(self):
        for command in self.EVALUATED:
            for profile in ("readonly", "docs"):
                with self.subTest(profile=profile, command=command):
                    self.assertEqual(2, bash(profile, command, self.cwd)[0])
            with self.subTest(profile="orchestrator", command=command):
                self.assertEqual(0, self.orch(command))

    def test_a_literal_arithmetic_match_takes_linear_time(self):
        started = time.monotonic()
        for text in ("0x11 " * 28 + "x", "0x1" * 80 + "z", "1 " * 1000 + "x"):
            self.assertIsNone(agent_gate.LITERAL_ARITH_RE.fullmatch(text))
        self.assertTrue(agent_gate.LITERAL_ARITH_RE.fullmatch("0x1f + 0xA * 2 - (3 << 1)"))
        self.assertFalse(agent_gate.literal_arithmetic("1 + " * 70 + "1"))
        self.assertLess(time.monotonic() - started, 1.0)

    def test_the_same_text_without_a_hidden_command_stays_allowed(self):
        for command in self.VISIBLE:
            for profile in ("readonly", "docs"):
                with self.subTest(profile=profile, command=command):
                    self.assertEqual(0, bash(profile, command, self.cwd)[0])
            with self.subTest(profile="orchestrator", command=command):
                self.assertEqual(0, self.orch(command))

    def test_a_substitution_inside_an_arithmetic_expansion_is_a_command(self):
        self.assertEqual(["rm x"], pretool_gate.command_substitutions("echo $(( $(rm x) ))"))
        self.assertEqual(["rm x"], pretool_gate.command_substitutions('echo "$(( `rm x` ))"'))
        self.assertEqual(["echo ')'", "rm x"],
                         pretool_gate.command_substitutions("echo $(( $(echo ')') + $(rm x) ))"))
        self.assertEqual([], pretool_gate.command_substitutions("echo $(( 1 + (2 * 3) ))"))
        # `$((` that bash cannot read as arithmetic is a substitution holding a subshell
        self.assertEqual(["(rm x) | (cat)"], pretool_gate.command_substitutions("echo $((rm x) | (cat))"))

    def test_an_escaped_or_arithmetic_shift_is_no_heredoc_opener(self):
        for command in ("echo a\\<<W\nrm x\nW", "echo $((1<<W))\nrm x\nW", "((1<<W))\nrm x\nW"):
            with self.subTest(command=command):
                self.assertEqual((command, []), pretool_gate.split_heredocs(command))
        self.assertEqual([(False, "x")], pretool_gate.split_heredocs("cat <<W\nx\nW")[1])
        # an even run of backslashes leaves the operator unescaped
        self.assertEqual([(False, "rm x")], pretool_gate.split_heredocs("cat \\\\<<W\nrm x\nW")[1])

    def test_a_process_id_before_an_apostrophe_opens_a_plain_quote(self):
        text = "echo $$'\\' ; nproc ; echo $$'\\'"
        self.assertEqual("echo $$QQQ ; nproc ; echo $$QQQ", pretool_gate.mask_quoted(text))
        self.assertEqual(["x"], pretool_gate.command_substitutions("echo $$'\\' $(x) $$'\\'"))
        self.assertIn("nproc", pretool_gate.gate_tokens(text))
        self.assertEqual("echo $$'\\' $X $$'\\'",
                         agent_gate.flatten_substitutions("echo $$'\\' $(a) $$'\\'"))

    def test_a_quoted_substitution_in_arithmetic_is_still_a_command(self):
        self.assertEqual(["nproc"], pretool_gate.command_substitutions("echo $(( '$(nproc)' ))"))

    def test_text_after_a_hash_is_still_read_as_what_bash_runs(self):
        # no comment model: each of these runs the push in bash, so each must stay visible
        for command in ("echo a\\ #; git push origin main", "echo a\\;#; git push origin main",
                        "echo a\\&#; git push origin main", "echo a\\|#; git push origin main",
                        "echo a\\(#; git push origin main",
                        "echo `echo a # x`; git push origin main",
                        "cat <<EOF\n# $(git push origin main)\nEOF",
                        "[[ $x =~ (#a) ]]; git push origin main",
                        "echo $[ 1 # $(git push origin main) ]"):
            with self.subTest(command=command):
                self.assertTrue(pretool_gate.git_invokes(command, "push"))
                self.assertTrue(agent_gate.program_denied(command, "readonly"))

    # NOT COVERED: apostrophes in `#` comments can still desync the scanners. None of them
    # models comments (a scanner may ignore text but never rewrite it, and a `#` cannot be
    # told from the text of a word without a parser), so a quote in a comment pairs with
    # the next one and hides the lines between. Each of these runs `nproc` in bash and is
    # allowed for readonly and docs; if one is ever refused, move it to HIDDEN and delete it
    # here.
    KNOWN_OPEN = (
        "echo a # '\nnproc\necho b # '", "echo a # \"\nnproc\necho b # \"",
        "(echo a)#it's\nnproc\necho b # '", "echo a # '\n$(nproc)\necho b # '",
        "(echo a)#it's\n$(nproc)\necho b # '",
    )

    def test_apostrophes_in_comments_can_still_desync_the_scanners(self):
        for command in self.KNOWN_OPEN:
            for profile in ("readonly", "docs"):
                with self.subTest(profile=profile, command=command):
                    self.assertEqual(0, bash(profile, command, self.cwd)[0])

    # `#` after an escaped blank or a closer is the middle of a word, not a comment: the
    # quote it carries is a real quote and pairs with the one on the next line, which leaves
    # the substitution there live. Bash runs each of these.
    LIVE_BEHIND_A_HASH = (
        "echo a\\ #\"\n'$({p})'\"", "echo $(true)#\"\n'$({p})'\"",
        "echo a\\ #'\n'$({p})''", "echo $(true)#'\n'$({p})''",
    )

    def test_a_substitution_behind_a_hash_that_is_part_of_a_word_stays_visible(self):
        for form in self.LIVE_BEHIND_A_HASH:
            with self.subTest(command=form):
                self.assertIn("git push origin main", pretool_gate.command_substitutions(
                    form.format(p="git push origin main")))
                self.assertTrue(pretool_gate.git_invokes(form.format(p="git push origin main"), "push"))
                for profile in ("readonly", "docs"):
                    self.assertEqual(2, bash(profile, form.format(p="nproc"), self.cwd)[0])
                self.assertEqual(2, self.orch(form.format(p="rm -rf app")))

    def test_the_tokeniser_never_rewrites_the_text_it_does_not_model(self):
        # where a `#` is no comment, a quoted word stays the quoted word it is
        for command in ("echo ${x/ #/y}; git 'push' origin main", "echo a\\ #; git 'push' origin main",
                        "echo a\\;#; git 'push' origin main", "echo $(x)#y; git 'push' origin main",
                        "(echo a)#y; git 'push' origin main"):
            with self.subTest(command=command):
                self.assertTrue(pretool_gate.git_invokes(command, "push"))
                self.assertTrue(agent_gate.program_denied(command, "readonly"))
        for profile in ("readonly", "docs"):
            with self.subTest(profile=profile):
                self.assertEqual(2, bash(profile, "echo a\\ #; git 'log' '--output=f'", self.cwd)[0])

    def test_a_hash_after_a_closer_is_no_comment_to_the_heredoc_scan(self):
        # the quoted span behind it hides the `<<W` from the scan, as it does the words in it
        command = "echo $(x)#y '<<W '\nid\nW"
        self.assertEqual((command, []), pretool_gate.split_heredocs(command))

    def test_a_quoted_substitution_in_legacy_arithmetic_or_an_arithmetic_command_runs(self):
        self.assertEqual(["nproc"], pretool_gate.command_substitutions("echo $[ '$(nproc)' ]"))
        self.assertEqual(["nproc"], pretool_gate.command_substitutions("(( '$(nproc)' ))"))
        self.assertEqual(["nproc"], pretool_gate.command_substitutions('echo "$[ \'`nproc`\' ]"'))
        self.assertEqual(["rm x", "y"],
                         pretool_gate.command_substitutions("echo $[ 1 + $(rm x) ] $(( ((1)) + $(y) ))"))
        self.assertEqual([], pretool_gate.command_substitutions("echo $[ 1 + 2 ] '$(nproc)'"))
        # `((` that bash cannot read as arithmetic is two subshell parentheses
        self.assertEqual([], pretool_gate.command_substitutions("((echo a) | (cat))"))

    def test_a_heredoc_delimiter_is_the_whole_word_and_only_then_an_opener(self):
        for command in ("cat <<W.x\nW.x\nrm x\nW", "cat <<W-x\nW-x\nrm x\nW", "cat <<'W'x\nWx\nrm x\nW",
                        "cat <<W\\x\nWx\nrm x\nW", "cat <<W$x\nW\nrm x\nW"):
            with self.subTest(command=command):
                self.assertEqual((command, []), pretool_gate.split_heredocs(command))
        for opener in ("cat <<W", "cat <<W ", "cat <<'W'", "cat <<-W", "cat <<W;", "cat <<W|cat", "cat <<W>f",
                       "(cat <<W)", "cat <<W&"):
            with self.subTest(opener=opener):
                self.assertEqual([("'" in opener, "x")], pretool_gate.split_heredocs(opener + "\nx\nW")[1])

    def test_a_shift_or_text_inside_an_expansion_is_no_heredoc_opener(self):
        for command in ("echo ${x:-<<W}\nrm x\nW", "echo $[1<<W]\nrm x\nW",
                        "echo ${x:-$(echo a)<<W}\nrm x\nW", "echo ${x:-<<W} $[1<<V]\nrm x\nW\nV"):
            with self.subTest(command=command):
                self.assertEqual((command, []), pretool_gate.split_heredocs(command))
        # a heredoc behind an expansion, and behind a pair of process ids, still is one
        self.assertEqual(("echo ${x} ", [(False, "body")]),
                         pretool_gate.split_heredocs("echo ${x} <<W\nbody\nW"))
        self.assertEqual([(False, "body")], pretool_gate.split_heredocs("echo $$ <<W\nbody\nW")[1])
        self.assertEqual([(False, "body")], pretool_gate.split_heredocs("echo ${x} $$[1] <<W\nbody\nW")[1])

    def test_unmatched_arithmetic_openers_stay_inside_the_scan_budget(self):
        command = "cat <<W\nx\nW\necho " + "(( " * 3000 + "\nx\n"
        self.assertTrue(pretool_gate.too_complex(command))
        self.assertFalse(pretool_gate.too_complex("cat <<W\nx\nW\necho $(( 1 + 2 )) (( 3 ))"))

    def test_a_double_quoted_process_id_before_a_paren_is_text_but_the_span_pairs_as_bash_reads_it(self):
        # bash expands "$$(a)" as the pid followed by "(a)", yet finds the closing quote as
        # if `$(` opened a substitution: the span ends where bash ends it, nothing runs
        self.assertEqual([], pretool_gate.command_substitutions('echo "$$(nproc)"'))
        self.assertEqual(8, pretool_gate._dq_end('"$$(a)b" ; x', 0))
        self.assertEqual(-1, pretool_gate._dq_end('"$$(a")b" ; x', 0))

    def test_ansi_c_quoting_ends_at_the_unescaped_apostrophe(self):
        masked = pretool_gate.mask_quoted("echo $'a\\'b;c' ; rm x")
        self.assertTrue(masked.endswith("; rm x"))
        self.assertNotIn("b;c", masked)
        self.assertEqual(["rm x"], pretool_gate.command_substitutions("echo $'$(x\\')' $(rm x)"))
        self.assertEqual(2, pretool_gate.pad_separators("echo $'\\'' ; nproc ; echo '\\'").count(";"))


class TokenizerEdgeTest(unittest.TestCase):
    """Smaller holes in the readers the orchestrator and subagent gates share."""

    def setUp(self):
        self.proj = make_project(self)
        for repo in (self.proj / "src", self.proj / "docs" / "nested"):
            make_repo(repo)
        patcher = unittest.mock.patch.object(pretool_gate, "orch_enabled", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def verdict(self, command: str) -> int:
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.proj)}
        with unittest.mock.patch.object(pretool_gate, "read_payload", return_value=payload), \
                contextlib.redirect_stderr(io.StringIO()):
            return pretool_gate.main()

    def edit(self, path: str, cwd: str) -> int:
        with contextlib.redirect_stderr(io.StringIO()):
            return pretool_gate.orch_check_edit(path, cwd)

    def test_a_unicode_digit_after_mindepth_is_no_number_and_raises_nothing(self):
        for token in ("²", "٣", "1²"):
            with self.subTest(token=token):
                self.assertFalse(agent_gate.find_skips_start_points(["-mindepth", token]))
        self.assertTrue(agent_gate.find_skips_start_points(["-mindepth", "1"]))
        self.assertEqual(2, self.verdict("find .agentry -mindepth ² -delete"))

    def test_the_git_bash_spelling_of_the_robocopy_move_flag_removes_sources(self):
        for flag in ("/MOV", "/MOVE", "//MOV", "//MOVE", "//move", "/Mov"):
            with self.subTest(flag=flag):
                self.assertTrue(agent_gate.removes_sources("robocopy", ["app", "docs", flag]))
        for flag in ("/E", "///MOVE", "/MOVES"):
            with self.subTest(flag=flag):
                self.assertFalse(agent_gate.removes_sources("robocopy", ["app", "docs", flag]))
        self.assertEqual("unplaced", pretool_gate.orch_unplaced(
            "robocopy app docs //MOVE /E", str(self.proj))[1])

    def test_the_rsync_alias_for_removing_sources_is_recognised(self):
        for flag in ("--remove-source-files", "--remove-sent-files", "--remove-sent"):
            with self.subTest(flag=flag):
                self.assertTrue(agent_gate.removes_sources("rsync", ["-a", flag, "app/", "docs/"]))
        self.assertFalse(agent_gate.removes_sources("rsync", ["-a", "app/", "docs/"]))
        self.assertEqual("unplaced", pretool_gate.orch_unplaced(
            "rsync -a --remove-sent-files app/ docs/x/", str(self.proj))[1])

    def test_a_repository_top_needs_a_head_or_a_gitdir_file(self):
        root = self.proj / "docs" / "probe"
        (root / "bare" / "deep").mkdir(parents=True)
        (root / "bare" / ".git").mkdir()
        self.assertEqual(os.path.normpath(self.proj / "src"),
                         os.path.normpath(agent_gate.repo_top(str(self.proj / "src"))))
        # the walk climbs past a `.git` that is no repository, to whatever real one lies above
        self.assertNotEqual(os.path.normpath(root / "bare"),
                            os.path.normpath(agent_gate.repo_top(str(root / "bare" / "deep")) or ""))
        (root / "linked" / "deep").mkdir(parents=True)
        make_repo(root / "elsewhere")
        (root / "linked" / ".git").write_text("gitdir: ../elsewhere/.git\n", encoding="utf-8")
        self.assertEqual(os.path.normpath(root / "linked"),
                         os.path.normpath(agent_gate.repo_top(str(root / "linked" / "deep"))))
        (root / "junk" / "deep").mkdir(parents=True)
        (root / "junk" / ".git").write_text("not a gitfile\n", encoding="utf-8")
        self.assertNotEqual(os.path.normpath(root / "junk"),
                            os.path.normpath(agent_gate.repo_top(str(root / "junk" / "deep")) or ""))

    def test_a_unc_place_has_no_repository_top(self):
        for place in ("\\\\host\\share\\repo", "//host/share/repo"):
            with self.subTest(place=place):
                self.assertIsNone(agent_gate.repo_top(place))

    def test_a_repository_without_a_head_is_no_repository_to_allow(self):
        self.assertEqual(0, self.verdict("git -C docs/nested reset --hard"))
        (self.proj / "docs" / "nested" / ".git" / "HEAD").unlink()
        self.assertEqual(2, self.verdict("git -C docs/nested reset --hard"))

    def test_a_checkout_reading_its_paths_from_a_file_writes_the_tree(self):
        for args in (["--pathspec-from-file=list.txt"], ["--pathspec-from-file", "list.txt"],
                     ["main", "--pathspec-from-file=list.txt"], ["--pathspec-from-fi=list.txt"]):
            with self.subTest(args=args):
                self.assertTrue(agent_gate.git_writes_tree("checkout", args))
        self.assertEqual(["."], agent_gate.git_tree_paths("checkout", ["--pathspec-from-file=l"]))

    def test_a_forced_switch_writes_the_tree_and_a_plain_switch_does_not(self):
        for args in (["-f", "main"], ["--force", "main"], ["--discard-changes", "main"],
                     ["-fc", "x"], ["--discard", "main"], ["main", "-f"]):
            with self.subTest(args=args):
                self.assertTrue(agent_gate.git_writes_tree("switch", args))
        for args in (["main"], ["-c", "feature"], ["-C", "x"], ["--detach", "main"], ["-cfix"],
                     ["-cf", "x"], ["--create", "x"], ["--force-create", "x"], ["-q", "main"], ["-"]):
            with self.subTest(args=args):
                self.assertFalse(agent_gate.git_writes_tree("switch", args))

    def test_a_forced_switch_is_judged_at_the_top_of_its_repository(self):
        (self.proj / "src" / ".claude" / "rules").mkdir(parents=True)
        for command in ("git -C src switch -f main",
                        "git -C src/.claude/rules switch --discard-changes main",
                        "cd src/.claude && git switch -f x"):
            with self.subTest(command=command):
                self.assertEqual(2, self.verdict(command))
        for command in ("git -C src switch main", "git -C src switch -c bugfix/task-0002",
                        "git -C docs/nested switch -f main"):
            with self.subTest(command=command):
                self.assertEqual(0, self.verdict(command))

    def test_a_git_directory_needs_objects_and_refs_as_well_as_a_head(self):
        root = self.proj / "docs" / "probe"
        for missing in ("objects", "refs"):
            repo = root / f"no-{missing}"
            make_repo(repo)
            (repo / ".git" / missing).rmdir()
            (repo / "deep").mkdir()
            with self.subTest(missing=missing):
                self.assertFalse(agent_gate.is_git_entry(str(repo / ".git")))
                self.assertNotEqual(os.path.normpath(repo),
                                    os.path.normpath(agent_gate.repo_top(str(repo / "deep")) or ""))
        (root / "full" / "deep").mkdir(parents=True)
        make_repo(root / "full")
        self.assertTrue(agent_gate.is_git_entry(str(root / "full" / ".git")))
        self.assertEqual(os.path.normpath(root / "full"),
                         os.path.normpath(agent_gate.repo_top(str(root / "full" / "deep"))))
        # a repository the allowlist holds, but with a lone HEAD, is not one
        for name in ("objects", "refs"):
            (self.proj / "docs" / "nested" / ".git" / name).rmdir()
        self.assertEqual(2, self.verdict("git -C docs/nested reset --hard"))

    def test_a_gitdir_file_must_name_a_git_directory(self):
        root = self.proj / "docs" / "probe"
        make_repo(root / "main")
        private = root / "main" / ".git" / "worktrees" / "w"
        private.mkdir(parents=True)
        (private / "HEAD").write_text("ref: refs/heads/w\n", encoding="utf-8")
        (private / "commondir").write_text("../..\n", encoding="utf-8")
        for name in ("wt", "gone", "lone", "empty", "badcommon", "relative"):
            (root / name).mkdir()
        (root / "lone" / "git").mkdir()
        (root / "lone" / "git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (root / "badcommon" / "git").mkdir()
        (root / "badcommon" / "git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (root / "badcommon" / "git" / "commondir").write_text("../../lone/git\n", encoding="utf-8")
        for name, target, valid in (("wt", private.as_posix(), True), ("gone", "nowhere/.git", False),
                                    ("lone", "git", False), ("empty", "", False),
                                    ("badcommon", "git", False), ("relative", "../main/.git", True)):
            (root / name / ".git").write_text(f"gitdir: {target}\n", encoding="utf-8")
            with self.subTest(name=name):
                self.assertEqual(valid, agent_gate.is_git_entry(str(root / name / ".git")))

    def test_a_checkout_or_restore_reading_pathspecs_from_a_file_acts_on_the_whole_tree(self):
        self.assertTrue(agent_gate.rewrites_whole_tree("rm", ["--pathspec-from-file=l"]))
        self.assertFalse(agent_gate.rewrites_whole_tree("rm", ["x.md"]))
        for sub in ("checkout", "restore"):
            for args in (["--pathspec-from-file=l"], ["main", "--pathspec-from-file", "l"],
                         ["--pathspec-from-fi=l"]):
                with self.subTest(sub=sub, args=args):
                    self.assertTrue(agent_gate.rewrites_whole_tree(sub, args))
        for sub, args in (("checkout", ["main"]), ("checkout", ["--", "x.py"]),
                          ("restore", ["x.py"]), ("restore", ["--source=HEAD", "x.py"])):
            with self.subTest(sub=sub, args=args):
                self.assertFalse(agent_gate.rewrites_whole_tree(sub, args))

    def test_a_pathspec_file_is_judged_at_the_top_of_its_repository(self):
        # a line of the file may begin with `:/`, which names the top of the repository: here
        # the project root, outside the allowlist, while docs/sub is inside it
        make_repo(self.proj)
        (self.proj / "docs" / "sub").mkdir()
        for command in ("git -C docs/sub checkout --pathspec-from-file=l.txt",
                        "git -C docs/sub restore --pathspec-from-file=l.txt",
                        "git -C docs/sub rm --pathspec-from-file=l.txt",
                        "cd docs/sub && git checkout --pathspec-from-file l.txt"):
            with self.subTest(command=command):
                self.assertEqual(2, self.verdict(command))
        for command in ("git -C docs/nested checkout --pathspec-from-file=l.txt",
                        "git -C docs/sub restore --staged --pathspec-from-file=l.txt",
                        "git -C docs/sub checkout main", "git -C docs/sub checkout -- x.md"):
            with self.subTest(command=command):
                self.assertEqual(0, self.verdict(command))

    def test_a_leading_tilde_names_the_home_directory_as_the_file_tools_read_it(self):
        home = tmproot.sandbox(self, "home-") / "home"
        (home / ".claude" / "plans").mkdir(parents=True)
        env = {"HOME": str(home), "USERPROFILE": str(home)}
        with unittest.mock.patch.dict(os.environ, env):
            for path in ("~/.claude/plans/x.md", "~\\.claude\\plans\\x.md"):
                for cwd in ("", str(self.proj)):
                    with self.subTest(path=path, cwd=cwd):
                        self.assertEqual(0, self.edit(path, cwd))
            for path in ("~/notes.md", "~", "~/.claude/settings.json"):
                with self.subTest(path=path):
                    self.assertEqual(2, self.edit(path, str(self.proj)))
        for path in ("~notes.md", "app/~x.py"):
            with self.subTest(path=path):
                self.assertEqual(2, self.edit(path, str(self.proj)))
        self.assertEqual(0, self.edit("docs/~x.md", str(self.proj)))


class UnparseableMessageTest(unittest.TestCase):
    """A heredoc body with an unbalanced apostrophe must not make the dev gate say
    "approve.py is orchestrator-only". It is data, and a command that really cannot
    be tokenised says so."""

    def test_the_quoted_heredoc_with_an_apostrophe_is_no_longer_read_as_approve_py(self):
        command = "python - <<'PY'\n# it's a test\nprint(1)\nPY"
        self.assertIsNotNone(pretool_gate.executed_names(command))
        self.assertFalse(pretool_gate.runs_approve_script(command))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(0, agent_gate.handle_dev("Bash", {"command": command}, cwd="."))

    def test_a_real_parse_failure_names_the_parse_not_a_script(self):
        for handler in (agent_gate.handle_dev, agent_gate.handle_readonly, agent_gate.handle_docs):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = handler("Bash", {"command": "echo it's"}, cwd=".")
            self.assertEqual(2, code)
            self.assertIn("cannot be tokenised", err.getvalue())
            self.assertNotIn("approve.py", err.getvalue())

    def test_approve_py_in_a_heredoc_with_an_apostrophe_is_still_refused(self):
        command = "python plugin/tools/pipeline/approve.py --task t --gate commit <<'EOF'\nit's\nEOF"
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(2, agent_gate.handle_dev("Bash", {"command": command}, cwd="."))
        self.assertIn("orchestrator-only", err.getvalue())


if __name__ == "__main__":
    unittest.main()
