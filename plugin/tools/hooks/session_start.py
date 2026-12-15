#!/usr/bin/env python3
"""SessionStart hook - one process instead of three.

Does, in order, all fail-open:
  0. Export CLAUDE_PROJECT_DIR and AGENTRY_ROOT into $CLAUDE_ENV_FILE so the Bash
     tool and the scripts it runs find both roots (see export_roots).
  0.5 Give the project its own copy of the status line and wire it into
     .claude/settings.local.json (see status_line_setup); a statusLine that is not
     ours is never touched. Its one-line messages also go out as the systemMessage.
  1. Remove stray Windows `nul`/`NUL` entries. The `2>NUL` spelling leaves them
     (bash has no device named NUL, so it opens a file); `2>/dev/null` does
     not, MSYS2 mounts a real device there. See rules/quality-standard.md.
     Win32 resolves the name as the reserved device, so `Path.is_file()` is
     False, `Path.exists()` is True in EVERY directory (entry or not) and
     `unlink()` raises WinError 5. So the entry is found by listing the
     directory (os.scandir) and removed by bash (`rm -f`), the same tool
     hooks/cleanup-nul.sh uses. An exists()-based guard would fire at the
     reserved device every session. Failures are printed, not swallowed.
  1.5 Print every pipeline dial that is not at its default (mode, approvals,
     swarm) and, with the swarm on, the resume note of each in-flight umbrella
     task (.agentry/tasks/swarm/<task>/resume.md).
  2. Print the pipeline resume summary (in-flight runs from state.py).
  3. Sync the codegraph index (one status line; silent skip if CLI absent).
  3.5 Module-map drift check (tools/memory/codebase_sync.py --check): silent
     when fresh, prints changed paths + the update instruction on drift.

There is no memory-size health check any more: memory is a queried SQLite store
(.agentry/memory/memory.db), not a file head under a cap, so it does not overflow
an injection window and needs no curation nudge.

Anything printed to stdout is injected into the session context, so every
branch stays quiet unless it has something actionable to say (token economy).
A bug here must never brick the session: every step swallows its own errors.

Output channel: stdout that does not start with
`{` is plain text and becomes context; stdout that does is parsed as ONE JSON
document, so plain lines and JSON cannot share it. Every step prints as before,
into a buffer. Normally the buffer is printed unchanged. When a run is parked
BLOCKED the person starting the session has to be told, and `systemMessage` is
the field for him, so then the buffer goes out as the `additionalContext` of one
JSON envelope with the `systemMessage` beside it. Nothing the steps print is lost
in either shape.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

# tools/paths.py decides the project root; tools/ is not on sys.path by default.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import paths

HERE = Path(__file__).resolve()
TOOLS_DIR = HERE.parents[1]           # .../plugin/tools
ROOT = paths.PROJECT_ROOT


def export_roots() -> None:
    """Hand both roots to the Bash tool by appending them to $CLAUDE_ENV_FILE.

    CLAUDE_PROJECT_DIR and CLAUDE_PLUGIN_ROOT reach hooks and nothing else; a Bash tool, a subagent's Bash
    tool and the `shell=True` children of both see neither. What a SessionStart hook
    writes into this file does reach all of them, so a script run from Bash
    (advance.py, approve.py, memory.py, a gate command) finds its project root, and
    a prompt can say `python "$AGENTRY_ROOT/tools/..."`. CLAUDE_PROJECT_DIR is
    exported as well because an env-file export is the only thing that beat a stale
    value inherited from a parent session. The variable exists for SessionStart
    hooks only; absent, there is nothing to do."""
    target = os.environ.get("CLAUDE_ENV_FILE", "").strip()
    if not target:
        return
    exports = {paths.PROJECT_ENV: ROOT.as_posix(), paths.PLUGIN_ENV: paths.PLUGIN_ROOT.as_posix()}
    try:
        with open(target, "a", encoding="utf-8", newline="\n") as handle:
            handle.writelines(f"export {name}={shlex.quote(value)}\n" for name, value in exports.items())
    except OSError as exc:
        print(f"env export: could not write {target}: {exc} - scripts run from Bash will not "
              f"find the project root until {paths.PROJECT_ENV} is exported by hand")


STATUS_LINE = {"type": "command",
               "command": 'python "$CLAUDE_PROJECT_DIR/.claude/statusline/status_line.py"'}
# status_line.py and everything it imports, relative to tools/. Flat in the project:
# Python puts the script's own directory first on sys.path, so no source edit is needed.
# events.py is left out on purpose, state.py imports it inside try/except.
STATUS_LINE_FILES = ("hooks/status_line.py", "paths.py", "pipeline/state.py", "pipeline/waiting.py",
                     "pipeline/mode.py", "pipeline/approvals.py", "pipeline/swarm.py")


GITIGNORE = "*\n"   # the copy is generated: never committed, never linted
NOTICES: list[str] = []   # one-line status-line messages, also shown to the User as systemMessage


def say(line: str) -> None:
    print(line)
    NOTICES.append(line)


def read_settings(path: Path) -> tuple[dict | None, str]:
    """(settings, "") for a JSON object or an absent file ({}); (None, reason) otherwise."""
    if not path.is_file():
        return {}, ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        return None, " ".join(str(exc).split())
    return (data, "") if isinstance(data, dict) else (None, "not a JSON object")


def replace_atomically(path: Path, write) -> None:
    """write(tmp) fills a sibling temp file, which then replaces `path` in one step. The temp
    name carries the pid so two racing sessions do not trip over each other's file; it is
    removed when anything fails (settings.local.json may hold secrets) and the target's
    permissions are kept."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        write(tmp)
        if path.exists():
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def refresh_status_line_copy(project: Path, tools_dir: Path) -> None:
    """Copy the status line into <project>/.claude/statusline/ when the stamp differs from
    the installed plugin version or a file is missing; otherwise touch nothing."""
    dest = project / ".claude" / "statusline"
    stamp = dest / ".version"
    try:
        manifest_path = tools_dir.parent / ".claude-plugin" / "plugin.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        version = str(manifest.get("version", ""))
    except (OSError, ValueError, AttributeError, RecursionError):
        version = ""
    names = [Path(rel).name for rel in STATUS_LINE_FILES]
    try:
        stamped = stamp.read_text(encoding="utf-8")
    except (OSError, ValueError):   # absent or corrupt: the copy counts as stale
        stamped = None
    if stamped == version and all((dest / name).is_file() for name in [*names, ".gitignore"]):
        return
    dest.mkdir(parents=True, exist_ok=True)
    for rel, name in zip(STATUS_LINE_FILES, names):
        replace_atomically(dest / name, lambda tmp, src=tools_dir / rel: shutil.copyfile(src, tmp))
    replace_atomically(dest / ".gitignore",
                       lambda tmp: tmp.write_text(GITIGNORE, encoding="utf-8", newline="\n"))
    replace_atomically(stamp, lambda tmp: tmp.write_text(version, encoding="utf-8"))


