#!/usr/bin/env python3
"""Run the plugin/tools unittest suite one module per process, several at a time.

    python scripts/run_suite.py [--workers N] [--timeout SECONDS] [module ...]

Replaces `python -m unittest discover -s plugin/tools` as the test gate. The suite is over a
hundred modules and thousands of real git and process spawns; run serially it took 13 minutes, and
the modules share nothing (tests/tmproot.py gives every process its own run-<pid> directory), so
each one runs in its own interpreter and N of them run at once.

What it guarantees:
  - every `plugin/tools/tests/test_*.py` module that discover would load runs exactly once,
    `test_zz_tmp_policy` last and alone, after every other module has finished;
  - a module that does not finish within --timeout is killed with its whole process tree and
    reported by name as TIMEOUT, with the stack of every thread it was stuck in (faulthandler
    dumps them shortly before the kill); it never hangs the run;
  - the counts of all modules are added up and printed the way unittest prints them
    ("Ran N tests", then OK or FAILED); the exit status is 0 only when every module was OK;
  - a module whose process left files in its tmp/run-<pid> directory or created something outside
    the project reports it at exit (tests/tmproot.py) and is failed as LEAK: test_zz_tmp_policy
    only inspects its own process, so this is what keeps the leak guard covering every module;
  - a module's output goes to a file under tmp/suite-<pid>/, never into a pipe: a test that leaks a
    child process would otherwise keep a pipe open and block the reader until the child exits. The
    directory is deleted after a clean run and kept, with its path printed, after a failing one.

Exit status: 0 all modules OK, 1 any failure, error or timeout, 2 bad arguments.
Standard library only; run from the repository root (the gate does).
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TOOLS = REPO / "plugin" / "tools"
TESTS = TOOLS / "tests"
LAST = "test_zz_tmp_policy"  # asserts the state of a finished run, so it runs after everything else
DEFAULT_TIMEOUT = 240.0  # the slowest module takes under a minute with 16 running; this bounds a hang
DUMP_BEFORE_KILL = 15.0
KILL_WAIT = 10.0  # how long to wait for taskkill and for the killed process to be reaped
# Upper bound on the default worker count: 24 workers save only about 10 s over 16 (about 97 s against 107 s).
MAX_DEFAULT_WORKERS = 16

# argv: seconds before the stack dump, the module, then the two directories that go on sys.path.
# faulthandler is armed first so a module that hangs leaves the stacks of all its threads in its log.
# tests/ is on the path as well as tools/ because several modules import their sibling helpers by
# bare name (`import tmproot`), which discover provided by accident through the modules loaded
# before; tmproot itself is imported here so every module's process gets the temp redirect and
# reports its leaks at exit whether or not the module imports it.
BOOTSTRAP = (
    "import faulthandler, sys; "
    "faulthandler.dump_traceback_later(float(sys.argv[1]), exit=False); "
    "sys.path[:0] = sys.argv[3:5]; "
    "import tmproot, unittest; "
    "unittest.main(module=None, argv=['unittest', sys.argv[2]])"
)

# The last thing unittest prints: "Ran N tests in Xs", a blank line, then OK or FAILED with its
# counts. Anchored on that whole shape, and the LAST one counts, so a test that prints a line
# starting with OK or a nested unittest summary of its own cannot change the verdict. The child
# runs unbuffered (-u) so that what a test prints cannot land in the log after the real summary.
SUMMARY = re.compile(r"^Ran (\d+) tests? in [^\r\n]*\r?\n\r?\n(OK|FAILED)\b([^\r\n]*)$", re.MULTILINE)
SKIPPED = re.compile(r"skipped=(\d+)")


def leak_pattern() -> re.Pattern:
    """The line tests/tmproot.py prints at exit when its process leaked, read from tmproot.py so the
    two cannot drift apart (importing tmproot here would arm its temp redirect in the runner)."""
    source = (TESTS / "tmproot.py").read_text(encoding="utf-8")
    found = re.search(r'^LEAK_MARK = "([^"]+)"', source, re.MULTILINE)
    if not found:
        raise SystemExit(f"run_suite: no LEAK_MARK = \"...\" line in {TESTS / 'tmproot.py'}")
    return re.compile("^" + re.escape(found.group(1)), re.MULTILINE)


# test_zz_tmp_policy only sees its own process, so without this a leak in any other module would
# pass the gate.
LEAK = leak_pattern()


class Result:
    def __init__(self, module: str, status: str, seconds: float, ran: int, skipped: int, log: Path):
        self.module, self.status, self.seconds = module, status, seconds
        self.ran, self.skipped, self.log = ran, skipped, log

    @property
    def ok(self) -> bool:
        return self.status == "OK"


def modules() -> list[str]:
    """Every module discover would load from plugin/tools, biggest file first so the long ones start early."""
    files = sorted(TESTS.glob("test_*.py"), key=lambda p: (-p.stat().st_size, p.name))
    return [p.stem for p in files]


def kill_tree(proc: subprocess.Popen) -> None:
    """Kill the module's process and everything it started. Never blocks for long and never raises:
    the caller reports TIMEOUT whatever happens here."""
    try:
        if os.name == "nt":
            taskkill = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")
            subprocess.run([taskkill, "/T", "/F", "/PID", str(proc.pid)], capture_output=True, check=False,
                           timeout=KILL_WAIT)
        else:
            import signal
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.kill()
        proc.wait(timeout=KILL_WAIT)
    except (OSError, subprocess.SubprocessError):
        pass


def run_module(module: str, timeout: float, logdir: Path) -> Result:
    log = logdir / f"{module}.log"
    dump_after = str(max(timeout - DUMP_BEFORE_KILL, 1.0))
    command = [sys.executable, "-u", "-c", BOOTSTRAP, dump_after, f"tests.{module}", str(TOOLS), str(TESTS)]
    started = time.monotonic()
    with open(log, "w", encoding="utf-8", errors="replace") as out:
        proc = subprocess.Popen(command, cwd=REPO, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                start_new_session=os.name != "nt")
        try:
            proc.wait(timeout=timeout)
            status = None
        except subprocess.TimeoutExpired:
            kill_tree(proc)
            status = "TIMEOUT"
    seconds = time.monotonic() - started
    text = log.read_text(encoding="utf-8", errors="replace")
    summaries = list(SUMMARY.finditer(text))
    ran, skipped, verdict = 0, 0, None
    if summaries:
        last = summaries[-1]
        ran, verdict = int(last.group(1)), last.group(2)
        skipped = sum(int(n) for n in SKIPPED.findall(last.group(3)))
    if status is None:
        status = "OK" if proc.returncode == 0 and ran > 0 and verdict == "OK" else "FAILED"
        if status == "OK" and LEAK.search(text):
            status = "LEAK"
    return Result(module, status, seconds, ran, skipped, log)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the plugin/tools test suite in parallel, one module per process.")
    parser.add_argument("modules", nargs="*", help="module names (test_x) to run instead of the whole suite")
    parser.add_argument("--workers", type=int, default=min(os.cpu_count() or 1, MAX_DEFAULT_WORKERS))
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="seconds a module may run")
    args = parser.parse_args(argv)
    if args.workers < 1 or args.timeout <= 0:
        parser.error("--workers must be at least 1 and --timeout above 0")

    known = modules()
    if not known:
        parser.error(f"no test_*.py module under {TESTS}")
    wanted = [m.removesuffix(".py") for m in args.modules] or known
    unknown = [m for m in wanted if m not in known]
    if unknown:
        parser.error("no such test module: " + ", ".join(unknown))
    first = [m for m in known if m in wanted and m != LAST]
    last = [LAST] if LAST in wanted else []

    logdir = REPO / "tmp" / f"suite-{os.getpid()}"
    logdir.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    results: list[Result] = []

    def report(result: Result) -> None:
        results.append(result)
        print(f"{result.status:<8} {result.module} ({result.ran} tests, {result.seconds:.1f}s)", flush=True)

    with ThreadPoolExecutor(args.workers) as pool:
        jobs = [pool.submit(run_module, m, args.timeout, logdir) for m in first]
        for job in as_completed(jobs):
            report(job.result())
    for module in last:
        report(run_module(module, args.timeout, logdir))

    elapsed = time.monotonic() - started
    bad = [r for r in results if not r.ok]
    ran = sum(r.ran for r in results)
    skipped = sum(r.skipped for r in results)
    for result in bad:
        print(f"\n{'=' * 70}\n{result.status}: {result.module} (log {result.log})\n{'=' * 70}")
        print(result.log.read_text(encoding="utf-8", errors="replace"))
    print("-" * 70)
    print(f"Ran {ran} tests in {elapsed:.3f}s ({len(results)} modules, {args.workers} workers)\n")
    if bad:
        print("FAILED (" + ", ".join(f"{r.status.lower()}={r.module}" for r in bad)
              + (f", skipped={skipped}" if skipped else "") + f")\nlogs kept in {logdir}")
        return 1
    print("OK" + (f" (skipped={skipped})" if skipped else ""))
    shutil.rmtree(logdir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
