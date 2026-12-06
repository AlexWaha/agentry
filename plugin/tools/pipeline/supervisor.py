#!/usr/bin/env python3
"""External supervisor - a process with its own clock, outside every session.

`stop_gate.py` is a reactive GATE: it runs inside the session's lifecycle, on
the `Stop` event, and only when the model emits a stop. Three failures are
therefore invisible to it and unfixable inside it - a model stuck in a loop
never emits a stop, a killed session never emits anything, and a hook has no
clock between triggers. This script is the other half: it runs as its own
process, polls `run.db` and the task folders on a wall clock, classifies every
in-flight run from observed facts, and acts.

It complements the Stop hook and does not duplicate it. The hook decides what
the LIVE session does next; the supervisor decides whether a session is still
there at all.

FAIL-SAFE, WHICH IS THE OPPOSITE OF THE HOOKS
---------------------------------------------
Every hook in this directory fails OPEN: a bug in a gate allows the action
rather than bricking the agent (rules/orchestration.md). This process fails
SAFE, which is the opposite default, and a reader who knows the hooks will
expect the wrong one. The reason for the flip: a hook's failure costs one
denied tool call, while this process's failure would mutate pipeline state with
nobody watching. So any error here leaves the pipeline exactly as it was and
notifies. There is no code path that advances a stage, closes a run, moves a
task file, records an approval, pushes, or merges - see the forbidden-token test
in tools/tests/test_supervisor.py, which pins that by reading this file.

CLASSIFICATION (exactly one label per run, checked in this order)
-----------------------------------------------------------------
Five labels. HUNG is the fifth, added in task-0073, and it is the one label that
is reported and never acted on - see HUNG below.
LOOPING  two readings, both of `continuations` growing while `stage` does not:
         reaching the pipeline's own continuation_ceiling (VOLUME), or having
         climbed within a stage whose supervisor-spawned session has since
         exited. Two things were REMOVED from that list in task-0067 and must not
         come back without the evidence the first list lacked: climbing on
         consecutive polls (FREQUENCY), and climbing within a stage the clock
         calls stalled. Both fired on ordinary work - see FREQUENCY WAS RETIRED.
         Parked `blocked` and surfaced. NEVER
         relaunched: relaunching a looping session amplifies the exact failure
         this process exists to catch. Enforced three ways and by construction -
         classify() decides the label before EITHER relaunchable answer, LOOPING
         is absent from RELAUNCHABLE, and relaunch() refuses any label outside
         that set before it can spawn.
DEAD     a session THIS supervisor spawned has exited while its run still sits
         in the stage it was spawned for, or the session that recorded the
         dispatch for this stage has exited. Process liveness, not a clock.
         Exception (task-0101): an exited spawn whose busy marker is still owned
         by a live session (an engaged dispatch) is not DEAD; it goes to the
         HUNG check and answers HEALTHY or HUNG, so nothing is relaunched.
         The second half is the one the registry alone could never see: a
         session the supervisor did not spawn has no pid in it. The busy marker
         WAS no help here - `advance.py --busy` recorded the pid of the
         advance.py process itself, which had already exited by the time the
         marker was read, so its pid was dead for every healthy run. Since
         task-0057 it records the SESSION's pid, and classify() reads it through
         busy.read(task).owner_pid (busy.py probes it with pid_alive, the one
         liveness probe in this file, and reports OWNER_GONE). An owner that is
         gone, on the stage the marker names, is DEAD only once the stage has
         also been frozen for stall_seconds (a grace window: a human may be
         restarting the session) and nothing has nagged within that time (a
         recent nag means a new session is on the run, which then goes to the
         HUNG check instead). Only a session THIS process spawned is DEAD
         immediately. A reused pid cannot hide a dead owner on Windows: busy.py
         hands the probe the marker's start time, and a process created after it
         is not the owner. What it still cannot see: a session started outside
         Claude Code records no owner pid, and on POSIX a reused pid reads as
         alive.
         A spawned session that has exited is SETTLED before anything else is
         decided (settle_spawn): its exit code is read while it is still
         readable, and the relaunch counts as successful only if that code was 0
         AND the session left evidence of work. Anything else is refunded, so a
         broken remedy cannot spend the budget of a working one. No clock is
         involved anywhere in that - see the startup measurement above _SPAWNED
         for why a clock cannot answer this question.
HUNG     the run has a dispatch record for its stage, or sits on a frozen stage
         that the Stop hook is still nagging, AND nothing has progressed (no gate
         log row, no changed file in the task's repo, no task file edit) for
         `hung_seconds`. Reported only: never relaunched, parked or signalled.
STALLED  in flight, nothing above applies, the STAGE has not changed for
         `stall_seconds`, and nothing has written `continuations` for that long
         either - a stage frozen with a RECENT nag behind it is a live session,
         answered HEALTHY with no action.
         This is the one label whose clock decides it outright (HUNG has a clock
         too, hung_seconds, but only reports), which is
         why it is one of five rather than the whole detector. The clock reads
         the supervisor's own record of when the stage changed, NOT the run
         row's `updated` column - see stage_age() for the defect that
         distinction fixes.
HEALTHY  anything else, including a run parked on a human by design (a task
         waiting for the User's commit approval is not stalled, it is correct).

FREQUENCY WAS RETIRED: WHAT `continuations` CAN AND CANNOT SAY
-------------------------------------------------------------
`continuations` has ONE writer, stop_gate.py, which bumps it every time it nags a
task sitting in an editing stage without a fresh busy marker. A nag means "a
session emitted a Stop and the stage had not moved". That is equally true of a
model going round in circles and of a model doing excellent work that takes
longer than one turn. The column cannot separate them, and no arithmetic over it
can either.

Three earlier rounds of this file each claimed one reading of it was clean, about
a different reading each time. The measurement below is why the adjacency reading
(`loop_ticks` reaching a threshold on consecutive polls) was deleted in
task-0067.

MEASURED with the real observe()/classify(), 60s polls, stall_seconds=1200, a
frozen `implement` stage, varying only how often a nag lands:

    nag every    0s : STALLED at poll  19 (t+0.32h)             correct
    nag every   60s : LOOPING at poll   2 (t+0.03h) ticks=2     park
    nag every   90s : LOOPING at poll   3 (t+0.05h) ticks=2     park
    nag every  120s : LOOPING at poll  60 (t+1.00h) cont=30     park (ceiling)
    nag every  300s : LOOPING at poll 150 (t+2.50h) cont=30     park (ceiling)
    nag every 1140s : LOOPING at poll 570 (t+9.50h) cont=30     park (ceiling)
    nag every 1199s : STALLED at poll  19 (t+0.32h) cont= 0     relaunch

The first two rows are the reason the reading is gone. A session whose turns take
a minute was parked `blocked` after three minutes of ordinary work, and a turn
cycle shorter than the poll interval is the NORMAL condition of a working
orchestrator, not an edge case. The live instance was this file's own task:
task-0067's registry entry sat at loop_ticks=1, stage_climbs=2, continuations=7
while it was being written, one adjacent-poll nag from being parked by the code
that was fixing it, and only a hand-stopped daemon prevented it.

Deleting it costs no loop protection. Rows three to six are the same genuine loop
caught by VOLUME instead: an infinite loop keeps nagging, so it reaches
`continuation_ceiling` and parks. Later, and bounded by a number the pipeline
already owns - stop_gate.py parks at `cont > ceiling` on its own account one nag
further on, so the budget is enforced twice over and neither enforcement has to
guess a cause.

WHAT THIS DETECTOR NOW CLAIMS, AND NOTHING MORE
-----------------------------------------------
Three facts, none of which is "this session is looping rather than working":

1. LIVENESS of a session this process spawned itself, from the operating system
   (DEAD). It knows no other session's pid, and says so rather than guessing.
2. AGE of the current stage, from its own record of the last observed transition
   (STALLED), plus whether anything wrote `continuations` recently - a heartbeat
   for a session it did not spawn, which suppresses a relaunch but proves nothing
   about progress.
3. The pipeline's own CONTINUATION BUDGET being spent (LOOPING). This says the
   stage has consumed every continuation the pipeline allows it, which the
   pipeline itself already treats as stuck. It is not a claim about looping, and
   parking there is right whatever the cause - which is exactly why it never
   names one.

No loop-versus-slow-worker distinction is claimed from `continuations`, because
none is available from it. The distinction that IS available comes from progress
evidence outside that column - the gate log, the working tree, the task file -
and since task-0073 (which absorbed task-0068, closed as its duplicate) it is
consulted by progress_at(), but only for a run that has a dispatch record or a
nagged frozen stage, and only to decide HUNG against HEALTHY. It is not used to
call anything a loop; see HUNG. task-0057 was the other half: it gave the busy
marker an owner and a lifecycle, so the dispatch record exists and expires.

HUNG: A DISPATCH OR A NAGGED STAGE WITH NOTHING TO SHOW
------------------------------------------------------
Two situations, one question. (1) The run has a DISPATCH RECORD for its stage.
The record is the busy marker and nothing else: busy.py owns it, this process
reads it through busy.read() and keeps no second one, which is the duplication
task-0057 and task-0073 were both written to avoid. It carries the task, the
stage, the start time and the owner, and it clears itself - on the owner's death
(OWNER_GONE) or its timeout (EXPIRED) - so the orchestrator cannot forget it. A
FRESH record counts as a live dispatch, and so does an EXPIRED one whose owner is
recorded and not gone: every harness marker expires at 900s, well inside the
longest dispatches, so the clock alone cannot say the agent stopped. An EXPIRED
record with NO recorded owner says nothing about whether anyone is on the run:
once it has also shown no progress for hung_seconds the run falls back to the
STALLED path, and a record that outlived its dispatch is itself the finding: the
STALLED reason names it. (2) The stage has been frozen for stall_seconds while the
Stop hook is still nagging, which is a live session going nowhere - the shape an
idle orchestrator takes (see THE IDLE ORCHESTRATOR below).

The question for both: has ANYTHING moved since the dispatch (or the stage)
began, from outside `continuations`? progress_at() reads the gate log, the
working tree and the task file. Nothing for `hung_seconds` is HUNG; anything
more recent is HEALTHY, and the reason says what moved and when.

HUNG IS REPORTED AND NOTHING ELSE. It is not in RELAUNCHABLE, handle_run() never
parks it, and nothing in this file signals an agent (the only os.kill is stop(),
aimed at this lane's own daemon; pid_alive() only probes with signal 0, which
delivers nothing). Why the one place this process does less than
it could: a live owner or dispatch is, by definition, on the tree, so a relaunch
is a second writer racing the first; parking costs a User intervention to
surface something the evidence cannot prove is stuck; and killing is the failure
this label exists to avoid - a watchdog that stops work to report that work had
stopped. The report lands in the supervisor log and in `--status`. It does NOT
reach the live session: a session blocked on its own agent emits no stop event,
and no external process can inject a turn into it.

A BEHAVIOUR CHANGE, deliberately: before task-0073 a frozen stage with a
dispatch record and no nags was STALLED and relaunched after stall_seconds. A
record only five minutes old on a stage twenty minutes old qualified, so a
healthy agent got a second session started on its tree. Now such a run, while the
record is FRESH, or EXPIRED with an owner on record, is HEALTHY while progress is
recent and HUNG (reported) when it is not, however old the dispatch (the 900s
marker timeout does not end it). Relaunch stays for the runs where no live
session is known to be on the tree: DEAD, and STALLED with no record, or with an
EXPIRED record that names no owner and has shown no progress for hung_seconds.

SLOW VERSUS HUNG, MEASURED
--------------------------
What separates a slow-but-working agent from a hung one, in the evidence this
process can see? Measured over every subagent transcript this project holds
(~/.claude/projects/<project>/<session>/subagents/agent-*.jsonl; 237 dispatches
of 12 agent types, 2026-09-14 to 2026-10-01), by the longest stretch inside one
dispatch with no file written. A write is an Edit, Write, MultiEdit or
NotebookEdit tool call, a LOWER BOUND on what the working tree would show, since
a shell command can write files too. Stretch = dispatch start, each write and
dispatch end, largest gap between neighbours:

    longest evidence-free stretch    dispatches   writer agents   read-only agents
                                      (of 237)       (of 176)        (of 61)
    >= 600s                              48            22              26
    >= 900s                              33            17              16
    >= 1200s                             21            11              10
    >= 1800s                             10             6               4
    >= 3600s                              4             2               2
    p50 179s, p90 1119s, p95 1658s, p99 4161s, max 13345s

Read-only agents (reviewer, architect) write no file by construction, so for
them the whole run is one evidence-free stretch: reviewer, 57 dispatches,
p50 533s, p90 1566s, max 4161s. qa-engineer p90 is 2687s, senior-backend-dev
p90 1159s.

CONCLUSION, and its limit. These signals cannot tell a read-only agent that is
thinking from a hung one, and no interval is free of false reports: 1200s (this
file's stall_seconds) would flag 21 of 237 dispatches that went on to finish
(8.9 percent), 1800s flags 10 (4.2 percent), 3600s flags 4 (1.7 percent) but
takes an hour to speak. `hung_seconds` is 1800, and the label is report-only so
that the cost of a false one is a log line, not live work. The residual - a
read-only agent past thirty minutes - is stated here, not hidden. A stronger
signal exists: the agent's own transcript is appended on every tool call. It is
not used because its path is a Claude Code internal (a per-user home directory, a
mangled project name, a session id) and the task named the three signals above;
it is the obvious next input if the false report rate turns out to matter.

DEBT: REPORTED, NEVER ACTED ON
------------------------------
"Never acted on" means this process never spawns, parks or approves because of a
debt. It does NOT mean the readers are pure, and two things about them are
stated here rather than found later: they have side effects (the handoff reader
drops a handoff scaffold marker once its doc validates, which is the cleanup the
hook performs on the same call, and the memory reader prepends a path to
sys.path), and they fail open to no debt, so a transient error reads as "cleared"
and the next good poll notifies the same debt again. A duplicate notice after a
transient error is accepted.

Handoff and memory debt (a finished task whose handoff doc is not valid, or whose
memory review is unstamped) are read every poll through the Stop hook's own two
readers and notified when the set CHANGES (outstanding_debt, report_debt), so
this process and the hook cannot disagree about what is owed. Decision: REPORT
ONLY. (1) Paying it is context absorption by the NEXT task's assignee, in its own
words (rules/pipeline.md); a headless session started for it would do it blind,
and nothing here knows which task that is. (2) relaunch() is bound to a run row
and to the RELAUNCHABLE labels, and a debt has no run. (3) Where it matters it
already enforces itself: advance.py refuses a registration and the Stop hook
refuses to let a session end while it stands. What this process adds is the case
those two cannot cover, which is no session at all - the daemon outlives
sessions, so a debt left by a session that ended is otherwise visible to nobody
until the next one starts.

THE IDLE ORCHESTRATOR: DETECTED, NOT REMEDIED
---------------------------------------------
The User's case: the orchestrator finishes a step and writes prose instead of
starting the next. DETECTED: the Stop hook is nagging (`continuations` written
within stall_seconds) on a stage frozen for stall_seconds, and for hung_seconds
nothing has moved - no gate log row, no changed file, no task file edit. That is
HUNG and is reported. REMEDY IS OUT OF SCOPE, for a reason and not for want of
time: the only levers an external process has are a headless session, a file read
at SessionStart, and a notification. A headless session would be a second writer
on a tree whose session is alive, which is what RELAUNCHABLE exists to prevent. A
SessionStart file reaches a session only when it starts, and an idle orchestrator
is mid-session. A notification lands in a log. The one actor that can speak to a
live idle orchestrator is the Stop hook, and it does so on every stop it
receives. What stays as it was: an idle orchestrator the hook is NOT nagging, on a
stage with no dispatch record, is indistinguishable from a dead session, so it is
STALLED and relaunched exactly as before task-0073. That is accepted.

SURFACING A BLOCKED RUN: THE STOP HOOK OWNS IT, NOT THIS PROCESS
----------------------------------------------------------------
A run parked `blocked` is not advanceable, so stop_gate.py used to skip it, and
classify() answers HEALTHY for it, so this process takes no action - two
watchdogs, both individually right, and between them a task nobody was driving
produced silence from both. Ninety minutes of it, measured (task-0067).

The decision, and the reason it went that way: stop_gate.py surfaces it, once,
by setting `awaiting_human=blocked` and blocking the stop with an instruction to
raise it with the User. It owns this because its output is the only one of the two
that lands in the live session the User reads; this process is detached, and
notify() writes to a log file nobody has open, so it cannot reach a human on its
own however loudly it repeats itself. The single `awaiting_human` write also
makes the run show up in `state.py --resume` at SessionStart, so a session that
STARTS with a blocked run sees it too - one write, both surfaces, and it is
cleared by a User rejection, which is the only exit from `blocked`. (Named that
way rather than by script, here and below: the forbidden-token test in
tools/tests/test_supervisor.py reads this file for the name of the approval tool,
and it is right to - this process must not so much as know how to call it.)

What this process does instead is say so in its reason string rather than
claiming a blocked run is simply fine.

Config: the `supervisor` block in .agentry/pipeline.json (see DEFAULTS).
Lane: resolved through state.py, the single place PIPELINE_LANE is read. The
supervisor operates on one lane and never crosses lanes.

HOW IT IS STARTED, AND THE ONE PLACE THAT FAILS OPEN INSTEAD OF SAFE
--------------------------------------------------------------------
The User never starts this by hand. A `SessionStart` hook runs
`--ensure-running`, which spawns the poll loop DETACHED and as a singleton per
lane. Detached is not a preference: a watcher that dies with the session cannot
report that session's death, and DEAD is half of what this process is for.

Note the asymmetry, because it is deliberate and a future reader will assume one
rule covers both. The supervisor's own internals fail SAFE (an error changes no
pipeline state). Its LAUNCHER fails OPEN, like every other hook in this tree: if
the supervisor cannot be started, `--ensure-running` says so once and exits 0,
because a session that refuses to start because its watchdog will not start is a
worse failure than having no watchdog.

CLI (the flags are for tests and the orchestrator; the hook is the product):
    python supervisor.py                     # poll forever (the daemon itself)
    python supervisor.py --ensure-running    # start it detached if not running
    python supervisor.py --stop              # stop it and release the lock
    python supervisor.py --once              # a single pass (cron / a test)
    python supervisor.py --status            # classify and print, act on nothing
    python supervisor.py --interval 120      # override the poll interval
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import busy
import git_state
import mode
import state

# The five classifications. Exactly one is assigned per run.
HEALTHY = "HEALTHY"
STALLED = "STALLED"
LOOPING = "LOOPING"
DEAD = "DEAD"
HUNG = "HUNG"
CLASSIFICATIONS = (HEALTHY, STALLED, LOOPING, DEAD, HUNG)

# The ONLY labels a relaunch may ever act on. LOOPING and HUNG are absent on
# purpose and must stay absent: they are the two classifications where another
# session is the wrong answer (a loop is amplified by a second session, and a
# hung run has a LIVE session or dispatch on it that a second one would race).
# relaunch() checks membership here before doing anything, so the guard cannot be
# bypassed by a caller that forgets it, and it is not a config key because no
# project setting should be able to turn it off.
RELAUNCHABLE = frozenset({STALLED, DEAD})

# The mark every spawned session carries, set in its environment by relaunch().
#
# WHY A MARK AND NOT A SENTENCE. What relaunch() starts is `claude -p`, which is
# a new MAIN session, so agent_gate.py's profiles - which bind subagents - never
# apply to it. With approvals at `auto` and workflow.mode `solo` the rest of the
# chain closes with no human in it: the spawned session drives the task,
# advance.py clears the commit checkpoint by itself at that level, and the local
# trunk write needs only a matching branch name, a run row and that flag. So the
# trunk could be written overnight by a process the User never watches.
#
# The prompt in RELAUNCH_PROMPT asks the session not to do any of it, and a
# request is not a control: the model is free to read it differently at three in
# the morning. pretool_gate.py refuses the three irreversible steps outright
# while this variable is set, which makes the property structural rather than
# advisory. Keep the name in step with pretool_gate.UNATTENDED_ENV - the two are
# pinned equal by a test, because a rename on one side alone would silently
# unmark every spawn.
UNATTENDED_ENV = "AGENTRY_UNATTENDED"

# Actions the supervisor can take. Both are counted against both caps.
ACTION_RELAUNCH = "relaunch"
ACTION_PARK = "park_blocked"

# Windows kernel32 constants for pid_alive(). STILL_ACTIVE is the exit code
# GetExitCodeProcess reports for a process that has not exited. The two error
# codes are how an OpenProcess failure is told apart: 87 means the pid does not
# exist, 5 means it exists and is not ours to ask about. See pid_alive().
_STILL_ACTIVE = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_ACCESS_DENIED = 5
_ERROR_INVALID_PARAMETER = 87
# GetProcessTimes reports creation as 100ns ticks since 1601; this is 1970 in the
# same unit. REUSE_SLACK is how much later than `since` a creation time may be
# before the pid is read as recycled (clock rounding between the two writers).
_FILETIME_UNIX_EPOCH = 116444736000000000
REUSE_SLACK = 5.0

# Windows process-creation flags for spawn_detached(). DETACHED_PROCESS gives
# the child no console to inherit, so closing the session's terminal cannot take
# it down with it; CREATE_NEW_PROCESS_GROUP keeps a Ctrl+C in that terminal from
# reaching it. The POSIX equivalent is start_new_session=True.
_DETACHED_PROCESS = 0x00000008
_CREATE_NEW_PROCESS_GROUP = 0x00000200

# Singleton lock states, as owner() reports them.
FREE = "free"
HELD = "held"
CLAIMING = "claiming"

# How long a lock file that has been claimed but has no pid in it yet is
# respected. It covers exactly one window: a launcher has won the exclusive
# create and has not finished spawning. Anything older is a launcher that died
# mid-start, and a lock nobody can release is worse than one stolen too early.
CLAIM_GRACE = 60.0

# How long --stop waits for a signalled daemon to actually go away before it
# releases the lock regardless.
STOP_WAIT = 5.0

# The daemon rewrites its lock after every poll, so the lock carries a heartbeat
# as well as a pid. A lock whose heartbeat is older than this is not our daemon,
# whatever the pid probe says about the number in it.
#
# This exists because a pid alone cannot identify a process. pid_alive() is the
# one liveness probe (reused here on purpose rather than joined by a second one),
# and it reports "cannot tell" as ALIVE - so a pid recycled by an unrelated
# process reads as a live owner. Without the heartbeat that has two consequences,
# and the second is the bad one: no supervisor would ever start on this lane
# again, and --stop would signal whatever now owns that number. With it, a
# recycled pid goes stale and the lock is stolen and released instead.
#
# Ten minutes, which is ten default poll intervals. The window widens for a
# project that polls more slowly than every 200 seconds (see owner's callers).
HEARTBEAT_STALE = 600.0

# The same idea with a much shorter fuse, for --stop only. Signalling a pid is
# irreversible for whatever holds it, so the kill decision demands a heartbeat
# written within a couple of poll intervals rather than ten. See stop().
SIGNAL_STALE = 120.0

# The two NORMAL outcomes of --ensure-running in which nothing is started: this
# lane already has a supervisor, or the project turned it off. Both are correct
# behaviour, so they go to the log and not to the session's stdout, which is
# injected into the model's context. The strings are constants because main()
# decides whether to print by testing for them, and a reworded message must not
# quietly turn a silent path into a noisy one.
ALREADY = "supervisor already running"
DISABLED = "supervisor is disabled"

DEFAULTS = {
    "enabled": True,
    "poll_seconds": 60,
    # No state change for this long, with no other evidence, is a stall. Chosen
    # longer than a slow exit gate (advance.py's own GATE_TIMEOUT is 900) so a
    # legitimately long test run is not mistaken for a dead session.
    "stall_seconds": 1200,
    # A dispatch (or a nagged stage) with no progress evidence for this long is
    # HUNG: reported, never relaunched or interrupted. 1800 is measured, not
    # chosen: see SLOW VERSUS HUNG, MEASURED in the module docstring.
    "hung_seconds": 1800,
    # NO `loop_ticks` KEY, deliberately, and it is gone from pipeline.json too.
    # It set the threshold for a verdict that no longer exists (see FREQUENCY WAS
    # RETIRED). A knob that quietly does nothing is worse than no knob: config()
    # only copies keys present here, so a project that still sets it gets
    # silence, which is why the key was removed from the shipped config rather
    # than left to be ignored.
    "max_actions_per_task": 3,
    "max_actions_per_hour": 6,
    # Consecutive polls with nothing in flight after which the daemon exits and
    # releases its lock, rather than sitting on a machine forever with no work.
    # "Nothing in flight" means every run is done or parked: blocked, paused or
    # awaiting a human (state.is_parked). A parked run waits for a person, so it
    # does not hold the daemon up; any other run does, and resets the count on
    # every poll. The next SessionStart starts it again, so stopping costs
    # nothing. 0 means never exit on idle.
    "idle_exit_polls": 30,
    # Argv, never a shell string: a shell here would be one string-interpolated
    # task id away from command injection. Placeholders: {task} {stage} {prompt}
    #
    # --permission-mode bypassPermissions is NOT optional, however optional it
    # looks. A headless session has nobody to answer a permission prompt: it
    # starts in permissionMode "default" whatever settings.local.json says, its
    # stdin is DEVNULL and --permission-prompts has no SDK host behind it, so
    # every tool call is auto-denied and the relaunch does nothing (measured:
    # tmp/task-0090-relaunch-1.log, 16 permission_denied records, the first on
    # the session's very first tool call). Granting the mode is safe because the
    # real guardrails are the hooks, not the prompt dialog - pretool_gate.py
    # denies commit, push and the approval recorder, its check_unattended()
    # refuses those three outright while AGENTRY_UNATTENDED is set, and
    # orchestrator_gate bounds what a main thread may write - exactly as every
    # subagent in this tree already runs with permissionMode: bypassPermissions.
    "spawn_cmd": ["claude", "-p", "--permission-mode", "bypassPermissions", "{prompt}"],
}

RELAUNCH_PROMPT = (
    "Resume {task}. Its pipeline run sits at stage '{stage}' and the session "
    "that owned it ended without finishing ({why}). Read "
    ".agentry/tasks/active/{task}.md, absorb context per rules/pipeline.md, "
    "finish the stage work, then run: "
    "python \"$AGENTRY_ROOT/tools/pipeline/advance.py\" --task {task}. Do not commit "
    "without the User's approval, and do not "
    "attempt to send work to the remote, merge a branch, or record any "
    "approval - those are the User's, always."
)


# --- paths (functions, not constants: tests repoint state.STATE_DIR) --------

def registry_path():
    return state.STATE_DIR / f"supervisor{state.LANE_SUFFIX}.json"


def log_path():
    return state.STATE_DIR / f"supervisor{state.LANE_SUFFIX}.log"


def run_log_dir():
    return state.STATE_DIR / f"supervisor-runs{state.LANE_SUFFIX}"


def lock_path():
    return state.STATE_DIR / f"supervisor{state.LANE_SUFFIX}.lock"


# --- config -----------------------------------------------------------------

def config() -> dict:
    """DEFAULTS overlaid with the `supervisor` block from pipeline.json, plus
    the pipeline's own continuation_ceiling. An unreadable config yields the
    defaults rather than raising."""
    cfg = dict(DEFAULTS)
    cfg["continuation_ceiling"] = 30
    try:
        pipeline = state.load_pipeline()
        cfg["continuation_ceiling"] = int(pipeline.get("continuation_ceiling", 30))
        block = pipeline.get("supervisor") or {}
        for key in DEFAULTS:
            if key in block:
                cfg[key] = block[key]
    except Exception:
        pass
    return cfg


# --- process liveness -------------------------------------------------------

def pid_alive(pid: int, since: float | None = None) -> bool:
    """Whether a pid is still running. On Windows, asked through kernel32 rather
    than os.kill - for the access right, NOT because signal 0 is dangerous.

    MEASURED on this host (CPython 3.12.4, Windows 11), which is the evidence so
    the next reader does not have to derive it again:

        own child,  os.kill(pid, 0):  raised=None  exit_after=None  killed=False
        own child,  os.kill(pid, 9):  raised=None  exit_after=9     killed=True
        not-owned live pids 4 (System) and 1836 (services.exe):
            os.kill(pid, 0)  -> SystemError: <class 'OSError'> returned a result
                                with an exception set
            OpenProcess(QUERY_LIMITED_INFORMATION) -> fails, GetLastError 5
        pid that never existed (999999):
            OpenProcess -> fails, GetLastError 87

    So the folklore is half right, and the wrong half is the half that matters.
    os.kill on Windows does route to TerminateProcess - signal 9 above really
    killed the child, with exit code 9 - but signal 0, the one a liveness probe
    actually uses, is special-cased and does NOT kill. Do not repeat the claim
    that os.kill(pid, 0) kills the process it asks about. It does not.

    Two reasons to use kernel32 regardless. The first is measured, the second is
    about guarantees rather than behaviour:

    1. ACCESS. os.kill opens the target with PROCESS_ALL_ACCESS, which fails for
       a process the caller does not own - measured above, and messily: a
       SystemError, which is not even an OSError subclass, so an `except OSError`
       around the call does not catch it. Code that reads that failure as "no
       such process" calls a LIVE session dead, and for a supervisor dead means
       relaunch, so it would start a second writer on a tree that already has
       one.
    2. GUARANTEE. Signal 0 being harmless is a CPython implementation detail
       with no documented promise. Betting on the one special case inside an API
       whose general path terminates processes is a bad bet at any price, and
       here the price is four lines.

    Had os.kill been used and been wrong, the failure would have been silent and
    TOTAL rather than partial: this function probes every in-flight run on every
    poll, from a process with nobody watching it.

    That same access measurement is why an OpenProcess failure is not simply
    read as dead - the bug this docstring warns about was in this very function
    until the numbers above were taken, and it reported System and services.exe
    as dead. ERROR_INVALID_PARAMETER means the pid does not exist; anything
    else, ERROR_ACCESS_DENIED included, means we cannot tell, and cannot-tell
    reports alive. The fail-safe direction is always "do less": a missed
    relaunch costs one poll interval, a wrong one costs a duplicate session.

    A recycled pid reads as alive UNLESS the caller passes `since`, the epoch time
    the pid was recorded as owning something (busy.py passes the marker's start).
    A process CREATED after that moment cannot be the one that recorded it, so on
    Windows (GetProcessTimes) it reads as gone. POSIX has no stdlib creation time,
    so there a recycled pid still reads as alive; the window is one poll interval
    and the consequence is a relaunch not happening. For the supervisor's owner
    gate (_OWNER_SESSION) that window is not bounded: a recycled POSIX pid has no
    timeout backstop there and can defer relaunch indefinitely."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                err = ctypes.get_last_error()
                # 87: no such pid, genuinely dead. 5 (and anything else): the
                # process exists but is not ours to inspect, or the reason is
                # unknown - either way we cannot tell, so report alive.
                return err != _ERROR_INVALID_PARAMETER
            try:
                code = ctypes.c_ulong()
                ok = k32.GetExitCodeProcess(handle, ctypes.byref(code))
                if not (ok and code.value == _STILL_ACTIVE):
                    return False
                if since is None:
                    return True
                created, other = ctypes.c_ulonglong(), ctypes.c_ulonglong()
                if not k32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(other),
                                           ctypes.byref(other), ctypes.byref(other)):
                    return True  # cannot tell
                return (created.value - _FILETIME_UNIX_EPOCH) / 1e7 <= float(since) + REUSE_SLACK
            finally:
                k32.CloseHandle(handle)
        except Exception:
            # Cannot tell -> report alive, which suppresses a relaunch.
            return True
    # POSIX, where signal 0 is the documented liveness probe rather than an
    # implementation detail. PermissionError is the access case from reason 1
    # above and means alive, never dead.
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