def status_line_setup(project: Path, tools_dir: Path) -> None:
    """Give the project its own copy of the status line and point settings.local.json at it.

    A statusLine found in settings.json (ours or not) or a different one in
    settings.local.json is never touched, and then nothing is copied either. An
    unreadable settings file is left alone and reported. To opt out, replace our
    statusLine in settings.local.json with your own: a different one is never overwritten."""
    settings = project / ".claude" / "settings.json"
    local_path = project / ".claude" / "settings.local.json"
    shared, why = read_settings(settings)
    if shared is None:
        say(f"status line: {settings.name} is unreadable ({why}); not wired")
        return
    if "statusLine" in shared:
        return
    local, why = read_settings(local_path)
    if local is None:
        say(f"status line: {local_path.name} is unreadable ({why}); left untouched, not wired")
        return
    if "statusLine" in local and local["statusLine"] != STATUS_LINE:
        return
    try:
        refresh_status_line_copy(project, tools_dir)
        if "statusLine" in local:
            return
        local["statusLine"] = STATUS_LINE
        text = json.dumps(local, indent=2, ensure_ascii=False) + "\n"
        local_path.parent.mkdir(parents=True, exist_ok=True)
        replace_atomically(local_path, lambda tmp: tmp.write_text(text, encoding="utf-8", newline="\n"))
    except OSError as exc:
        say(f"status line: could not set it up: {' '.join(str(exc).split())}")
        return
    say(f"status line: wired into .claude/{local_path.name} (copy in .claude/statusline/); "
        f"it shows from the next session start")


def stray_nul_entries(root: Path) -> list[str]:
    """Names in `root` that are a NUL entry, read from the directory listing.
    Never from the path: Path("NUL").exists() is True with no entry at all."""
    with os.scandir(root) as entries:
        return [e.name for e in entries
                if e.name.lower() == "nul" and e.is_file(follow_symlinks=False)]


def find_bash() -> str | None:
    """Git bash beside git on Windows: a bare `bash` there can be WSL, a
    different operating system. Elsewhere, the bash on PATH."""
    if os.name != "nt":
        return shutil.which("bash")
    git = shutil.which("git")
    if git:
        for parent in Path(git).resolve().parents[:3]:
            candidate = parent / "bin" / "bash.exe"
            if candidate.is_file():
                return str(candidate)
    return None


def cleanup_nul() -> None:
    try:
        names = stray_nul_entries(ROOT)
    except OSError as exc:
        print(f"nul cleanup: cannot list {ROOT}: {exc}")
        return
    if not names:
        return
    listed = ", ".join(names)
    try:
        bash = find_bash()
        if bash is None:
            print(f"nul cleanup: {listed} in {ROOT} needs bash to remove and none was "
                  f"found - run `rm -f {listed}` from Git bash")
            return
        proc = subprocess.run([bash, "-c", 'rm -f -- "$@"', "_", *names], cwd=ROOT,
                              capture_output=True, timeout=5,
                              encoding="utf-8", errors="replace")
        if proc.returncode != 0:
            print(f"nul cleanup: removing {listed} failed: {proc.stderr.strip()}")
    except Exception as exc:
        print(f"nul cleanup: could not remove {listed}: {exc}")


