#!/usr/bin/env python3
"""How much the pipeline may decide without asking.

Separate axis from the mode: the mode picks WHICH stages run, this picks how
many of their checkpoints the User still has to answer. Two dials rather than one
matrix, because at three in the morning a matrix is unreadable.

Levels, each a superset of the one before except that `persistent` never grants
the push (default grants, what passes WITHOUT asking the User):

  manual    ask at every checkpoint. Which task to take, the commit, the push.
            The default, and the right setting while someone is at the keyboard.
  assisted  commit without asking. The User starts each task, and the conveyor
            stops after the current one. `take` is not granted here: taking
            the next task is the one thing that tells `auto` apart from
            `assisted`.
  auto      the same, plus taking the next ready backlog task on its own once
            the current one is done (the Stop hook's pickup reads `take`), plus
            the push of the WORK branch. For a night run.
  persistent
            for a run nobody is watching. It grants what `auto` grants, minus
            the push in every case, and changes how the harness behaves around
            the User: the main-thread gate refuses `AskUserQuestion` and says to
            take the recommended option and record it in the decision journal;
            approve.py refuses every decision that is the User's (plan, push,
            trunk push, abandon, resume) and allows a reject only after a
            recorded review round, at most REVIEW_ROUND_CAP per task; and the
            Stop hook takes the next ready task past a run parked on the User
            and ends with a summary.

What is withheld from every level, whatever the table above says:

  - everything listed in pipeline.json `approvals_never_granted`, read by
    never_granted(). This project lists `push` and `trunk_push`, so `auto` here
    stops at the push exactly as it always did: the User asked for that decision
    to stay theirs, every time, at every level (rules/git-workflow.md, "Push is
    never automatic"). A push is the moment work leaves the machine. A config
    that omits the list, or cannot be read, withholds both too (fail-safe).
  - `trunk_push` and `plan`, always, configured or not (ALWAYS_WITHHELD). The
    trunk push publishes the trunk and is recorded per push by the User in chat
    (approve.py --trunk-push), and a plan is the User's signature: every task
    below an approved plan inherits its mistakes.
  - the merge into the main branch. No level grants it; who performs it follows
    `workflow.mode`. In `pr` mode the agent stops at a pushed branch; the User
    opens and merges the PR in the web UI. In `solo` mode the pipeline merges
    locally once the commit is approved; the approved commit permits that
    merge, not the level. At `assisted` and `auto` the level sets the commit
    approval that permits the solo local merge (rules/git-workflow.md,
    "Workflow modes").
  - moving a task to done. That follows the merge above and is confirmed by git,
    not by an approval: the human's merge in `pr` mode, the local merge in `solo`.
  - approving a plan, which is what lets the breakdown into tasks begin.
  - answering the questions raised while planning. That information exists only
    in the User's head.

Because of these, an overnight run is bounded by the dependency chain:
independent tasks run all night, a chain of dependent ones advances by exactly
one, since the next task needs its predecessor in the main branch.

A per-stage `auto_approve` list in pipeline.json is layered on top and wins for
every checkpoint EXCEPT the withheld ones - listing `push` there does nothing
while `approvals_never_granted` lists it, by design.

Fail-open: anything unreadable resolves to `manual`, the strictest level. A
broken file can never hand the agent more authority than it had.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import state

ROOT = state.ROOT
# Suffixed per lane from the single accessor in state.py - see state.LANE. One
# conveyor per lane means one approval level per lane: a planning session set to
# `auto` must not hand the building session its commit approvals.
APPROVALS_PATH = ROOT / ".agentry" / "state" / f"approvals{state.LANE_SUFFIX}"

MANUAL = "manual"
ASSISTED = "assisted"
AUTO = "auto"
PERSISTENT = "persistent"
LEVELS = (MANUAL, ASSISTED, AUTO, PERSISTENT)

# The decision journal: one append-only markdown file shared by every lane, written
# by `approve.py --decide` and read by the User in the morning.
JOURNAL_PATH = ROOT / ".agentry" / "state" / "decision-journal.md"

# Review rounds the orchestrator may send a task back for, per task, at `persistent`.
REVIEW_ROUND_CAP = 2
# Nothing is appended to the decision journal once it is this large.
JOURNAL_MAX_BYTES = 1024 * 1024

# Checkpoint names, matching the awaiting_human values and stage semantics.
TAKE = "take"              # move a task out of the queue into work
COMMIT = "commit"
PUSH = "push"
PLAN = "plan"              # the User signs off a plan (plan flow, stage `approval`)
TRUNK_PUSH = "trunk_push"   # solo mode: publish the trunk itself, once

GRANTS = {
    MANUAL: frozenset(),
    ASSISTED: frozenset({COMMIT}),
    AUTO: frozenset({TAKE, COMMIT, PUSH}),
    # No PUSH, whatever pipeline.json says: see never_granted().
    PERSISTENT: frozenset({TAKE, COMMIT}),
}

# Withheld from every level and every per-stage auto_approve list, in code, so
# configuration can only add to it. TRUNK_PUSH is the one step that publishes
# the trunk, so it is recorded per push by the User in chat (approve.py
# --trunk-push), never handed over wholesale by a level. PLAN is the User's
# signature on a plan: closer to a push than to a commit, because every task
# below an approved plan inherits its mistakes.
ALWAYS_WITHHELD = frozenset({TRUNK_PUSH, PLAN})

# What a config that names no usable list withholds. The push was in GRANTS[AUTO]
# once while git-workflow.md forbade it - the rule was written and not enforced,
# so the orchestrator followed the permissive document. A missing or unreadable
# list therefore resolves to the strict answer, never to "grant everything".
DEFAULT_NEVER_GRANTED = frozenset({PUSH, TRUNK_PUSH})

# The only names `approvals_never_granted` may carry.
CHECKPOINTS = frozenset({TAKE, COMMIT, PUSH, PLAN, TRUNK_PUSH})

# Which run.db column records each checkpoint's approval. One table for every
# reader: advance.py parks on it, approve.py writes it.
APPROVAL_FIELD = {COMMIT: "commit_approved", PUSH: "push_approved", PLAN: "plan_approved"}

DESCRIPTIONS = {
    MANUAL: "ask at every checkpoint: which task, the commit, the push",
    ASSISTED: "commit unasked, but you start each task and the next one waits for you. "
              "The push is never granted",
    AUTO: "commit unasked and take the next ready task on its own. The push of the work "
          "branch is granted only where pipeline.json approvals_never_granted omits it",
    PERSISTENT: "unattended: the auto grants, never the push, no questions (the recommended "
                "option is taken and journaled), and everything that is the User's is parked",
}


def never_granted() -> frozenset:
    """Checkpoints this project never grants at any level: ALWAYS_WITHHELD plus
    pipeline.json `approvals_never_granted`. Stricter only, never looser.

    Fail-SAFE: a missing key, a value that is not a list, a list with an entry that
    is not exactly one checkpoint name (a typo, `"push,trunk_push"`, null, a nested
    list), or a config that cannot be read all fall back to DEFAULT_NEVER_GRANTED
    (state.load_pipeline() returns {} for an unreadable file). A broken config therefore never hands the agent
    more authority than the shipped one. Only an explicit list changes the
    answer, and an explicit empty list is the one way to let `auto` push the work
    branch."""
    unattended = frozenset({PUSH}) if persistent() else frozenset()
    configured = state.load_pipeline().get("approvals_never_granted")
    if not isinstance(configured, list) or not all(
            isinstance(c, str) and c in CHECKPOINTS for c in configured):
        return ALWAYS_WITHHELD | DEFAULT_NEVER_GRANTED | unattended
    return ALWAYS_WITHHELD | frozenset(configured) | unattended


def read() -> str:
    try:
        value = APPROVALS_PATH.read_text(encoding="utf-8").strip().lower()
    except OSError:
        return MANUAL
    return value if value in LEVELS else MANUAL


def persistent() -> bool:
    """True at the `persistent` level. The one predicate the gates, approve.py and
    the Stop hook ask, so none of them compares level strings."""
    return read() == PERSISTENT


# Wait before the one retry of a replace a reader blocked.
REPLACE_RETRY_SECONDS = 0.1

JOURNAL_HEADER = "# Decision journal\n\n"
SESSION_END_HEADING = "## Session end"


def journal_full() -> bool:
    """True when the decision journal has reached JOURNAL_MAX_BYTES."""
    try:
        return JOURNAL_PATH.stat().st_size >= JOURNAL_MAX_BYTES
    except OSError:
        return False


def journal_append(text: str) -> bool:
    """Append one block to the decision journal, creating it with its header. One
    write per block, so two writers never interleave inside an entry. False, and
    nothing written, once the journal is full."""
    if journal_full():
        return False
    JOURNAL_PATH.parent.mkdir(parents=True, exist_ok=True)
    fresh = not JOURNAL_PATH.is_file() or JOURNAL_PATH.stat().st_size == 0
    with open(JOURNAL_PATH, "a", encoding="utf-8", newline="\n") as handle:
        handle.write((JOURNAL_HEADER if fresh else "") + text.rstrip("\n") + "\n\n")
    return True


def journal_entries() -> int:
    """How many decisions the journal holds (session-end blocks are not decisions).
    0 when it is absent or unreadable."""
    try:
        lines = JOURNAL_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
    except (OSError, ValueError):
        return 0
    return sum(1 for line in lines
               if line.startswith("## ") and not line.startswith(SESSION_END_HEADING))


def write(level: str) -> None:
    """Record the level. Written to a temp file beside it and moved into place, so a
    reader never sees a half-written level."""
    APPROVALS_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp = APPROVALS_PATH.with_name(f"{APPROVALS_PATH.name}.tmp-{os.getpid()}")
    try:
        temp.write_text(level + "\n", encoding="utf-8")
        try:
            os.replace(temp, APPROVALS_PATH)
        except OSError:
            # Windows refuses the replace while a reader holds the file open.
            time.sleep(REPLACE_RETRY_SECONDS)
            os.replace(temp, APPROVALS_PATH)
    finally:
        temp.unlink(missing_ok=True)


def user_command(level: str) -> str:
    """The command the User types in their own terminal to set `level`. It names this
    script by its absolute path: `$AGENTRY_ROOT` is exported for the harness's tool calls
    and may be unset in the User's shell."""
    return f'python "{Path(__file__).resolve().as_posix()}" {level}'


def granted(checkpoint: str, stage_auto: list | None = None) -> bool:
    """Whether this checkpoint may pass without the User.

    `stage_auto` is the stage's own `auto_approve` list from pipeline.json; it
    is layered on top of the level, so a single checkpoint can be automated
    without raising the dial for everything else. never_granted() wins over both."""
    if checkpoint in never_granted():
        return False
    if stage_auto and checkpoint in {str(c).lower() for c in stage_auto}:
        return True
    return checkpoint in GRANTS[read()]


def _main() -> int:
    args = [a for a in sys.argv[1:] if a.strip()]

    if not args or args[0] in ("--show", "show"):
        level = read()
        print(f"{level}: {DESCRIPTIONS[level]}")
        return 0

    requested = args[0].lstrip("-").lower()
    if requested not in LEVELS:
        print(f"unknown level '{requested}'. Use one of: {', '.join(LEVELS)}")
        return 1

    previous = read()
    write(requested)
    print(f"{previous} -> {requested}: {DESCRIPTIONS[requested]} (wrote {APPROVALS_PATH})")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
