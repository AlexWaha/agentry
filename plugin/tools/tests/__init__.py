"""Test package for the harness tools.

The suite must measure the code, not the environment of whoever ran it. The
variables a session exports are cleared or pinned here, at the single import root
every test module under `unittest discover` passes through, rather than in one
module's fixture: the next module to read one would have inherited the same bug.

CLAUDE_PROJECT_DIR is one of them. The tools read the project root from that
variable and from nothing else (tools/paths.py: no walk up from the cwd, which would
find the tracked `.agentry/` template of src/ and of every src-wt/<task>/ tree). A
session Bash tool has it exported by session_start.py, pointing at the LIVE
workspace, so a suite that inherited it would read and write the live run state. It is
therefore SET here, unconditionally, to the checkout that holds these tests
(plugin/tools/tests -> the repository root, the directory the old `__file__`-derived
root named), before any tool module is imported. A test that needs another root
patches state.ROOT or hands a child process its own CLAUDE_PROJECT_DIR.

CLAUDE_ENV_FILE is cleared at the same root. A live session exports the path of
its own env file, and session_start.export_roots() APPENDS to it, so a test that
ran the hook (in process or as a child) wrote into the host session's env file -
and the policy test in test_zz_tmp_policy.py read that write as a creation
outside the project and failed every gate run made from such a session. Tests
that exercise export_roots patch their own sandboxed file in with patch.dict.
"""

import os
from pathlib import Path

os.environ.pop("CLAUDE_ENV_FILE", None)
os.environ["CLAUDE_PROJECT_DIR"] = str(Path(__file__).resolve().parents[3])