def pipeline_resume() -> str:
    """Prints the resume summary for the model and returns the sentence for the
    human about a blocked run ("" when there is none)."""
    try:
        sys.path.insert(0, str(TOOLS_DIR / "pipeline"))
        import state
        conn = state.connect()
        try:
            text = state._resume_text(conn)
            # Its own try: a failure computing the human sentence must not
            # swallow the resume text the model needs.
            try:
                notice = state.blocked_notice(conn)
            except Exception:
                notice = ""
        finally:
            conn.close()
        if text:
            print(text)
        return notice
    except Exception:
        return ""


def codegraph_sync() -> None:
    try:
        import shutil
        exe = shutil.which("codegraph")  # resolves .cmd/.exe shims on Windows
        if not exe:
            raise FileNotFoundError("codegraph")
        proc = subprocess.run(
            [exe, "sync", str(ROOT)],
            capture_output=True, text=True, timeout=45,
            encoding="utf-8", errors="replace",
        )
        if proc.returncode == 0:
            line = (proc.stdout or "").strip().splitlines()
            print(f"codegraph: {line[-1] if line else 'synced'}")
        else:
            print("codegraph: sync failed - run 'codegraph status' to inspect; "
                  "falling back to Grep/Glob per rules/code-retrieval.md")
    except FileNotFoundError:
        # CLI not installed on this machine - one line, not an error.
        print("codegraph: CLI not installed - code retrieval falls back to "
              "Grep/Glob (see rules/code-retrieval.md, onboarding prerequisites)")
    except Exception:
        pass


def codebase_memory_check() -> None:
    """Step 3.5: module-map drift detection (tools/memory/codebase_sync).
    Quiet when fresh; prints changed paths + update instruction on drift."""
    try:
        sys.path.insert(0, str(TOOLS_DIR / "memory"))
        import codebase_sync
        codebase_sync.check()
    except Exception:
        pass


def pipeline_mode() -> None:
    """Announce every dial that is not at its default (mode, approvals, swarm) so
    a forgotten switch never stays silent, and, with the swarm on, point at the
    resume note of each in-flight umbrella task."""
    sys.path.insert(0, str(TOOLS_DIR / "pipeline"))
    # One try per dial: an ImportError in one module must not silence the others.
    try:
        import mode

        current = mode.read()
        # Compared against the project's own default flow, not a hardcoded
        # `build`: a workspace whose first declared pipeline is something else
        # would otherwise be told it is in a non-default mode on every start.
        if current != mode.default():
            print(f"pipeline mode: {current} - {mode.describe(current)}. "
                  f"Switch back with: /pipeline-{mode.default()}")
    except Exception:
        pass
    try:
        import approvals

        level = approvals.read()
        if level == approvals.PERSISTENT:
            print(f"pipeline approvals: {level} - {approvals.DESCRIPTIONS[level]}. "
                  f"The User switches the level back; you cannot.")
        elif level != approvals.MANUAL:
            print(f"pipeline approvals: {level} - {approvals.DESCRIPTIONS[level]}. "
                  f"Switch back with: /pipeline-build {approvals.MANUAL} (also sets mode build)")
    except Exception:
        pass
    try:
        import swarm

        flag = swarm.read()
        if flag != swarm.OFF:
            print(f"pipeline swarm: {flag} - {swarm.DESCRIPTIONS[flag]}. "
                  "Switch back with: /pipeline-build noswarm (also sets mode build)")
            swarm_resume_notes()
    except Exception:
        pass


def swarm_resume_notes() -> None:
    """With the swarm on, the path of `.agentry/tasks/swarm/<task>/resume.md` for
    every run still in flight whose note exists: that note is how a swarm
    survives a restart, and the session must be told it is there."""
    import state

    conn = state.connect()
    try:
        live = [r["task"] for r in state.all_runs(conn) if r["stage"] != "done"]
    finally:
        conn.close()
    for task in live:
        note = ROOT / ".agentry" / "tasks" / "swarm" / task / "resume.md"
        if note.is_file():
            print(f"swarm resume note for {task}: .agentry/tasks/swarm/{task}/resume.md "
                  f"- read it before relaunching or briefing any agent")


def main() -> int:
    paths.utf8_stdout()
    buf = io.StringIO()
    notice = ""
    NOTICES.clear()
    try:
        with contextlib.redirect_stdout(buf):
            export_roots()
            try:
                status_line_setup(ROOT, TOOLS_DIR)
            except Exception as exc:
                say(f"status line: setup failed ({type(exc).__name__}: {' '.join(str(exc).split())})")
            cleanup_nul()
            pipeline_mode()
            notice = pipeline_resume()
            codegraph_sync()
            codebase_memory_check()
    finally:
        # In a finally so a step that escapes its own handler still lets the
        # lines printed before it reach the session, as they did unbuffered.
        text = buf.getvalue()
        shown = "\n".join([*NOTICES, notice] if notice else NOTICES)
        if shown:
            print(json.dumps({
                "hookSpecificOutput": {"hookEventName": "SessionStart",
                                       "additionalContext": text.rstrip("\n")},
                "systemMessage": shown,
            }))
        elif text:
            print(text, end="")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:
        raise SystemExit(0)