# --- registry ---------------------------------------------------------------

def empty_registry() -> dict:
    return {"tasks": {}, "actions": [], "debt": []}


def load_registry() -> dict:
    """The supervisor's own memory: per-task observations, the pids it spawned,
    and the action log the caps are counted from. A missing or corrupt file
    yields an empty registry - worst case the supervisor forgets and observes
    the loop again, which costs one poll interval."""
    try:
        data = json.loads(registry_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty_registry()
    if not isinstance(data, dict):
        return empty_registry()
    tasks = data.get("tasks")
    actions = data.get("actions")
    if isinstance(tasks, dict):
        # Per-ENTRY validation, not just the container: observe() and classify()
        # call .get() on an entry, so a string or a list in there raises and the
        # run is reported as a supervisor error instead of being classified. A
        # bad entry is dropped, which re-seeds that task's clock - the same cost
        # as a lost registry, and the alternative is not classifying it at all.
        tasks = {task: entry for task, entry in tasks.items() if isinstance(entry, dict)}
    else:
        tasks = {}
    debt = data.get("debt")
    return {
        "tasks": tasks,
        "actions": actions if isinstance(actions, list) else [],
        "debt": debt if isinstance(debt, list) else [],
    }


def save_registry(reg: dict) -> bool:
    """Persist the registry. Returns False on failure instead of raising: the
    registry is the supervisor's own bookkeeping and losing it must never
    interrupt a poll, let alone touch pipeline state."""
    try:
        state.STATE_DIR.mkdir(parents=True, exist_ok=True)
        reg["actions"] = reg.get("actions", [])[-500:]
        registry_path().write_text(json.dumps(reg, indent=2), encoding="utf-8")
        return True
    except Exception:
        return False


def entry_for(reg: dict, task: str) -> dict:
    return reg["tasks"].setdefault(task, {})


# --- observation ------------------------------------------------------------

def parse_updated(updated: str) -> float | None:
    """The run row's `updated` stamp as an epoch seconds value, or None when it
    is missing or unparseable (in which case age is unknown, so no stall can be
    claimed from it)."""
    try:
        dt = datetime.strptime(str(updated), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    return dt.timestamp()


def idle_seconds(run: dict, now_ts: float) -> float | None:
    """Seconds since the run row was last WRITTEN, or None when unknown.

    Read the name as "row-touch age", not "idle time". `state.set_fields` stamps
    `updated` on every write, so this is refreshed by bookkeeping that is not
    progress. It is kept because it is a valid LOWER BOUND on the stage's age
    (a stage change is itself a write, so `updated` is never earlier than the
    stage change), and stage_age() uses it as a conservative seed. It is NOT the
    stall clock. See stage_age()."""
    at = parse_updated(run.get("updated", ""))
    if at is None:
        return None
    return max(0.0, now_ts - at)


def stage_since_of(entry: dict, now_ts: float) -> float | None:
    """The entry's recorded stage-change time, or None when it cannot be used.

    The one place a value loaded from the registry is validated. Unusable means
    either not a number, or LATER THAN NOW - a future stamp would make
    `now - since` negative, which clamps to an age of zero on every poll and
    switches the stall clock off permanently. observe() clamps the seed it
    writes; this clamps everything read back, including a value some other
    version, a clock correction or a corrupt file put there."""
    raw = entry.get("stage_since")
    if raw is None:
        return None
    try:
        since = float(raw)
    except (TypeError, ValueError):
        return None
    if since != since or since > now_ts:  # NaN, or a stamp from the future
        return None
    return since


def stage_age(run: dict, entry: dict, now_ts: float) -> tuple[float | None, str]:
    """Seconds since the STAGE last changed, plus how that was established.

    MEASURED DEFECT THIS EXISTS TO FIX (task-0058, second round). The stall
    clock used to be `now - run.updated`. That column is a row-TOUCH time:
    `state.set_fields` (state.py) stamps `fields["updated"] = now()` on EVERY
    write, and `stop_gate.py` calls it with `continuations=...` on every single
    Stop-hook nag. `retries`, `stage_status` and `awaiting_human` writes do the
    same. So the Stop hook nagging about a task was what hid that task from the
    supervisor: each nag reset the only clock STALLED had. Observed live on
    task-0010 - roughly forty minutes at one stage, reported HEALTHY with
    "changed 44s ago".

    WHY THE NEW SIGNAL CANNOT BE RESET BY BOOKKEEPING: `stage_since` lives in
    the supervisor's OWN registry file (supervisor[.lane].json), and observe()
    is the only writer of it. It moves for exactly one reason - a poll observed
    a `stage` value different from the one recorded at the previous poll, which
    is the definition of progress through the pipeline. No writer of run.db can
    reach it: a continuations bump, a retry count, a status flip and an
    awaiting_human change all leave `stage` alone, so they all leave the clock
    alone. The signal is a stage TRANSITION rather than a timestamp anybody
    stamps.

    The returned source string is part of the fix, not decoration. The old
    HEALTHY reason asserted "stage 'X' changed Ns ago" while measuring a row
    touch, and a log line that lies during an incident is part of the defect. So
    each answer says which of the three it is:

    1. observed - we watched the stage change and know when.
    2. seeded - first sight of this task, so the transition was never observed;
       the row's last write is used as a lower bound. It UNDER-states the age
       (the stage may have been sat at for hours before the last write), which
       errs towards HEALTHY, which is the fail-safe direction: a missed relaunch
       costs one poll interval, a wrong one costs a duplicate session.
    3. unknown - no parseable timestamp at all, so no stall can be claimed.

    A FUTURE `stage_since` is discarded rather than clamped to zero, and this is
    the second defect of this round, found in review. `max(0.0, now - since)` on
    a future value returns 0 forever: the run reads HEALTHY for good, and the
    reason string claims "the stage change this supervisor observed" about a
    number nothing observed. It takes no corruption to get there - a laptop
    resuming with a clock correction, or an NTP step backwards, is enough, and
    the registry is JSON that anything could have written. So a stamp later than
    now is not evidence of anything: it falls through to the row's lower bound,
    it says out loud that it was discarded, and observe() re-seeds it."""
    since = stage_since_of(entry, now_ts)
    if since is not None:
        age = max(0.0, now_ts - since)
        return age, ("since the stage change this supervisor observed"
                     if entry.get("stage_since_observed")
                     else "at least, seeded from the row's last write when first seen")
    if entry.get("stage_since") is not None:
        # There WAS a recorded value and it was unusable. Never report this as
        # observed, whatever the entry's flag says: the flag describes the value
        # that has just been thrown away.
        idle = idle_seconds(run, now_ts)
        detail = ("the recorded stage-change time was unusable (in the future or not a "
                  "number) and was discarded")
        if idle is None:
            return None, f"age unknown: {detail}"
        return idle, f"at least, from the row's last write: {detail}"

    # No registry entry: classify() was called without an observe() before it.
    # Fall back to the lower bound rather than to nothing, so a single-shot
    # --status pass still reports an obviously ancient run.
    idle = idle_seconds(run, now_ts)
    if idle is None:
        return None, "age unknown"
    return idle, "at least, from the row's last write (no prior observation)"


def coherent_climbs(entry: dict, cont: int) -> tuple[int, int]:
    """(loop_ticks, stage_climbs) with any count the current `continuations`
    value cannot justify discarded.

    THE INVARIANT: every recorded climb is a poll that observed `continuations`
    strictly increase within one stage, and a stage begins at a `continuations`
    value of zero or more. So N climbs within a stage imply the value now stands
    at N or above, and a count ABOVE it describes a sequence that cannot have
    happened. `loop_ticks` counts a subset of the same polls, so the same bound
    holds for it - the twin is not left behind.

    WHY THIS IS COHERENCE ON EVERY POLL AND NOT AN EDGE. observe() also resets
    both counts when `continuations` decreases, which is correct and stops fresh
    corruption; it heals nothing that is already broken. MEASURED live on
    task-0010, after a User rejection zeroed the counter without a stage change:

        run.db   : stage=implement, stage_status=blocked, continuations=0
        registry : continuations=0, loop_ticks=0, stage_climbs=2

    The registry had already recorded `continuations: 0`, so no decrease was ever
    visible to a later poll, and the stale count could not clear: only a stage
    change clears it, and the task cannot change stage while parked on it. The
    entry was stranded, and the log line it produced contradicted itself on its
    face ("climbed on 2 polls ... now 0"). Testing coherence heals that entry on
    the first poll, with no migration and nothing for anybody to clean up by
    hand. It also makes the contradiction unsayable: after this, no reason string
    can assert a climb count above the `continuations` printed beside it.

    The difference between task-0010 and a task that heals itself is only that
    one of them changed stage afterwards. Do not rely on the stage change."""
    try:
        ticks = int(entry.get("loop_ticks", 0) or 0)
    except (TypeError, ValueError):
        ticks = 0
    try:
        climbs = int(entry.get("stage_climbs", 0) or 0)
    except (TypeError, ValueError):
        climbs = 0
    return max(0, min(ticks, cont)), max(0, min(climbs, cont))


def climb_seconds(entry: dict, now_ts: float) -> float | None:
    """Seconds since `continuations` was last seen to climb, or None when it has
    not climbed within this stage (or the stamp is unusable). A future stamp is
    discarded for the same reason stage_since_of discards one: it would read as
    zero age forever."""
    raw = entry.get("last_climb")
    if raw is None:
        return None
    try:
        at = float(raw)
    except (TypeError, ValueError):
        return None
    if at != at or at > now_ts:  # NaN, or a stamp from the future
        return None
    return max(0.0, now_ts - at)


def observe(entry: dict, run: dict, now_ts: float) -> dict:
    """Fold this poll's facts into the task's registry entry, in place.

    Two derived facts, and both are derived here rather than in classify() so
    that the evidence accumulates in exactly one place:

    `loop_ticks` - the number of consecutive polls in which `continuations`
    climbed while `stage` stayed put. RECORDED HERE AND READ BY NOTHING: no
    verdict consults it since task-0067 retired the adjacency reading, and
    classify() unpacks it into `_ticks` purely to keep the two counts coherent
    together. It is kept rather than deleted because the observation itself is
    sound and a future detector with real progress evidence will want it; it is
    named in the module docstring under FREQUENCY WAS RETIRED so that nobody
    reaches for it as a verdict again. Two things reset it: a stage change,
    because that is real progress, and a poll that saw no climb, because the
    count claims adjacency and has to measure it (see the else branch).

    `stage_climbs` - the number of polls in which `continuations` climbed since
    the stage last changed, adjacent or not. It is the CUMULATIVE reading of the
    same evidence, and what it actually witnesses is LIVENESS rather than a loop:
    only a live session makes the Stop hook write `continuations`, so a recent
    climb is the heartbeat of a session this supervisor never spawned and could
    otherwise not observe. `last_climb` records WHEN, because a heartbeat from an
    hour ago says nothing about now. classify()'s stall branch reads both.

    `last_climb` - the poll time of the most recent climb, or absent. Cleared
    wherever the counts are cleared, so it can never outlive them.

    THREE things reset the counts, and the third one was missing (task-0067):
    a stage change, because that is real progress; a poll that saw no climb,
    which resets `loop_ticks` only, because that count claims adjacency and has
    to measure it; and `continuations` DECREASING, which resets both, because the
    counter these counts were derived from was reset underneath them. Only
    a User rejection and a stage transition zero `continuations`, and a
    genuine slow loop climbs or stands still - it never decreases - so this
    branch cannot fire on one.

    A decrease is an EDGE, though, and an edge only prevents fresh corruption.
    The heal below is what clears an entry that is already wrong, on every poll;
    see coherent_climbs() for the measured case it exists for.

    `stage_since` - when the stage last changed. This is the stall clock, and it
    is kept here, in the supervisor's own registry, precisely because nothing
    that writes run.db can touch it (see stage_age)."""
    stage = run.get("stage")
    cont = int(run.get("continuations") or 0)
    prev_stage = entry.get("stage")
    prev_cont = entry.get("continuations")

    if prev_stage is not None and prev_stage != stage:
        entry["loop_ticks"] = 0
        entry["stage_climbs"] = 0
        entry.pop("last_climb", None)
        # Observed transition: the one event allowed to move the clock.
        entry["stage_since"] = now_ts
        entry["stage_since_observed"] = True
    elif prev_cont is not None and cont < int(prev_cont):
        # The counter these counts were about was reset underneath them, so the
        # evidence is about a moment that has passed. Drop it whole.
        entry["loop_ticks"] = 0
        entry["stage_climbs"] = 0
        entry.pop("last_climb", None)
    elif prev_cont is not None and cont > int(prev_cont):
        entry["loop_ticks"] = int(entry.get("loop_ticks", 0)) + 1
        entry["stage_climbs"] = int(entry.get("stage_climbs", 0)) + 1
        entry["last_climb"] = now_ts
    else:
        # A poll that saw no climb BREAKS the run. This branch is the whole
        # difference between consecutive and cumulative, and it was missing:
        # climbs at poll 1 and poll 9 with eight quiet polls between them
        # accumulated to loop_ticks=2 and classify() then reported "2
        # consecutive polls", which nothing had observed - the same defect class
        # as the old stall clock's reason string.
        #
        # WHAT THIS RESET IS FOR NOW, since task-0067 retired the verdict that
        # used to depend on it: `loop_ticks` is a recorded observation and
        # nothing reads it for a label, so this branch has one job - keep the
        # number honest. It counts CONSECUTIVE polls, so a poll without a climb
        # has to end the run, or the field would claim an adjacency nobody
        # observed. The reason the accuracy still matters with no verdict
        # attached: a future detector with real progress evidence is the obvious
        # consumer, and a stale counter waiting for it is how this file got its
        # last three defects.
        #
        # Do not restore the old argument that used to sit here. It read
        # "adjacent climbs are a live loop, caught within about two minutes",
        # and that is the claim the measurement under FREQUENCY WAS RETIRED
        # disproved: at a 60s poll it parked a session whose turns took a minute
        # after three minutes of ordinary work.
        #
        # The backstop for a genuine loop is no longer here or in the stall
        # branch (which answers HEALTHY - see classify()). It is the pipeline's
        # own budget: `cont >= continuation_ceiling`, about an hour at a 120s nag
        # cadence, and stop_gate.py parks at `cont > ceiling` one nag later on
        # its own account.
        entry["loop_ticks"] = 0

    # Heal an entry whose counts the current `continuations` cannot justify -
    # every poll, not only on the edge that broke them. Logged like a discarded
    # stage_since, because a count silently rewritten is a count nobody can
    # explain later.
    ticks, climbs = coherent_climbs(entry, cont)
    if (ticks, climbs) != (int(entry.get("loop_ticks", 0)), int(entry.get("stage_climbs", 0))):
        log(f"discarded incoherent climb counts for {run.get('task')}: loop_ticks="
            f"{entry.get('loop_ticks')!r} stage_climbs={entry.get('stage_climbs')!r} against "
            f"continuations={cont}, kept ({ticks}, {climbs})")
        entry["loop_ticks"] = ticks
        entry["stage_climbs"] = climbs
        if not climbs:
            entry.pop("last_climb", None)

    if stage_since_of(entry, now_ts) is None:
        # First sight of this task, a registry that was lost, or a recorded value
        # that cannot be used (a future stamp from a clock correction, a corrupt
        # number). All three are the same situation: no observed transition, so
        # seed from the row's last write - a lower bound on the stage's real age -
        # and mark it unobserved so the reason string does not overclaim.
        if entry.get("stage_since") is not None:
            log(f"discarded an unusable stage_since ({entry.get('stage_since')!r}) for "
                f"{run.get('task')}: re-seeding the stall clock from the run row")
        seed = parse_updated(run.get("updated", ""))
        entry["stage_since"] = min(seed, now_ts) if seed is not None else None
        entry["stage_since_observed"] = False

    entry["stage"] = stage
    entry["continuations"] = cont
    entry["seen"] = now_ts
    return entry


# --- progress evidence ------------------------------------------------------

# One `git status --porcelain -z` entry: the two status letters, a space, the
# path. git_state._git strips its output, which can eat the leading space of the
# first entry, hence one or two status characters.
_STATUS_ENTRY = re.compile(r"([ MADRCU?!]{1,2}) (.+)", re.DOTALL)

def progress_at(task: str) -> tuple[float | None, str]:
    """The newest sign that work is happening on `task`, and where it was seen.

    The three signals the task named, and none of them is `continuations`, which
    the Stop hook writes to count its own nags and so cannot tell a worker from
    an idle session being nagged (see FREQUENCY WAS RETIRED):

    1. the gate log (the `gate` rows of the event journal) - a row means a stage
       gate really ran;
    2. the task file's mtime - the task was edited (criteria ticked, sections
       filled);
    3. the working tree - the newest mtime among the files the task's repo(s)
       report as changed or untracked. A task living in a worktree is read from
       that tree (F8); a MISSING or INVALID one yields no evidence, never the
       evidence of `src/`, which would show another task's edits as this one's.

    Read-only throughout. `--no-optional-locks` keeps the status call from taking
    the index lock, which an agent's own repo command could collide with. A
    deleted file leaves no mtime to read, so a pure deletion is not seen; the
    other two signals usually are. Fails open to "no evidence" - which leads to a
    REPORT at worst (see HUNG), never to an action."""
    best: tuple[float | None, str] = (None, "")
    now = time.time()

    def newer(at: float | None, source: str) -> None:
        # A stamp from the future (a clock step, a restored file) is not evidence
        # that anything moved: it would read as progress "just now" on every poll
        # and keep a dead run HEALTHY for good.
        nonlocal best
        if at is not None and at <= now and (best[0] is None or at > best[0]):
            best = (at, source)

    try:
        # The event journal (events.py) holds the gate runs now. Evidence only: a
        # forged row can make a run look alive (HEALTHY instead of STALLED, which
        # vetoes a relaunch) or HUNG-silent (a report), and a missing row changes
        # nothing. It can never trigger an action.
        newer(parse_updated(state.last_event_at(task, "gate")), "the gate log")
    except Exception:
        pass
    try:
        folder = state.task_dir(task)
        if folder:
            newer((state.TASK_DIRS[folder] / f"{task}.md").stat().st_mtime, "the task file")
    except Exception:
        pass
    try:
        for repo in git_state.work_trees_for_task(task):
            code, out = git_state._git(repo, "--no-optional-locks", "status", "--porcelain",
                                       "-z", "-uall")
            # -z: NUL-separated and never quoted, so a path with a space or a
            # non-ASCII character is still a path. A rename is `XY new` followed by
            # a bare `old` entry, which is skipped (it no longer exists).
            skip = False
            for entry in (out.split("\0") if code == 0 else []):
                if skip:
                    skip = False
                    continue
                found = _STATUS_ENTRY.fullmatch(entry)
                if not found:
                    continue
                skip = "R" in found.group(1) or "C" in found.group(1)
                try:
                    newer((repo / found.group(2)).stat().st_mtime, "the working tree")
                except OSError:
                    continue
    except Exception:
        pass
    return best


# --- classification ---------------------------------------------------------

def classify(run: dict, entry: dict, cfg: dict, now_ts: float) -> tuple[str, str]:
    """Exactly one of the five labels, plus the fact it was derived from.

    Call observe() first: this reads the climb counts off the entry rather than
    recomputing them, so the evidence is accumulated in one place."""
    stage = run.get("stage")
    status = run.get("stage_status")
    ceiling = int(cfg.get("continuation_ceiling", 30))
    cont = int(run.get("continuations") or 0)

    # Not in flight: a finished run, or one already parked for the User. Neither
    # is the supervisor's business, and a blocked run in particular must never
    # be poked again - it was surfaced to a human on purpose.
    if stage == "done":
        return HEALTHY, "run finished (stage 'done')"
    if status == state.ST_BLOCKED:
        # No action, and deliberately not silence: surfacing a blocked run is
        # stop_gate.py's job, because its output is the only one of the two that
        # lands in the live session where the User reads. This process is
        # detached and writes to a log file nobody has open. See the SURFACING A
        # BLOCKED RUN note in the module docstring.
        return HEALTHY, ("already parked blocked for the User (surfaced by the Stop hook, "
                         "which sets awaiting_human=blocked; not this supervisor's to poke)")
    if run.get("awaiting_human"):
        return HEALTHY, f"parked on a human by design (awaiting_human={run['awaiting_human']})"

    # LOOPING is checked BEFORE anything relaunchable, so no loop can ever be
    # relabelled into something a relaunch would act on. This ordering is the
    # first of the two guards; relaunch()'s RELAUNCHABLE check is the second.
    # Both counts come through coherent_climbs(), which is what makes a reason
    # string below unable to assert a climb count that the `continuations` value
    # printed next to it cannot support. `_ticks` is deliberately unread: the
    # adjacency verdict was retired (see FREQUENCY WAS RETIRED), the observation
    # is still recorded, and unpacking it here keeps the two counts coherent in
    # one place.
    _ticks, climbs = coherent_climbs(entry, cont)
    if cont >= ceiling:
        return LOOPING, (f"continuations {cont} reached the pipeline's continuation_ceiling "
                         f"({ceiling}) at stage '{stage}'")

    # Every remaining fact is gathered BEFORE any of them is answered, because
    # the order the answers used to be returned in was itself the defect.
    #
    # MEASURED DEFECT THIS SHAPE FIXES (task-0058, fifth round, found in
    # review). The pid branch used to return DEAD before `stage_climbs` was ever
    # read, so entry={loop_ticks:1, stage_climbs:5, pid:<dead>,
    # spawn_stage=='implement'} classified DEAD - which IS in RELAUNCHABLE. That
    # is the fourth path onto a loop, and it is reached by an ordinary sequence:
    # the supervisor relaunches a stall, the spawned session loops while
    # stop_gate.py bumps `continuations`, the session exits, and every later poll
    # reads DEAD and relaunches again to the per-task cap.
    #
    # Two rounds had certified "no fourth path" from the fact that relaunch()
    # has one call site and one RELAUNCHABLE check. That verified the structure
    # of the decision and not the ORDER of the classifier feeding it: a loop
    # relabelled DEAD needs no second call site to be relaunched.
    #
    # `age` is the clock, and the ONLY clock. It measures time since the stage
    # changed, not since the row was touched - `source` says which of the two
    # ways that was established, so the reason string can never overclaim.
    pid = int(entry.get("pid") or 0)
    alive = pid_alive(pid) if pid else False
    dead = bool(pid) and not alive and stage == entry.get("spawn_stage")
    age, source = stage_age(run, entry, now_ts)
    stall = float(cfg.get("stall_seconds", 1200))
    stalled = age is not None and age >= stall
    # Whether anything wrote `continuations` RECENTLY, which is a different
    # question from whether it ever did. See the stall branch below.
    climb_age = climb_seconds(entry, now_ts)
    driven = climb_age is not None and climb_age < stall
    # The dispatch record, through the one reader of it (busy.py). It only speaks
    # for THIS stage: a record naming another stage (a handoff scaffold, a gate
    # on a stage the run has left) is about something else.
    marker = busy.read(run.get("task") or "")
    on_stage = marker.stage == stage
    owner_gone = marker.status == busy.OWNER_GONE and on_stage
    # FRESH or EXPIRED. Every record the harness writes expires at 900s, well
    # inside the longest dispatches (task-0073 review, C1), so an EXPIRED record
    # whose owner busy.read() did not find gone is still a dispatch that may be
    # running: it is asked the same HUNG question as a FRESH one. What an EXPIRED
    # record with NO recorded owner says is that nobody is known to be on the
    # run, so once it has also shown no progress for hung_seconds it falls back
    # to the STALLED path below, which names the record (`abandoned`).
    expired = marker.status == busy.EXPIRED and on_stage
    dispatched = (marker.status == busy.FRESH and on_stage) or expired
    abandoned = expired and not marker.owner_pid and not driven

    # THE BOUNDARY between a loop and a plain stall, and the third guard on
    # LOOPING (RELAUNCHABLE and handle_run's park branch are the other two; all
    # three agree because this one answers with the LABEL rather than with an
    # action of its own). It sits above BOTH relaunchable answers, so a dead
    # owner cannot be relabelled into something a relaunch would act on.
    #
    # THE CLIMB MUST BE RECENT, not merely present (task-0067, review H1). The
    # condition was `climbs and dead`, and that is the same nag contamination
    # FREQUENCY had: the Stop hook nags every turn a task lacks a busy marker, so
    # nearly every spawned session that dies mid-stage carries at least one
    # climb, and the branch SHADOWED most of the DEAD relaunch path. Measured
    # read-only: a dead pid with one nag 1500s old and stage_climbs=1 returned
    # LOOPING and asserted "a slow loop", while the identical entry with
    # stage_climbs=0 returned DEAD. A label decided by whether an hour-old nag
    # happens to be recorded is not a label.
    #
    # With `driven` the two cases separate on their own evidence:
    #   - recent climb: something wrote `continuations` AFTER the session we
    #     spawned ended, so a session is turning over now. Parking is right and
    #     a second session onto it would be the amplification this file exists
    #     to prevent.
    #   - stale climb: nothing has emitted a Stop for longer than we call a
    #     stall, so the climb describes a moment that has passed. It falls
    #     through to DEAD and is relaunched, which is what DEAD is for.
    # Nothing moving at all is still a plain stall, still relaunchable: this
    # must not become a switch that turns relaunching off.
    if climbs and driven and dead:
        return LOOPING, (f"stage '{stage}' would otherwise be relaunched (its "
                         f"supervisor-spawned session pid {pid} exited), but continuations "
                         f"was written {int(climb_age)}s ago and now stands at {cont}: "
                         f"something is still turning over after the session we spawned "
                         f"ended, so it is parked rather than relaunched")
    # A busy marker for THIS stage outranks the spawn registry when it speaks
    # for a live dispatch (task-0101, M-B). `dead` and `alive` are read from the
    # pid this process spawned, before the marker was consulted, so an exited
    # spawn with a live owned marker and recent progress read DEAD (a second
    # writer on a live tree), and a live spawn that had made no progress could
    # never read HUNG. Such a run is handed to the HUNG check below, which
    # answers HEALTHY with the progress source or HUNG, and relaunches nothing.
    # An abandoned record (expired, no owner, not driven) speaks for nobody, and
    # a FRESH or EXPIRED record that names no owner cannot overrule an exited
    # spawn, so neither changes the answer here.
    engaged = dispatched and not abandoned
    if alive and not engaged:
        return HEALTHY, f"supervisor-spawned session pid {pid} is alive"
    if dead and not (dispatched and marker.owner_pid):
        return DEAD, (f"supervisor-spawned session pid {pid} exited with the run still at "
                      f"stage '{stage}' (spawned for that stage)")
    if owner_gone:
        # The session that recorded the dispatch is gone (busy.read probed the
        # owner_pid it carries through pid_alive, the one liveness probe here),
        # and this supervisor did not spawn it, so this is the case the registry
        # alone could never see. Unlike a session we spawned, this one may be
        # replaced by a human restarting or resuming it, so there is a grace
        # window: the stage must also have been frozen for stall_seconds. And a
        # RECENT nag means a new session is on the run (only a live session makes
        # the Stop hook write `continuations`): a relaunch would race it, so it
        # falls through to the HUNG check below, which still sees an idle one.
        if stalled and not driven:
            return DEAD, (f"the session that dispatched work on stage '{stage}' (pid "
                          f"{marker.owner_pid}, from its busy marker) is gone and the stage "
                          f"has not changed for {int(age)}s")
    if dispatched or (stalled and driven):
        # HUNG, or proof that a slow run is working. A dispatch is "in flight"
        # from the moment it was recorded; a nagged stage from the moment the
        # stage began. Either way the question is the same and `continuations`
        # cannot answer it: has ANYTHING moved since, outside that column?
        # progress_at() is only asked once the window is old enough to matter,
        # which keeps the git call off every healthy poll.
        hung = float(cfg.get("hung_seconds", DEFAULTS["hung_seconds"]))
        # A stamp from the future (a clock step) is no start time: skip it and
        # measure from the stage instead.
        started = marker.started if dispatched and 0 < marker.started <= now_ts else None
        since = started if started is not None else (now_ts - age if stalled else now_ts)
        quiet = now_ts - since
        seen, seen_source = (None, "")
        if quiet >= hung:
            seen, seen_source = progress_at(run.get("task") or "")
            if seen is not None:
                quiet = min(quiet, max(0.0, now_ts - seen))
        what = (f"a dispatch recorded {int(now_ts - started)}s ago for stage '{stage}' (busy "
                f"record {marker.status}, owner pid {marker.owner_pid or 'unknown'})"
                if started is not None else
                f"stage '{stage}', unchanged for {int(age or 0)}s"
                + (f" with the Stop hook nagging within the last {int(climb_age)}s"
                   if climb_age is not None else ""))
        if quiet >= hung and not abandoned:
            return HUNG, (f"{what}, and nothing has progressed for {int(quiet)}s (no gate log "
                          f"row, no working tree change, no task file change; hung_seconds="
                          f"{int(hung)}). Reported only: a live session or agent may still be "
                          f"on it, so it is never relaunched, parked or interrupted")
        if dispatched and quiet < hung:
            return HEALTHY, (f"{what}; " + (
                f"progress seen {int(now_ts - seen)}s ago in {seen_source}" if seen is not None
                else f"it is reported HUNG only after {int(hung)}s without progress"))
    if stalled and driven:
        # A FROZEN STAGE WITH A RECENT NAG IS NEITHER RELAUNCHED NOR PARKED, and
        # this is the second half of task-0067. `continuations` belongs to two
        # watchdogs with opposite meanings: stop_gate.py writes it to count how
        # often it has NAGGED about a task, while this process read growth as
        # evidence that a session is turning over. Nagging an ordinary long stage
        # therefore produced loop evidence by construction, with nobody making a
        # mistake. MEASURED on task-0067 itself, while it was being implemented:
        # stage_climbs reached 1 within ninety seconds of the busy marker being
        # dropped, and the old branch parked on ANY climb once the stall clock
        # elapsed - so the fix was about eighteen minutes from being parked
        # `blocked` by the defect it exists to fix.
        #
        # The honest reading of the shared counter is the narrow one: only a live
        # session makes the Stop hook write it, so a recent climb is a HEARTBEAT
        # for a session this supervisor never spawned - the liveness it otherwise
        # cannot observe at all (see DEAD). It says nothing about whether that
        # session is making progress, so the answer is to do nothing and say why:
        #   - not STALLED, because a relaunch would put a second session on a
        #     tree that already has one (the fourth-round regression, and it
        #     stays fixed: a loop climbing every other poll lands here);
        #   - not LOOPING, because parking a live run `blocked` costs a User
        #     intervention and a nag is not proof of a loop.
        #
        # WHAT ACTUALLY ENDS A RUN THAT SITS HERE, corrected: not this branch,
        # and NOT `last_climb` recency, which only decides how stale a nag may be
        # before the run leaves this branch for STALLED. Every nag also increments
        # `continuations`, so the VOLUME reading closes it - `cont >= ceiling`,
        # measured at 1.0h for a nag every 120s and 10.0h at the worst cadence
        # that stays in this branch (a nag just under stall_seconds) - and
        # stop_gate.py independently sets ST_BLOCKED at `cont > ceiling`, one nag
        # later, which now surfaces itself (see its decide(), step 1).
        #
        # Ten hours is the MACHINE cover, and it is the only guarantee here. The
        # near-term cover is human: the same nag that lands in `continuations`
        # also lands in the session the User reads, telling the model to finish the
        # stage. A person noticing is not a machine bound, and this comment must
        # not be read as one.
        #
        # And do not read this branch as making loop detection sound. It is not:
        # `continuations` cannot tell a loop from a slow worker at all, which is
        # measured under FREQUENCY WAS RETIRED. This branch removes the false
        # positive that fired on ANY climb once the clock elapsed; the adjacency
        # reading that fired on two nags was deleted in the same change.
        return HEALTHY, (f"stage '{stage}' has not changed for {int(age)}s ({source}), but "
                         f"continuations was written {int(climb_age)}s ago and now stands at "
                         f"{cont}: only a live session makes the Stop hook write it, so "
                         f"something is still driving this run. Not relaunched (that would be "
                         f"a second session on a live tree) and not parked (a nag is not proof "
                         f"of a loop; the continuation_ceiling at {ceiling} is what parks this, "
                         f"and the Stop hook parks it one nag later)")
    if stalled:
        return STALLED, (f"stage '{stage}' unchanged for {int(age)}s with no continuations "
                         f"growth within it for at least that long "
                         f"({source}; stall_seconds={int(stall)})"
                         + (f". A dispatch record for this stage expired uncleared "
                            f"(owner pid {marker.owner_pid or 'unknown'}), so nobody is "
                            f"known to be on it" if expired else ""))

    return HEALTHY, (f"stage '{stage}' unchanged for {int(age)}s ({source})"
                     if age is not None else f"stage '{stage}', age unknown")


# --- notification -----------------------------------------------------------

def log(text: str) -> None:
    """Append one line to the lane's supervisor log, and print nothing.

    The log file is the primary channel by design: the daemon is detached, so
    its stdout goes to a file nobody has open, and the session's stdout is read
    by nobody either. Never raises - losing a log line must not stop a poll."""
    try:
        state.STATE_DIR.mkdir(parents=True, exist_ok=True)
        with log_path().open("a", encoding="utf-8") as fh:
            fh.write(f"{state.now()} {text}\n")
    except Exception:
        pass


def notify(text: str) -> None:
    """Surface something to the human: the log file AND stdout, because the User
    may be reading either. Never raises."""
    log(text)
    print(f"{state.now()} {text}", flush=True)


# --- actions ----------------------------------------------------------------

def caps_exceeded(reg: dict, task: str, cfg: dict, now_ts: float) -> str:
    """'' when one more action is within both caps, else the reason to STOP.

    Two caps, both hard: per task (lifetime) and global per wall-clock hour
    (rolling). Exceeding either stops the supervisor and notifies; it does not
    skip the action and carry on, because a supervisor that keeps polling after
    hitting its budget is a supervisor nobody looks at."""
    per_task = int(cfg.get("max_actions_per_task", 3))
    per_hour = int(cfg.get("max_actions_per_hour", 6))

    done_for_task = int(entry_for(reg, task).get("actions", 0))
    if done_for_task >= per_task:
        return (f"per-task action cap reached: {done_for_task}/{per_task} supervisor actions "
                f"on {task}. Stopping rather than acting again - this task needs a human.")

    recent = [a for a in reg.get("actions", [])
              if isinstance(a, dict) and (now_ts - float(a.get("at", 0))) < 3600]
    if len(recent) >= per_hour:
        return (f"global hourly action cap reached: {len(recent)}/{per_hour} supervisor actions "
                f"in the last hour. Stopping rather than acting again.")
    return ""


def record_action(reg: dict, task: str, kind: str, now_ts: float) -> None:
    entry = entry_for(reg, task)
    entry["actions"] = int(entry.get("actions", 0)) + 1
    reg.setdefault("actions", []).append({"at": now_ts, "task": task, "kind": kind})


def park_blocked(task: str, reason: str) -> bool:
    """Park a run `blocked` so a human sees it. The supervisor's ONLY write to
    run.db, made through state.py (the pipeline's own accessor) and never with
    raw SQL. It sets stage_status and nothing else: no stage change, no
    approval flag, no task-file move. Returns False on any failure, having
    changed nothing."""
    try:
        conn = state.connect()
        try:
            if state.get_run(conn, task) is None:
                return False
            state.set_fields(conn, task, stage_status=state.ST_BLOCKED,
                             reason=f"supervisor: {reason}")
        finally:
            conn.close()
    except Exception:
        return False
    notify(f"{task} parked BLOCKED by the supervisor: {reason}")
    return True


def child_env() -> dict:
    """The two roots, handed to a process this one starts rather than inherited.

    An inherited CLAUDE_PROJECT_DIR can be stale: a nested `claude -p` was measured
    keeping its parent's value in its Bash tool while its hooks saw the right one
    (docs/technical/plugin-probes-2.1.299.md, P2 (e)). Both names are the ones
    session_start.py exports, so a spawned session and its scripts agree."""
    return {state.paths.PROJECT_ENV: str(state.ROOT),
            state.paths.PLUGIN_ENV: state.paths.PLUGIN_ROOT.as_posix()}


def spawn_env(extra: dict | None = None) -> dict:
    """The inherited environment with the two roots named explicitly (child_env) and
    `extra` on top. The one place this file copies the process environment."""
    return {**os.environ, **child_env(), **(extra or {})}


def spawn_argv(cfg: dict, task: str, stage: str, why: str) -> list[str]:
    """The exact argv for a relaunch. A headless `claude -p` run, because an
    external process cannot inject a turn into a running interactive session -
    the only lever that reaches a NEW session is starting one."""
    # A spawned session starts in the project root with no memory of the tree its
    # task works in; the dispatch line is how it learns not to edit `src/`. The note
    # is empty for a task without a worktree, so the prompt is then byte-identical.
    prompt = RELAUNCH_PROMPT.format(task=task, stage=stage, why=why) + state._dispatch_note(task)
    raw = cfg.get("spawn_cmd") or DEFAULTS["spawn_cmd"]
    if isinstance(raw, str):
        raw = [raw]
    return [str(part).format(task=task, stage=stage, prompt=prompt) for part in raw]


# Every session THIS process spawned, by pid, for as long as it is running. The
# handle is kept for one fact and one only: proc.poll() is the only way to read
# a child's exit code, and a pid alone cannot give it back once the process has
# gone. Popped as soon as the code has been read, so the map holds live children
# plus at most one poll interval of dead ones.
#
# A daemon restart empties it, so an exit code can be UNKNOWN. That is handled
# rather than assumed away: see settle_spawn(), where unknown decides nothing on
# its own and the work evidence decides instead.
#
# MEASURED 2026-09-15 on this host, with relaunch()'s exact spawn shape (Popen,
# cwd=project root, stdin=DEVNULL, shell=False, stdout to a file,
# AGENTRY_UNATTENDED=1), argv ["claude", "-p", "Reply with the single word: ok"]:
# first byte of output at 6.0s, exit code 0 at about 8s, 3 bytes written. So
# `claude -p` is NOT slow to start and does not buffer for minutes - it is
# non-streaming, which makes time-to-first-byte equal to time-to-completion for
# whatever the prompt asks. A spawned session that is quiet is doing work or is
# dead; the clock cannot tell those apart, which is why nothing here uses one.
_SPAWNED: dict[int, subprocess.Popen] = {}

# The interactive session that started this daemon, as (CLAUDE_PID, daemon start
# time), or None. The daemon inherits CLAUDE_PID from whatever launched it - the
# SessionStart hook, or a Bash tool call in a Claude session - and adopts that
# session as owner. `--once` never claims one. While that session is alive it is
# working the run the daemon would relaunch (measured, task-0103: a fresh daemon
# read a stale in-flight run as STALLED and started a second session on the task
# the first was resuming), so no relaunch happens until it exits. Only relaunches
# wait: LOOPING is still parked.
# The start time goes to pid_alive() so a recycled pid reads as gone on Windows.
_OWNER_SESSION: tuple[int, float] | None = None


def claim_owner_session() -> int:
    """Record the session this daemon was started from. Returns its pid, 0 when
    unknown (a daemon started by hand has no CLAUDE_PID and never defers)."""
    global _OWNER_SESSION
    pid = busy.session_pid()
    _OWNER_SESSION = (pid, time.time()) if pid else None
    return pid or 0


def owner_session_alive() -> int:
    """The starting session's pid while it is running, else 0. Forgets the owner
    once it is gone, so the probe stops and relaunch is unchanged from then on."""
    global _OWNER_SESSION
    if _OWNER_SESSION is None:
        return 0
    pid, since = _OWNER_SESSION
    if pid_alive(pid, since):
        return pid
    _OWNER_SESSION = None
    return 0


def spawn_exit_code(pid: int):
    """The exit code of a session we spawned, or None when it cannot be read -
    still running, never ours, or ours from before a daemon restart."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    proc = _SPAWNED.get(pid)
    if proc is None:
        return None
    try:
        code = proc.poll()
    except Exception:
        return None
    if code is not None:
        _SPAWNED.pop(pid, None)
    return code


def spawn_did_work(entry: dict, run: dict) -> str:
    """The evidence that a spawned session did something, or '' for none.

    Two facts, either of which is enough: the run moved out of the stage it was
    spawned for, or it wrote something to its own log. Both are observed from
    outside the session, which is the point - the session's own report is not
    available to this process."""
    if run.get("stage") and run.get("stage") != entry.get("spawn_stage"):
        return f"the run left stage '{entry.get('spawn_stage')}'"
    try:
        size = Path(str(entry.get("spawn_log"))).stat().st_size
    except Exception:
        return ""
    return f"its log holds {size} bytes" if size > 0 else ""


def refund_action(reg: dict, task: str) -> None:
    """Give back the per-task action a failed relaunch charged. The hourly
    record is deliberately NOT removed: a mechanism that keeps failing must not
    be able to retry for free, and the hourly cap is what bounds it."""
    entry = entry_for(reg, task)
    try:
        entry["actions"] = max(0, int(entry.get("actions", 0)) - 1)
    except (TypeError, ValueError):
        entry["actions"] = 0


def settle_spawn(entry: dict, reg: dict, run: dict) -> str:
    """Close the book on a spawned session the first poll after it has exited.
    Returns 'ok', 'failed', or '' when there is nothing to settle.

    A relaunch is SUCCESSFUL only when the session exited 0 AND left evidence of
    work. Anything else is a FAILED relaunch, logged with its exit code and
    refunded, because the whole defect this fixes was a broken remedy spending
    the budget of a working one (task-0079: three relaunches, three logs of 0 or
    1 byte, no stage movement, all three counted as successes).

    UNKNOWN exit code (a daemon restart lost the handle) decides nothing by
    itself: with evidence the relaunch stands as successful, which is the old
    behaviour, and without evidence it is a failure whatever the code was. So
    losing the handle can never turn a working relaunch into a failed one."""
    task = run.get("task")
    pid = int(entry.get("pid") or 0)
    if not pid or entry.get("spawn_settled") or pid_alive(pid):
        return ""
    entry["spawn_settled"] = True
    code = spawn_exit_code(pid)
    shown = code if isinstance(code, int) and not isinstance(code, bool) else "unknown"
    evidence = spawn_did_work(entry, run)
    if evidence and shown in (0, "unknown"):
        log(f"spawned session pid {pid} for {task} exited (code {shown}) and did work: "
            f"{evidence}")
        return "ok"
    refund_action(reg, task)
    detail = evidence or "no stage change and no output"
    notify(f"relaunch FAILED for {task}: supervisor-spawned session pid {pid} exited with "
           f"code {shown} and is not a successful relaunch ({detail}). The attempt is "
           f"refunded against the per-task action cap and stays charged against the hourly "
           f"one.")
    return "failed"


def relaunch(classification: str, task: str, stage: str, why: str,
             cfg: dict) -> tuple[bool, list, int, str]:
    """Spawn a headless session to continue this run.

    Returns (spawned, argv, pid, log path) - pid is 0 when nothing was spawned.

    THE GUARD: a classification outside RELAUNCHABLE returns immediately,
    before the argv is even built. LOOPING is not in that set, so a looping run
    cannot be relaunched through this function even if a caller asks for it.
    The refusal lives here rather than at the call site on purpose - one
    function can be audited, every future caller cannot.

    THE SPAWN IS MARKED: UNATTENDED_ENV is set in the child's environment, and
    pretool_gate.py refuses the three irreversible steps for as long as it is
    set. What this function starts is a new MAIN session, which no agent profile
    governs, so without the mark the prompt below was the only thing standing
    between an unwatched session and a written trunk. See UNATTENDED_ENV."""
    if classification not in RELAUNCHABLE:
        notify(f"refused to relaunch {task}: classification {classification} is not relaunchable "
               f"(relaunchable: {', '.join(sorted(RELAUNCHABLE))})")
        return False, [], 0, ""

    argv = spawn_argv(cfg, task, stage, why)
    try:
        run_log_dir().mkdir(parents=True, exist_ok=True)
        out = run_log_dir() / f"{task}-{int(time.time())}.log"
    except Exception as exc:
        notify(f"could not prepare a spawn log for {task}: {exc!r} - nothing was spawned")
        return False, argv, 0, ""

    try:
        with out.open("w", encoding="utf-8") as handle:
            # CREATE_NO_WINDOW: this daemon runs DETACHED, with no console, and
            # claude is a console program, so without the flag Windows allocates a
            # new VISIBLE console for it that stays blank for the whole run
            # (task-0103). Output still goes to the log file above. 0 off Windows.
            proc = subprocess.Popen(argv, cwd=str(state.ROOT), stdin=subprocess.DEVNULL,
                                    stdout=handle, stderr=subprocess.STDOUT, shell=False,
                                    env=spawn_env({UNATTENDED_ENV: "1"}),
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as exc:
        notify(f"spawn FAILED for {task} ({classification}): {exc!r}. Command was: {argv}. "
               f"Pipeline state is untouched.")
        return False, argv, 0, ""

    _SPAWNED[proc.pid] = proc
    notify(f"relaunched {task} ({classification}: {why}) as pid {proc.pid}. "
           f"Command: {argv}. Output: {out}. Not a success yet - settle_spawn() decides "
           f"that from its exit code and its work once it has exited.")
    return True, argv, proc.pid, str(out)


# --- the poll ---------------------------------------------------------------

def handle_run(run: dict, reg: dict, cfg: dict, now_ts: float, act: bool) -> dict:
    """Classify one run and, when acting, take at most one action on it.

    Returns an event dict. Raises nothing the caller has to fear: a failure in
    here is caught in poll_once() per run, so one unclassifiable row cannot
    stop the supervisor from seeing the others."""
    task = run["task"]
    entry = entry_for(reg, task)
    observe(entry, run, now_ts)
    # Before any verdict: if the session we spawned has exited, read its exit
    # code while it is still readable and decide whether that relaunch worked.
    settled = settle_spawn(entry, reg, run)
    label, why = classify(run, entry, cfg, now_ts)

    event = {"task": task, "stage": run.get("stage"), "classification": label,
             "why": why, "action": "", "stop": "", "spawn": settled}

    # Notify on a CHANGE of label only, so a stalled run does not write a log
    # line every poll for the rest of the night.
    if entry.get("last_label") != label:
        if label != HEALTHY:
            notify(f"{task} is {label}: {why}")
        entry["last_label"] = label

    if label == HEALTHY:
        return event

    if label == HUNG:
        # REPORT ONLY, whether or not this pass acts: the notify above is the whole
        # response. Not in RELAUNCHABLE, not parked, never signalled - see HUNG
        # in the module docstring for why a hung run is the one place this process
        # does less than it could.
        event["action"] = "reported only"
        return event

    if not act:
        event["action"] = f"would {'park blocked' if label == LOOPING else 'relaunch'}"
        return event

    stop = caps_exceeded(reg, task, cfg, now_ts)
    if stop:
        event["stop"] = stop
        return event

    if label == LOOPING:
        # Never a relaunch. Park it and let a human look.
        if park_blocked(task, why):
            record_action(reg, task, ACTION_PARK, now_ts)
            event["action"] = ACTION_PARK
        else:
            event["action"] = "park failed (pipeline state untouched)"
        return event

    # STALLED / DEAD. The task file must still sit in active/: a run whose file
    # has left it is not ours to restart.
    where = state.task_dir(task)
    if where != "active":
        event["action"] = f"skipped (task file is in {where or 'no'} folder, not active/)"
        return event

    owner_pid = owner_session_alive()
    if owner_pid:
        if not entry.get("owner_deferred"):
            entry["owner_deferred"] = True
            notify(f"{task} not relaunched: the session that started this daemon "
                   f"(pid {owner_pid}) is alive and is working it. Relaunch resumes when it exits.")
        event["action"] = f"skipped (the session that started this daemon, pid {owner_pid}, is alive)"
        return event
    entry.pop("owner_deferred", None)

    spawned, argv, pid, spawn_log = relaunch(label, task, str(run.get("stage")), why, cfg)
    if spawned:
        record_action(reg, task, ACTION_RELAUNCH, now_ts)
        entry["pid"] = pid
        entry["spawn_stage"] = run.get("stage")
        entry["spawned"] = now_ts
        entry["spawn_log"] = spawn_log
        entry.pop("spawn_settled", None)
        event["action"] = ACTION_RELAUNCH
        event["argv"] = argv
        event["pid"] = pid
    else:
        event["action"] = "relaunch refused or failed (pipeline state untouched)"
    return event


def outstanding_debt() -> list[str]:
    """The handoff and memory debts the Stop hook gates on, as sorted
    'kind:task' keys - the SAME two readers (stop_gate.handoff_debt and
    memory_debt, each fail-open to no debt), so this process and the hook cannot
    disagree about what is owed."""
    import stop_gate
    return sorted([f"handoff:{d['task']}" for d in stop_gate.handoff_debt()]
                  + [f"memory:{d['task']}" for d in stop_gate.memory_debt()])


def report_debt(reg: dict) -> list[str]:
    """Notify when the outstanding debt CHANGES, and never act on it. Returns the
    current debt. See DEBT in the module docstring for why this only reports."""
    try:
        debt = outstanding_debt()
    except Exception:
        return list(reg.get("debt", []))
    if debt != reg.get("debt", []):
        notify(f"outstanding debt: {', '.join(debt)}" if debt else "outstanding debt cleared")
        reg["debt"] = debt
    return debt


def poll_once(cfg: dict, act: bool = True) -> dict:
    """One pass over every run in this lane's run.db.

    Returns {"events": [...], "stop": "<reason or ''>", "debt": [...],
    "in_flight": bool}. The `stop` reason is set when a cap is hit or the pass
    itself failed; main() then stops the supervisor and notifies rather than
    polling on. `debt` is the outstanding handoff and memory debt, reported and
    never acted on. `in_flight` is true when some run is neither done nor parked
    (blocked, paused or awaiting a human); the idle-exit counter reads it."""
    reg = load_registry()
    events: list[dict] = []
    stop = ""
    try:
        conn = state.connect()
        try:
            runs = state.all_runs(conn)
        finally:
            conn.close()
    except Exception as exc:
        # Cannot read the state: nothing is classified and nothing is touched.
        return {"events": [], "stop": f"could not read the run store: {exc!r}"}

    for run in runs:
        if run.get("stage") == "done":
            # A finished run can never change again, and walking it cost three
            # things at once, all measured: 2466 bytes of daemon log per poll
            # (3.4MB a day, about 80% of it these lines), a registry entry per
            # done task that nothing ever reclaimed (13 of 16 entries), and the
            # work itself. classify() keeps its own `done` branch for direct
            # callers; this is where the daemon stops paying for them.
            continue
        try:
            event = handle_run(run, reg, cfg, time.time(), act)
        except Exception as exc:
            # Fail SAFE: this run is reported and skipped. No write happened on
            # this path - park_blocked and relaunch are the only writers and
            # both are past this point.
            event = {"task": run.get("task"), "stage": run.get("stage"),
                     "classification": "", "why": f"supervisor error: {exc!r}",
                     "action": "none (pipeline state untouched)", "stop": ""}
            notify(f"{run.get('task')}: supervisor error while classifying: {exc!r}. "
                   f"Pipeline state untouched.")
        events.append(event)
        if event.get("stop"):
            stop = event["stop"]
            break

    # What the idle counter in poll_loop reads. Counting EVENTS was the defect
    # (task-0064): a run parked blocked or at a checkpoint still yields an event
    # on every poll, so the counter never advanced and the daemon outlived any
    # blocked task. The event stays, because the log line is the evidence the
    # run was looked at; what changed is the question the counter asks - "is any
    # run still moving?" - which is answered from the runs themselves via
    # state.is_parked(), the one definition the Stop hook and advance.py share.
    in_flight = any(not state.is_parked(r) for r in runs if r.get("stage") != "done")

    prune_registry(reg, runs)
    debt = report_debt(reg)
    if not save_registry(reg):
        # LOUD, and every time. The registry holds the stall clock, so a
        # supervisor that cannot write it silently degrades to the row-touch
        # clock this round replaced: `stage_since` is re-seeded from the run row
        # on every poll, which under-reports the age without bound and is exactly
        # how task-0010 stayed HEALTHY for forty minutes. A watchdog whose own
        # state will not persist has to say so, not carry on looking healthy.
        notify(f"COULD NOT WRITE the supervisor registry ({registry_path()}). The stall "
               f"clock cannot persist, so every poll re-seeds it from the run row and a "
               f"stalled run may read HEALTHY indefinitely. Fix the path or the permissions; "
               f"detection is degraded until then.")
    return {"events": events, "stop": stop, "debt": debt, "in_flight": in_flight}


def prune_registry(reg: dict, runs: list[dict]) -> int:
    """Drop entries for tasks that are done or no longer in the run store.

    Keyed on done-or-absent and NEVER on age or size. An in-flight run's entry
    holds its `stage_since`, and dropping it re-seeds the clock from the run
    row - which is this task's own defect wearing a different coat. Returns the
    number of entries removed."""
    live = {r.get("task") for r in runs if r.get("stage") != "done"}
    tasks = reg.get("tasks")
    if not isinstance(tasks, dict):
        return 0
    stale = [task for task in tasks if task not in live]
    for task in stale:
        del tasks[task]
    return len(stale)


def print_pass(result: dict) -> None:
    for event in result["events"]:
        print(json.dumps(event), flush=True)
    if result.get("debt"):
        print(json.dumps({"debt": result["debt"]}), flush=True)


# --- the singleton lock -----------------------------------------------------
#
# One supervisor per lane, or every session that starts adds another watcher and
# within a week several of them are relaunching work for each other. The lock is
# a small JSON file holding the daemon's pid, and the arbitration between two
# racing launchers is an O_EXCL create of that file - not a "is it there?" check,
# which both would pass.
#
# Ownership is deliberately NOT a bare pid. A pid is a recycled number: a dead
# daemon's 9184 can be some unrelated process a day later, and reading that as a
# live owner would mean no supervisor ever starts again on this machine. Liveness
# is asked of the operating system through pid_alive(), which is the SAME probe
# the DEAD classification uses - one liveness answer in this file, not two that
# can disagree.


def read_lock() -> dict | None:
    try:
        data = json.loads(lock_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def owner(now_ts: float, stale_after: float = HEARTBEAT_STALE) -> tuple[str, int, str]:
    """Who holds this lane's lock: (FREE | HELD | CLAIMING, pid, reason).

    HELD     a recorded pid that the operating system says is running AND a
             heartbeat younger than `stale_after`. Both are required: the pid
             says a process exists, the heartbeat says it is OUR process rather
             than whatever recycled that number (see HEARTBEAT_STALE).
    CLAIMING a lock claimed within CLAIM_GRACE whose pid is not written yet, so
             a launcher is mid-spawn right now. Treated as busy: backing off
             costs one session with no watcher, spawning costs two watchers.
    FREE     no lock, a recorded pid that is gone, a live pid that stopped
             writing its heartbeat, or a claim older than the grace period (a
             launcher that died mid-start)."""
    if not lock_path().exists():
        return FREE, 0, "no lock file"
    data = read_lock() or {}
    try:
        pid = int(data.get("pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    try:
        at = float(data.get("at") or 0)
    except (TypeError, ValueError):
        at = 0.0
    if not at:
        # No usable timestamp in the file, which is exactly what a claim looks
        # like in the instant between the exclusive create and the write into
        # it: the file exists and is still empty. Its mtime is the only claim
        # time available, and reading a missing one as 0 made a just-won claim
        # look ancient - so a racing launcher stole it and two supervisors
        # started. Caught by the concurrency test, not by reasoning.
        try:
            at = lock_path().stat().st_mtime
        except OSError:
            at = 0.0
    age = now_ts - at

    if pid:
        if not pid_alive(pid):
            return FREE, pid, f"the recorded owner pid {pid} is gone"
        if age > stale_after:
            # A live pid that has not refreshed its heartbeat. Either the number
            # was recycled by an unrelated process, or a daemon is wedged and no
            # longer polling. Both mean nobody is watching this lane, and
            # neither is a process this tool may signal.
            return FREE, 0, (f"the lock names pid {pid}, which is alive but has not been "
                             f"refreshed for {int(age)}s: that is not this lane's supervisor")
        return HELD, pid, f"pid {pid} is alive"
    if age < CLAIM_GRACE:
        return CLAIMING, 0, "another session claimed the lock and is starting one now"
    return FREE, 0, "a stale claim with no live owner"


def heartbeat_window(cfg: dict) -> float:
    """How long a lock may go unrefreshed before it is nobody's. Never shorter
    than a few poll intervals, or a slow-polling project would keep stealing its
    own supervisor's lock."""
    return max(HEARTBEAT_STALE, poll_seconds(cfg) * 3)


def signal_window(cfg: dict) -> float:
    """How recently the lock must have been refreshed before --stop will signal
    the pid in it. Strict on purpose - see stop()."""
    return max(SIGNAL_STALE, poll_seconds(cfg) * 2)


def poll_seconds(cfg: dict) -> float:
    try:
        return float(cfg.get("poll_seconds", 60))
    except (TypeError, ValueError):
        return 60.0


def write_lock(pid: int | None, now_ts: float) -> bool:
    """Overwrite the lock with a pid (or None for a claim in progress)."""
    try:
        state.STATE_DIR.mkdir(parents=True, exist_ok=True)
        lock_path().write_text(json.dumps(
            {"pid": pid, "at": now_ts, "lane": state.LANE or "default"}), encoding="utf-8")
        return True
    except OSError:
        return False


def take_stale_lock(expected: dict | None) -> bool:
    """Take a stale lock away and report whether we really got THAT lock.

    Two mechanisms, because the first one alone was not enough and the test
    proved it. Unlinking is not arbitration at all: two launchers can both
    unlink successfully, and the loser's unlink removes the winner's fresh lock,
    so both create one and both spawn. Renaming is better - a rename of one path
    succeeds exactly once, and the destination carries this pid so two stealers
    cannot collide there either - but rename is path-based, and the verdict that
    the lock was stale was made BEFORE it. MEASURED: with a launcher placed
    inside the window, both won (A=True B=True), because B took the stale file,
    wrote its own claim, and A's rename then succeeded on B's brand new lock.

    So `expected` is the content the FREE verdict was about, and what the rename
    actually took is compared against it. Anything else means we moved a live
    lock: hand it straight back and lose the race. That is compare-and-swap by
    content, with the rename providing the atomic part."""
    victim = lock_path()
    taken = victim.parent / f"{victim.name}.stale-{os.getpid()}-{int(time.time() * 1000)}"
    try:
        os.rename(str(victim), str(taken))
    except OSError:
        return False

    try:
        got = json.loads(taken.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        got = None
    if got != expected:
        try:
            # Put it back. It is somebody's current lock, not the stale one.
            os.rename(str(taken), str(victim))
        except OSError:
            # A lock already exists at the path again, so somebody holds one
            # either way. Drop the copy we took rather than leaving litter.
            try:
                taken.unlink()
            except OSError:
                pass
        return False

    try:
        taken.unlink()
    except OSError:
        # A harmless `.stale-*` file is left rather than rolling the steal back:
        # the lock itself is gone, which is the part that matters.
        pass
    return True


def claim_lock(now_ts: float) -> bool:
    """Win the right to spawn, or return False.

    O_CREAT|O_EXCL is the whole mechanism: of two launchers reaching this line
    together, exactly one creates the file. One retry follows a FREE verdict from
    owner(), which is the dead-owner and stale-claim case - the leftover file is
    taken away and the exclusive create is attempted once more. Two attempts,
    never a loop: a launcher that keeps trying is a launcher that never returns
    to the session it is supposed to be letting start.

    The retry used to unlink the stale file, and that was a check-then-act hole
    found in review: a dead owner's lock is the NORMAL state after a crash, and
    two launchers inside the unlink window both saw FREE, both unlinked, and both
    created a lock - so both spawned. take_stale_lock() closes it by renaming the
    file away instead, which only one process can do."""
    for attempt in (1, 2):
        try:
            state.STATE_DIR.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(lock_path()), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            # Read the content the verdict is about BEFORE asking for the
            # verdict, so the steal can check that it took the same file.
            stale = read_lock()
            kind, _, _ = owner(now_ts)
            if attempt == 2 or kind != FREE or not take_stale_lock(stale):
                return False
            continue
        except OSError:
            return False
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"pid": None, "at": now_ts, "lane": state.LANE or "default"}, fh)
        except OSError:
            return False
        return True
    return False


def release_lock_if_ours() -> bool:
    """Drop the lock when it names THIS process. Called as the daemon exits, so
    a clean shutdown does not leave the next session stealing a stale lock. A
    lock naming somebody else is left strictly alone."""
    data = read_lock() or {}
    try:
        if int(data.get("pid") or 0) != os.getpid():
            return False
        lock_path().unlink()
        return True
    except (OSError, TypeError, ValueError):
        return False


# --- detached start / stop --------------------------------------------------

def daemon_argv() -> list[str]:
    """The poll loop, as a command. No flags: the daemon's defaults come from
    pipeline.json, and the lane comes from the environment it inherits from the
    session that started it (PIPELINE_LANE, read only by state.py)."""
    return [sys.executable, str(Path(__file__).resolve())]


def spawn_detached(argv: list[str], stdout) -> int:
    """Start argv so that it OUTLIVES this process, and return its pid.

    The reason this cannot be an ordinary child: a watcher that dies with the
    session cannot report that session's death, and DEAD is half of what this
    supervisor is for. A session-bound watcher would only ever catch a hung
    session, never a killed one."""
    kwargs = {"stdin": subprocess.DEVNULL, "stdout": stdout, "stderr": subprocess.STDOUT,
              "cwd": str(state.ROOT), "close_fds": True, "shell": False,
              "env": spawn_env()}
    if os.name == "nt":
        kwargs["creationflags"] = _DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(argv, **kwargs).pid


def ensure_running() -> tuple[bool, str]:
    """The SessionStart entry point: start a detached daemon unless this lane has
    one. Returns (started, message) and NEVER raises.

    This is the one FAIL-OPEN path in this file (the rest fails safe). Every
    failure here is reported and swallowed, because the session must start even
    when its watchdog will not."""
    try:
        cfg = config()
        if not cfg.get("enabled", True):
            return False, f"{DISABLED} in pipeline.json (supervisor.enabled=false)"
        lane = state.LANE or "default"
        now_ts = time.time()

        kind, _pid, why = owner(now_ts, heartbeat_window(cfg))
        if kind == HELD:
            return False, f"{ALREADY} on lane '{lane}' ({why})"
        if kind == CLAIMING:
            return False, f"supervisor not started on lane '{lane}': {why}"
        if not claim_lock(now_ts):
            return False, (f"supervisor not started on lane '{lane}': another session took "
                           f"the lock first")

        argv = daemon_argv()
        try:
            run_log_dir().mkdir(parents=True, exist_ok=True)
            handle = (run_log_dir() / f"daemon-{int(now_ts)}.log").open("w", encoding="utf-8")
        except OSError as exc:
            release_lock(f"could not open a daemon log: {exc!r}")
            return False, f"supervisor not started: could not open a daemon log ({exc!r})"
        try:
            with handle:
                child = spawn_detached(argv, handle)
        except Exception as exc:
            release_lock(f"spawn failed: {exc!r}")
            return False, f"supervisor not started: {exc!r}. Command was: {argv}"

        write_lock(child, now_ts)
        return True, f"supervisor started detached on lane '{lane}' (pid {child})"
    except Exception as exc:
        return False, f"supervisor not started: {exc!r}"


def release_lock(reason: str) -> None:
    """Give up a claim this process made but could not use."""
    log(f"releasing the lock without a daemon: {reason}")
    try:
        lock_path().unlink()
    except OSError:
        pass


def stop() -> tuple[bool, str]:
    """Stop this lane's supervisor and release the lock, so the next session
    starts a fresh one. The documented command is `--stop`.

    It signals ONLY a pid whose heartbeat was written in the last couple of poll
    intervals, which is a tighter window than the one owner() uses to decide
    whether to START a supervisor, and deliberately so. The two decisions carry
    different risks:

      start: a window too short spawns a second daemon over a live one (a
             suspended laptop stops the heartbeat without stopping the daemon),
             so it is tolerant - HEARTBEAT_STALE, ten minutes by default.
      kill:  a window too long signals whatever now owns a recycled pid, which
             is somebody else's process, so it is strict - two poll intervals.

    A lock is only refreshed by the process that is polling, so "written two
    minutes ago" is evidence about IDENTITY and not merely liveness. It is the
    strongest identity this design has, and the pid alone proves nothing.

    CORRECTING AN EARLIER CLAIM in this file's own history: narrowing the window
    does NOT need an OS lock handle or a process start time. The width is a
    consequence of WHERE the heartbeat is written - poll_loop() writes it once
    per pass, so it can legitimately be one poll interval plus a pass old, and
    the window has to cover that. A heartbeat on its own short timer, decoupled
    from the poll, would narrow this to seconds with no new probe at all.
    The window stays two intervals regardless, because that is the size the
    CURRENT heartbeat needs, and under-sizing it only makes --stop decline to
    signal - the fail-safe direction, and recoverable by hand."""
    lane = state.LANE or "default"
    cfg = config()
    kind, pid, why = owner(time.time(), signal_window(cfg))
    if kind != HELD:
        released = lock_path().exists()
        try:
            lock_path().unlink()
        except OSError:
            released = False
        tail = "; a stale lock was released" if released else ""
        return False, f"no supervisor is running on lane '{lane}' ({why}){tail}"

    try:
        os.kill(pid, signal.SIGTERM)
    except Exception as exc:
        return False, f"could not stop pid {pid} on lane '{lane}': {exc!r}. The lock is untouched."

    deadline = time.time() + STOP_WAIT
    while pid_alive(pid) and time.time() < deadline:
        time.sleep(0.1)
    gone = not pid_alive(pid)
    try:
        lock_path().unlink()
    except OSError:
        pass
    log(f"stopped the supervisor on lane '{lane}' (pid {pid}, exited={gone})")
    return True, (f"stopped the supervisor on lane '{lane}' (pid {pid}), lock released"
                  + ("" if gone else f". Note: pid {pid} had not exited after {STOP_WAIT}s"))


def main() -> int:
    parser = argparse.ArgumentParser(description="External pipeline supervisor")
    parser.add_argument("--once", action="store_true", help="a single pass, then exit")
    parser.add_argument("--status", action="store_true",
                        help="classify and print, take no action (implies --once)")
    parser.add_argument("--interval", type=float, help="override poll_seconds")
    parser.add_argument("--ensure-running", action="store_true",
                        help="start the daemon detached unless this lane already has one "
                             "(the SessionStart hook; always exits 0)")
    parser.add_argument("--stop", action="store_true",
                        help="stop this lane's daemon and release its singleton lock")
    args = parser.parse_args()

    if args.ensure_running:
        state.paths.utf8_stdout()
        # FAIL OPEN, unlike everything else in this file: the session starts
        # whatever happened here, and it says so exactly once. Silence on the
        # happy path is deliberate - stdout is injected into the session's
        # context, and the log file is where the detail belongs.
        started, message = ensure_running()
        log(message)
        # One line, and only when something actually went wrong. "Already
        # running" and "disabled" are the normal not-started outcomes: printing
        # them spends session context on a non-event every single start.
        if not started and not message.startswith((ALREADY, DISABLED)):
            print(f"supervisor: {message}", flush=True)
        return 0

    if args.stop:
        ok, message = stop()
        notify(message)
        return 0 if ok else 1

    cfg = config()
    if args.interval:
        cfg["poll_seconds"] = args.interval
    act = not args.status

    if not cfg.get("enabled", True):
        notify("supervisor is disabled in pipeline.json (supervisor.enabled=false)")
        return 0
    if act and not mode.conveyor_runs():
        notify(f"session mode is '{mode.read()}' - no conveyor runs, so there is nothing to "
               f"supervise. Use --status to look anyway.")
        return 0

    lane = state.LANE or "default"
    # Only the long-running form is a singleton. A single pass (--once,
    # --status) is a look, and a look must never be refused because a daemon
    # happens to be watching the same lane.
    daemon = not (args.once or args.status)
    if daemon:
        kind, held_pid, why = owner(time.time(), heartbeat_window(cfg))
        if kind == HELD and held_pid != os.getpid():
            notify(f"a supervisor already holds lane '{lane}' ({why}). Exiting rather than "
                   f"watching one conveyor twice. Stop it with --stop to replace it.")
            return 4
        # FREE, or the pid-less claim our own launcher made on our behalf: take
        # it and record OUR pid, which is what makes --stop and the next
        # --ensure-running able to find us.
        # The one window this does not close: a hand-started daemon landing
        # inside another launcher's CLAIM_GRACE adopts a claim meant for a
        # different process, and two daemons can result. It takes a manual start
        # timed inside a session start; --stop and a restart clears it.
        write_lock(os.getpid(), time.time())
    owner_pid = claim_owner_session() if daemon else 0

    notify(f"supervisor started on lane '{lane}' (pid {os.getpid()}, "
           f"poll {cfg['poll_seconds']}s, stall {cfg['stall_seconds']}s, "
           f"caps {cfg['max_actions_per_task']}/task and {cfg['max_actions_per_hour']}/hour, "
           f"acting={act}, starting session pid {owner_pid or 'unknown'})")

    try:
        return poll_loop(cfg, args, act, daemon)
    finally:
        if daemon:
            release_lock_if_ours()


def poll_loop(cfg: dict, args, act: bool, daemon: bool = False) -> int:
    """Poll until told otherwise. Exit codes: 0 normal, 2 the pass failed, 3 a
    cap was reached."""
    idle_limit = int(cfg.get("idle_exit_polls", 0) or 0)
    idle_polls = 0
    while True:
        if daemon:
            # Before anything else: do we still hold this lane? Checked every
            # poll, not just at startup, so "one supervisor per lane" is a
            # standing property rather than a start-up test. Two cases:
            #   - the lock is gone: --stop released it (or something did), so
            #     this daemon is no longer wanted and leaves quietly. This is
            #     what makes --stop work even if its signal does not land.
            #   - the lock names another LIVE pid: a launcher decided our lock
            #     had gone stale (a long suspend does that) and started a
            #     replacement. The newcomer keeps the lane; we exit rather than
            #     both of us relaunching the same run.
            held = read_lock()
            if held is None:
                notify("the lock for this lane is gone, so this supervisor is no longer "
                       "the one watching it. Exiting.")
                return 0
            other = int(held.get("pid") or 0)
            if other and other != os.getpid() and pid_alive(other):
                notify(f"lane {state.LANE or 'default'!r} is now held by pid {other}. "
                       f"Exiting rather than watching one conveyor twice.")
                return 4
            # And is there still a conveyor to watch? Re-read every poll for
            # the same reason the lock is: the daemon is DETACHED and outlives
            # the session that started it, so a mode read once at startup goes
            # stale the moment the lane is switched to `talk` or `plan`. Until
            # this was here, a daemon started in `build` kept relaunching build
            # work for a lane that no longer runs any.
            if act and not mode.conveyor_runs():
                notify(f"session mode is now '{mode.read()}' - this lane runs no conveyor, "
                       f"so there is nothing to supervise. Exiting and releasing the lock; "
                       f"the next session start brings a supervisor back.")
                return 0
            # The heartbeat, written before each pass: it is what tells the next
            # launcher that the pid in the lock is still this daemon and not
            # whatever recycled that number. See HEARTBEAT_STALE.
            write_lock(os.getpid(), time.time())
        try:
            result = poll_once(cfg, act=act)
        except Exception as exc:
            # The last line of fail-safe defence: stop, say so, change nothing.
            notify(f"supervisor pass FAILED: {exc!r}. Stopping. Pipeline state is untouched.")
            return 2
        print_pass(result)
        if result["stop"]:
            notify(f"STOPPING: {result['stop']}")
            return 3
        if args.once or args.status:
            return 0

        # Stop on its own rather than sit on the machine forever with nothing to
        # watch, and say so when it does: the next SessionStart starts a fresh
        # one, so exiting costs nothing and an unattended process nobody
        # remembers starting costs confusion later.
        # A poll is idle when no run is in flight: every run is done or parked
        # (blocked, paused, awaiting a human), because a parked run waits for a
        # person and will not change on its own. This is NOT "no events": parked
        # runs still produce one each poll. A genuinely in-flight run resets the
        # counter on every poll, so the limit cannot become a timer on activity.
        idle_polls = 0 if result.get("in_flight") else idle_polls + 1
        if idle_limit and idle_polls >= idle_limit:
            notify(f"nothing in flight for {idle_polls} consecutive polls "
                   f"(idle_exit_polls={idle_limit}). Exiting and releasing the lock - the "
                   f"next session start will start a fresh supervisor.")
            return 0

        try:
            time.sleep(float(cfg["poll_seconds"]))
        except KeyboardInterrupt:
            notify("supervisor stopped by the operator")
            return 0


if __name__ == "__main__":
    sys.exit(main())
