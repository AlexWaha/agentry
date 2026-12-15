"""Where the test suite is allowed to write: inside the project, nowhere else.

The problem this exists for: a `tempfile` call with no `dir=` creates the
throwaway git repositories and the supervisor's lock sandboxes under the HOST
temp directory (`C:\\Users\\<user>\\AppData\\Local\\Temp` on Windows), where
`supervisor*.lock` files and leftover directories pile up across sessions.

Why that is worse than untidy. Every check this project runs looks INSIDE the
project: the dash scan, the `nul`/`NUL` sweep, `git status`, the gitignore
audit, every "the tree is clean" assertion. An artifact written outside the
project cannot be reported by any of them, so the leak would be invisible
rather than known and tolerated.

Five layers, so the next test cannot get this wrong by copying an older one:

1. `TMP_ROOT` below is the ONE place the location is decided. Tests ask for a
   sandbox with `sandbox(self, prefix)` and never name a path themselves.
2. A process-wide redirect: `tempfile.tempdir` and the `TMPDIR`/`TEMP`/`TMP`
   environment variables all point at `RUN_ROOT`, so a call that forgets `dir=`
   still lands inside the project, and so does every child process the suite
   spawns.
3. An audit hook records every directory and every file this process creates
   outside the project, into `ESCAPES`. This is the only layer that observes
   rather than prescribes, and the only one that catches a leak the moment it starts.
4. `test_zz_tmp_policy.py` asserts the invariants for its own process: `ESCAPES`
   is empty, the run directory is empty when the process ends, nothing
   distinctive appeared in the host temp directory, and no test file touches
   `tempfile` at all.
5. At exit every process that imported this module prints `LEAK_MARK` and what it
   leaked when its run directory is not empty or `ESCAPES` is not. The parallel
   runner (scripts/run_suite.py, one process per test module) reads that line and
   fails the module, which is how layer 4's checks cover every module and not only
   the one that holds them.

Importing this module is what arms layer 2, so every test module that needs a
temporary path imports it - and after layer 3 that is every test module which
uses one.
"""

from __future__ import annotations

import atexit
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# plugin/tools/tests/tmproot.py -> the project root.
PROJECT_ROOT = Path(__file__).resolve().parents[3]

# The one decision. `tmp/` at the project root: temp work belongs in a tmp
# directory inside the project and should never leave it. Gitignored as `/tmp/`.
TMP_ROOT = PROJECT_ROOT / "tmp"

# Captured BEFORE the redirect below, so the policy test has the real host temp
# directory to check and can tell a leak from a redirect. The snapshot is what
# was there when the suite started; anything new that matches a prefix the suite
# hands out (or the stdlib's bare `tmp` default) is an escape.
HOST_TMP = Path(tempfile.gettempdir()).resolve()
HOST_TMP_AT_START = frozenset(os.listdir(HOST_TMP)) if HOST_TMP.is_dir() else frozenset()

# Every prefix sandbox() has been asked for this run, registered rather than
# hardcoded so the list cannot rot as tests are added. Seeded with the stdlib's
# own default prefix (`tmp`, what a forgotten `tempfile.mkdtemp()` produces) and
# with `supervisor`, the name of the lock file that leaked twelve times.
PREFIXES: set[str] = {"tmp", "supervisor"}

# One directory per RUNNING PROCESS under TMP_ROOT, and it is not decoration.
# A second suite running in the same workspace (the orchestrator verifying while
# an agent works) puts its own sandboxes in TMP_ROOT, and the empty-at-the-end
# assertion below would read them as this run's leak. Scoping the assertion to
# this pid keeps it strict about THIS run and blind to other runs, which is the
# only way it can be both loud and non-flaky.
RUN_ROOT = TMP_ROOT / f"run-{os.getpid()}"
RUN_ROOT.mkdir(parents=True, exist_ok=True)

# A run killed before its atexit hook leaves an empty `run-<pid>` behind. It is
# NOT swept at import: a sweep would need a "the directory is missing, call it
# empty" escape hatch in the empty-at-the-end assertion, and an escape hatch in
# the strongest guard here is worth more than a tidy directory. A leftover
# `run-*` is evidence that a run died, which is exactly what should stay
# visible. _drop_run_root below removes this run's own.

# Layer 2. `tempfile.tempdir` covers this process; the environment variables
# cover the git and python children the suite spawns.
tempfile.tempdir = str(RUN_ROOT)
for _var in ("TMPDIR", "TEMP", "TMP"):
    os.environ[_var] = str(RUN_ROOT)

