"""scripts/run_suite.py (task-0157): the parallel test gate that replaces `unittest discover`.

Every case copies the script into a throwaway repository next to a few fake test modules and runs it as a
real child process (the script finds its repository from its own location), so the process boundary, the
timeout kill and the exit status are exercised for real and nothing here touches the real suite.
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import tmproot  # noqa: E402

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "run_suite.py"
TOOLS_DIR = TESTS_DIR.parent

MARK = '''
import time
import unittest
from pathlib import Path

MARKS = Path(__file__).resolve().parents[3] / "marks"


class Marks(unittest.TestCase):
    def test_marks(self):
        MARKS.mkdir(exist_ok=True)
        (MARKS / "{name}").write_text("done", encoding="utf-8")
        time.sleep(0.5)
'''

SKIPPING = '''
import unittest


class Skipping(unittest.TestCase):
    def test_runs(self):
        pass

    @unittest.skip("on purpose")
    def test_skipped(self):
        pass
'''

FAILING = '''
import unittest


class Failing(unittest.TestCase):
    def test_fails(self):
        self.fail("this is the failure message")
'''

HANGING = '''
import time
import unittest


class Hanging(unittest.TestCase):
    def test_hangs(self):
        time.sleep(120)
'''

BROKEN_IMPORT = '''
import a_module_that_does_not_exist_anywhere  # noqa: F401
'''

# Starts a grandchild that appends to a file every 0.2 s, then hangs: after the runner kills the module
# the file must stop growing, which proves the whole process tree was killed and not just the module.
GRANDPARENT = '''
import subprocess
import sys
import time
import unittest
from pathlib import Path

BEAT = Path(__file__).resolve().parents[3] / "beat.txt"
CHILD = ("import time, sys\\n"
         "while True:\\n"
         "    open(sys.argv[1], 'a').write('x')\\n"
         "    time.sleep(0.2)\\n")


class Grandparent(unittest.TestCase):
    def test_hangs_with_a_child(self):
        subprocess.Popen([sys.executable, "-c", CHILD, str(BEAT)])
        time.sleep(120)
'''

# Passes, and leaves a file in its process's run directory. The runner's bootstrap has imported the
# real tmproot, which reports the leftover at exit under its own LEAK_MARK.
LEAKING = '''
import unittest

import tmproot


class Leaking(unittest.TestCase):
    def test_passes_and_leaves_a_file_behind(self):
        (tmproot.RUN_ROOT / "stray.txt").write_text("x", encoding="utf-8")
'''

# A green module whose output has lines that look like a verdict and like a summary of its own.
CHATTY = '''
import unittest


class Chatty(unittest.TestCase):
    def test_prints_misleading_lines(self):
        print("FAILED (failures=3)")
        print("Ran 40 tests in 0.1s")
        print()
        print("FAILED (errors=1)")
        print("OK but not really")
'''

LAST = '''
import unittest
from pathlib import Path

MARKS = Path(__file__).resolve().parents[3] / "marks"


class Last(unittest.TestCase):
    def test_every_other_module_has_finished(self):
        self.assertEqual(["one", "two"], sorted(p.name for p in MARKS.iterdir()))
'''


class RunSuiteTest(unittest.TestCase):
    def setUp(self):
        self.repo = tmproot.sandbox(self, "run_suite_")
        (self.repo / "scripts").mkdir()
        shutil.copy(SCRIPT, self.repo / "scripts" / "run_suite.py")
        self.tests = self.repo / "plugin" / "tools" / "tests"
        self.tests.mkdir(parents=True)
        (self.tests / "__init__.py").write_text("", encoding="utf-8")
        # The runner imports tests/tmproot.py in every child and reads its LEAK_MARK, so the sandbox
        # carries the real one; it resolves its project root, and so its tmp/, from its own location.
        shutil.copy(TESTS_DIR / "tmproot.py", self.tests / "tmproot.py")

    @staticmethod
    def load_script():
        spec = importlib.util.spec_from_file_location("run_suite_under_test", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def module(self, name: str, body: str) -> None:
        (self.tests / f"{name}.py").write_text(body, encoding="utf-8")

    def run_suite(self, *argv: str) -> tuple[int, str, float]:
        started = time.monotonic()
        done = subprocess.run([sys.executable, "scripts/run_suite.py", *argv], cwd=self.repo,
                              capture_output=True, text=True, timeout=120)
        return done.returncode, done.stdout + done.stderr, time.monotonic() - started

    def test_green_modules_add_up_in_unittest_style_and_exit_zero(self):
        self.module("test_skipping", SKIPPING)
        self.module("test_marks_one", MARK.format(name="one"))
        code, out, _ = self.run_suite("--workers", "2")
        self.assertEqual(0, code, out)
        self.assertIn("Ran 3 tests in ", out)
        self.assertIn("(2 modules, 2 workers)", out)
        self.assertTrue(out.rstrip().endswith("OK (skipped=1)"), out)

    def test_a_failing_module_fails_the_run_and_its_output_is_printed_in_full(self):
        self.module("test_skipping", SKIPPING)
        self.module("test_failing", FAILING)
        code, out, _ = self.run_suite()
        self.assertEqual(1, code, out)
        self.assertIn("FAILED   test_failing", out)
        self.assertIn("this is the failure message", out)
        self.assertIn("Ran 3 tests in ", out)
        self.assertIn("FAILED (failed=test_failing, skipped=1)", out)

    def test_the_last_module_runs_after_every_other_one_has_finished(self):
        self.module("test_marks_one", MARK.format(name="one"))
        self.module("test_marks_two", MARK.format(name="two"))
        self.module("test_zz_tmp_policy", LAST)
        code, out, _ = self.run_suite("--workers", "3")
        self.assertEqual(0, code, out)
        self.assertEqual("test_zz_tmp_policy", [line.split()[1] for line in out.splitlines()
                                                if line.startswith("OK ")][-1])

    def test_a_module_that_hangs_is_killed_named_and_shows_where_it_was_stuck(self):
        self.module("test_hanging", HANGING)
        self.module("test_skipping", SKIPPING)
        code, out, seconds = self.run_suite("--timeout", "5")
        self.assertEqual(1, code, out)
        self.assertLess(seconds, 60, "the run waited for the hung module instead of killing it")
        self.assertIn("TIMEOUT  test_hanging", out)
        self.assertIn("TIMEOUT: test_hanging", out)
        self.assertIn("test_hangs", out)  # the faulthandler stack names the test it was stuck in
        self.assertIn("FAILED (timeout=test_hanging", out)
        self.assertIn("OK       test_skipping", out)  # the others still ran

    def test_a_module_that_cannot_be_imported_fails_the_run(self):
        self.module("test_skipping", SKIPPING)
        self.module("test_broken", BROKEN_IMPORT)
        code, out, _ = self.run_suite()
        self.assertEqual(1, code, out)
        self.assertIn("FAILED   test_broken", out)
        self.assertIn("a_module_that_does_not_exist_anywhere", out)
        self.assertIn("FAILED (failed=test_broken, skipped=1)", out)

    def test_a_timeout_kills_the_children_of_the_module_too(self):
        self.module("test_grandparent", GRANDPARENT)
        code, out, _ = self.run_suite("--timeout", "5")
        self.assertEqual(1, code, out)
        self.assertIn("TIMEOUT  test_grandparent", out)
        beat = self.repo / "beat.txt"
        self.assertTrue(beat.is_file(), "the grandchild never started")
        size = beat.stat().st_size
        time.sleep(1.0)
        self.assertEqual(size, beat.stat().st_size, "the grandchild outlived its module and is still running")

    def test_a_module_that_reports_a_temp_leak_fails_the_run_although_its_tests_pass(self):
        self.module("test_skipping", SKIPPING)
        self.module("test_leaking", LEAKING)
        code, out, _ = self.run_suite()
        self.assertEqual(1, code, out)
        self.assertIn("LEAK     test_leaking", out)
        self.assertIn("stray.txt", out)  # what tmproot reported is in the module's printed log
        self.assertIn("FAILED (leak=test_leaking", out)
        self.assertIn("OK       test_skipping", out)

    def test_the_leak_line_the_runner_looks_for_is_the_one_tmproot_prints(self):
        self.assertTrue(self.load_script().LEAK.match(tmproot.LEAK_MARK + " left in x"))

    def test_a_green_line_that_merely_starts_with_ok_or_failed_does_not_change_the_verdict(self):
        self.module("test_chatty", CHATTY)
        code, out, _ = self.run_suite()
        self.assertEqual(0, code, out)
        self.assertIn("Ran 1 tests in ", out)

    def test_a_tests_directory_with_no_modules_is_a_usage_error_not_a_pass(self):
        code, out, _ = self.run_suite()
        self.assertEqual(2, code, out)
        self.assertIn("no test_*.py module under", out)

    def test_a_module_name_that_does_not_exist_is_a_usage_error(self):
        self.module("test_skipping", SKIPPING)
        code, out, _ = self.run_suite("test_nope")
        self.assertEqual(2, code, out)
        self.assertIn("no such test module: test_nope", out)

    def test_named_modules_run_alone(self):
        self.module("test_skipping", SKIPPING)
        self.module("test_failing", FAILING)
        code, out, _ = self.run_suite("test_skipping")
        self.assertEqual(0, code, out)
        self.assertIn("Ran 2 tests in ", out)

    def test_the_suite_it_runs_is_exactly_the_set_discover_would_load(self):
        # discover (pattern test*.py, recursing into packages) would load every file this finds; a
        # test file anywhere else under plugin/tools, or named without the underscore, would be
        # silently dropped by the runner.
        script = self.load_script()
        on_disk = {path.relative_to(TOOLS_DIR).as_posix() for path in TOOLS_DIR.rglob("test*.py")
                   if "__pycache__" not in path.parts}
        run = {f"tests/{name}.py" for name in script.modules()}
        self.assertEqual(on_disk, run)
        self.assertIn(script.LAST, set(script.modules()))
        self.assertTrue((TESTS_DIR / "__init__.py").is_file(), "discover loads the package, not bare files")


if __name__ == "__main__":
    unittest.main()