# One consequence of moving in, and it is load-bearing. Two tests in
# test_pretool_gate_git.py need a directory that is NOT inside any git
# repository (repo_bootstrap must fall through a non-repo candidate rather than
# read it as an unborn HEAD). Inside the project every directory is inside THIS
# repository, so `git -C <sandbox> rev-parse` would walk up and find it. A
# ceiling at TMP_ROOT gets the right answer from git itself instead of faking
# it: discovery stops here, so a sandbox with no `.git` of its own is
# genuinely not a repository, while a sandbox that ran `git init` still is.
# Commands run against the project root are unaffected - TMP_ROOT is not above
# it.
os.environ["GIT_CEILING_DIRECTORIES"] = str(TMP_ROOT)

# Same family of leak, different victim: advance.py parking at the commit
# checkpoint queues "/diff" into the console input buffer (diff_checkpoint.py),
# and a test that drives it there would type into the real prompt of whoever
# ran the suite. Every test module that reaches advance.py imports this one, and
# the variable also covers the children the suite spawns. test_diff_checkpoint.py
# lifts it for itself and mocks kernel32 instead.
os.environ["AGENTRY_NO_CONSOLE_INJECT"] = "1"

# How long to keep trying to delete a sandbox. Windows releases a file handle a
# moment after the process holding it dies, and the suite kills real children.
_DELETE_ATTEMPTS = 12
_DELETE_PAUSE = 0.25

# How long to keep trying to rename the template into place (see _rename_with_retry).
_RENAME_ATTEMPTS = 3
_RENAME_PAUSE = 0.25


def _clear_readonly(func, path, exc) -> None:
    """rmtree's error hook: git writes its object files read-only, which makes a
    plain delete fail on Windows. Clear the bit and retry the one operation."""
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        raise exc from None


def rmtree(path) -> None:
    """Delete a sandbox for real, and say so loudly when it cannot be deleted.

    A failure raises instead of being ignored (`ignore_errors=True` would hide a
    directory kept alive by a detached child holding an inherited log handle),
    so a cleanup that does not clean up fails the test.
    """
    target = Path(path)
    last: OSError | None = None
    for _ in range(_DELETE_ATTEMPTS):
        if not target.exists():
            return
        try:
            shutil.rmtree(target, onexc=_clear_readonly)
            return
        except OSError as exc:
            last = exc
            time.sleep(_DELETE_PAUSE)
    if target.exists():
        raise AssertionError(f"sandbox {target} could not be deleted: {last}")


def unlink(path) -> None:
    """Delete one file for real, retrying while Windows still holds a handle on it.

    For a file a tested command left behind in RUN_ROOT after its process tree was
    killed: the handle is released a moment after the process dies, so the first
    attempt can fail. A file that cannot be deleted raises, like rmtree()."""
    target = Path(path)
    last: OSError | None = None
    for _ in range(_DELETE_ATTEMPTS):
        try:
            target.unlink()
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            last = exc
            time.sleep(_DELETE_PAUSE)
    raise AssertionError(f"{target} could not be deleted: {last}")


def mkdtemp(prefix: str) -> Path:
    """A project-local temporary directory. Prefer sandbox() - this one has no
    cleanup attached and is for the rare caller that owns its own lifetime."""
    PREFIXES.add(prefix)
    RUN_ROOT.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=RUN_ROOT))


def sandbox(case, prefix: str) -> Path:
    """A project-local temporary directory, deleted when `case` finishes.

    `addCleanup` rather than a try/finally the next author forgets, and rather
    than tearDown, so the directory goes even when setUp itself raises halfway
    through.
    """
    path = mkdtemp(prefix)
    case.addCleanup(rmtree, path)
    return path


def inside_project(path) -> bool:
    """True when `path` is the project tree or under it. The question the policy
    test asks about every location the suite writes to.

    Defined ABOVE the audit hook on purpose: a hook that raises makes the
    audited operation itself fail, so a NameError in here would break whatever
    the suite was opening rather than report anything.
    """
    # The parent is resolved, the name is not: resolving a file that another thread is
    # creating or deleting at that very moment can return a path that is not under the
    # project at all, so a guard file created and removed by racing launchers would read as an escape.
    # A directory the suite writes into does not flicker.
    target = Path(os.path.abspath(os.fsdecode(path)))
    try:
        (target.parent.resolve() / target.name).relative_to(PROJECT_ROOT)
    except ValueError:
        return False
    return True


# Every path this process created outside the project tree, as observed rather
# than as reasoned about. See _watch() below.
ESCAPES: list[str] = []

# First words of the line a process prints at exit when it leaked; the parallel runner greps for it.
LEAK_MARK = "TMPROOT-LEAK:"

# The audit events that create something on disk, all three verified on this
# interpreter (3.12.4) rather than read off the docs:
#   os.mkdir          - every directory. Fires for Path.mkdir, os.makedirs,
#                       shutil, tempfile.mkdtemp and TemporaryDirectory.
#   open              - every file. Fires for builtin open(), Path.write_text
#                       and os.open; there is NO `os.open` event, so watching that name
#                       sees nothing while `open` fires with ('tmp/x.txt', 'w', 33665).
#   tempfile.mkstemp  - mkstemp and NamedTemporaryFile. Does NOT fire for
#                       mkdtemp.
# `open` also fires on every read in the suite, so the O_CREAT filter in _watch
# drops those before any path work; the cost of the whole hook is inside
# the run-to-run noise.
_WATCHED = frozenset({"os.mkdir", "open", "tempfile.mkstemp"})


def _watch(event: str, args) -> None:
    """Record any creation outside the project tree.

    This is the observational half of the policy. The constants and the static
    grep say where artifacts SHOULD go; this says where they actually went, and
    it is the only check that catches a leak as it happens. An audit hook cannot
    be uninstalled, which is fine - it is only ever armed by importing a test module.
    """
    if event not in _WATCHED or not args:
        return
    if event == "open":
        flags = args[2] if len(args) > 2 else 0
        if not isinstance(flags, int) or not flags & os.O_CREAT:
            return
    target = args[0]
    if not isinstance(target, (str, bytes, os.PathLike)):
        return
    try:
        if not inside_project(target):
            ESCAPES.append(f"{event}: {os.fsdecode(target)}")
    except (OSError, ValueError):
        pass


sys.addaudithook(_watch)


# Process-wide fixtures built once and copied per test: a template git repository costs
# six git spawns to build and a directory copy to use, where building it in every setUp would cost the six
# spawns thousands of times. It lives BESIDE the run directory, not in it, because the policy test
# asserts the run directory is empty when the suite ends; the atexit hook below removes it.
SHARED_ROOT = TMP_ROOT / f"shared-{os.getpid()}"
# A pid can be reused by a later run after this one was killed before its atexit hook; start clean.
if SHARED_ROOT.exists():
    shutil.rmtree(SHARED_ROOT, onexc=_clear_readonly)


def template_copy(name: str, build, dest) -> None:
    """Copy the once-per-process template `name` into `dest`, building it first with
    `build(path)` the first time. `dest` may exist already (a sandbox does).

    Only for a template that holds no absolute path. A plain git repository qualifies (its
    `.git` stores none, so the copy is a working repository wherever it lands); a repository
    that has had `git worktree add` run on it does not (`.git/worktrees/*/gitdir` is absolute).
    The template is built beside its final name and renamed into place, so a build that dies
    halfway never leaves a half-built template that the next test would copy."""
    source = SHARED_ROOT / name
    if not source.exists():
        part = SHARED_ROOT / (name + ".part")
        if part.exists():
            shutil.rmtree(part, onexc=_clear_readonly)
        part.mkdir(parents=True)
        build(part)
        _rename_with_retry(part, source)
    shutil.copytree(source, dest, dirs_exist_ok=True)


def _rename_with_retry(src: Path, dst: Path) -> None:
    """A directory rename can fail on Windows while an antivirus scanner or the indexer still
    holds a handle on something git just wrote there; try a few times before giving up."""
    for attempt in range(_RENAME_ATTEMPTS):
        try:
            src.rename(dst)
            return
        except OSError:
            if attempt == _RENAME_ATTEMPTS - 1:
                raise
            time.sleep(_RENAME_PAUSE)


def git_template(path, files: dict[str, str], user: tuple[str, str], commit: str | None = None) -> None:
    """The build function behind the git fixtures: `git init` on `main`, a configured
    user, `files` written, and one commit named `commit` when it is given."""
    root = Path(path)
    steps = [["init", "-q", "-b", "main"], ["config", "user.email", user[0]],
             ["config", "user.name", user[1]]]
    for rel, text in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    if commit is not None:
        steps += [["add", "-A"], ["commit", "-q", "-m", commit]]
    for args in steps:
        subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True)


@atexit.register
def _drop_shared_root() -> None:
    if SHARED_ROOT.exists():
        rmtree(SHARED_ROOT)


@atexit.register
def _drop_run_root() -> None:
    """Take the per-run directory itself away when the run ends, so a green run
    leaves TMP_ROOT as it found it. Only when it is empty: a run that leaked has
    already failed the assertion in test_zz_tmp_policy.py, and the evidence is
    worth more than the tidiness.

    Also reports the leak. test_zz_tmp_policy.py asserts the same two things, but only for the
    process it runs in; with one process per test module (the parallel runner) it
    cannot see another module's leak, so every process says its own on stderr, under LEAK_MARK,
    where the runner reads it and fails the module."""
    leftovers = sorted(p.name for p in RUN_ROOT.iterdir()) if RUN_ROOT.is_dir() else []
    if leftovers or ESCAPES:
        print(f"{LEAK_MARK} left in {RUN_ROOT}: {leftovers[:20]}; "
              f"{len(ESCAPES)} creations outside the project: {ESCAPES[:5]}", file=sys.stderr)
    try:
        RUN_ROOT.rmdir()
    except OSError:
        pass
