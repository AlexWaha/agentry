#!/usr/bin/env python3
"""Record a human checkpoint decision for a task.

The orchestrator runs this only after the User explicitly approves in chat. It
flips the deterministic flag that pretool_gate.py checks before allowing
`git commit` / `git push`. `--reject` sends the task back: to `implement` from
the commit checkpoint, to the plan step while the plan is still unapproved. It
needs `--reason`: the reason is what the event journal records against the
rejection, and a rejection nobody explained cannot be learned from.

A commit approval for a run in its own worktree is bound to the change set the User was
shown (pretool_gate.tree_binding, recorded by advance.py at the commit park): the tree is
read again here, and an approval for a tree that moved since, or that cannot be read, is
refused and nothing is recorded. The hook checks the same binding at the commit and at
merge condition 3.

Trust note: nothing binds this to a real user message; it prevents accidental
skips and out-of-order commits, not a model that deliberately self-approves. The
hard stop is the Stop hook surfacing the diff and parking the task.

CLI:
    python approve.py --task task-NNNN --gate commit
    python approve.py --task task-NNNN --gate push
    python approve.py --task task-NNNN --gate plan
    python approve.py --task task-NNNN --reject --reason "diff touches an unrelated file"
    python approve.py --task task-NNNN --pause "User force majeure: task-NNNN first"
    python approve.py --task task-NNNN --pause "User is leaving" --dirty
    python approve.py --task task-NNNN --resume
    python approve.py --task task-NNNN --abandon --reason "User dropped the work"
    python approve.py --trunk-push [--remote NAME]
    python approve.py --decide --task task-NNNN --question TEXT --option TEXT [--option TEXT ...]
                      --chosen TEXT --why TEXT
    python approve.py --review-round --task task-NNNN --reason "Critical/High findings"

At the `persistent` level (approvals.py) nobody is there to answer. approve.py then
refuses every decision that is the User's (plan, push, trunk push, abandon, resume),
allows `--reject` only against a round recorded with `--review-round` (at most
approvals.REVIEW_ROUND_CAP per task, counted in run.db), and `--decide` appends the
option the orchestrator took to the decision journal. Below `persistent` none of
that applies.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

import approvals
import git_state
import leak_guard
import pretool_gate
import state
import stop_gate
import worktree

REASON_MAX = 500
# Control, format, line and paragraph separator, private use, unassigned and
# surrogate characters: none belongs in text echoed into a later agent's context.
UNSAFE_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp", "Co", "Cn", "Cs"})
REVIEW_STAGE = "review"
TASK_RE = re.compile(r"task-[0-9]{4,}")
OPTION_MAX = 8
PAUSE_CLEAN = "clean"
PAUSE_COMMITTED = "committed"
GIT_TIMEOUT = 20
# Pipeline bookkeeping, not task work: the run store and the task files move
# while a task is being set aside, so they never count as uncommitted work.
BOOKKEEPING_PREFIX = ".agentry/"


def clean_reason(text: str | None) -> str:
    """A reason as it is stored and journaled: control and format characters
    (newlines, escapes, bidi overrides) become spaces and at most REASON_MAX
    characters are kept. The text is echoed into later agents' context, so it
    must be bounded and carry no line breaks or terminal sequences."""
    flat = "".join(" " if unicodedata.category(ch) in UNSAFE_CATEGORIES else ch for ch in text or "")
    return flat.strip()[:REASON_MAX].strip()


def unattended_refusal(what: str) -> str:
    """The refusal text for a decision that is the User's, at the persistent level."""
    return (f"persistent: {what} is the User's decision and is refused while the level is "
            f"persistent. Park the task and take the next ready one. The User switches the "
            f"level back when they are here.")


def users_decision(args: argparse.Namespace) -> str:
    """What `args` asks for when only the User may decide it, else ''."""
    if args.abandon:
        return "abandoning a task"
    if args.resume:
        return "resuming a paused task"
    if args.gate == "plan":
        return "approving a plan"
    if args.gate == "push":
        return "approving a push"
    return ""


def record_decision(args: argparse.Namespace) -> tuple[str, str]:
    """Append one entry to the decision journal. (path, "") on success, ("", error)
    on refusal; every refusal comes before the write."""
    task = args.task or ""
    question, why = clean_reason(args.question), clean_reason(args.why)
    options = [o for o in (clean_reason(o) for o in args.option or []) if o]
    chosen = clean_reason(args.chosen)
    if not TASK_RE.fullmatch(task):
        return "", f"--decide needs --task task-NNNN, got '{task}'"
    if not (question and why and options and chosen):
        return "", ("--decide needs --question, at least one --option, --chosen and --why, "
                    "each non-empty")
    if len(options) > OPTION_MAX:
        return "", f"--decide takes at most {OPTION_MAX} --option values, got {len(options)}"
    if chosen not in options:
        return "", f"--chosen '{chosen}' is not one of the --option values: {options}"
    if approvals.journal_full():
        return "", ("the decision journal is full (1 MiB): nothing more is appended. The User "
                    "archives it. Take the option and carry on")
    lane = f" - lane {state.LANE}" if state.LANE else ""
    listed = "; ".join(f"{i}. {o}" + (" (chosen)" if o == chosen else "")
                       for i, o in enumerate(options, 1))
    approvals.journal_append(
        f"## {state.now()} - {task}{lane} - {question}\n"
        f"- Options: {listed}\n- Chosen: {chosen}\n- Why: {why}")
    return str(approvals.JOURNAL_PATH), ""


def claim_round(conn, task: str, column: str, condition: str, *params) -> bool:
    """Add one to a review counter only while `condition` still holds, in ONE statement,
    and say whether it did. The check and the increment cannot be split by a second
    caller, so the cap holds however many approve.py calls overlap. `column` and
    `condition` are fixed text from this module, never input."""
    cursor = conn.execute(
        f"UPDATE runs SET {column} = {column} + 1, updated = ? WHERE task = ? AND {condition}",
        (state.now(), task, *params))
    conn.commit()
    return cursor.rowcount == 1


def record_review_round(conn, run: dict, reason: str) -> tuple[str, str]:
    """Record that the reviewer's Critical or High findings justify sending the task
    back. (message, "") on success, ("", error) on refusal.

    Only at the persistent level, only for a run at its review stage that is neither
    paused, blocked nor abandoned, only while fewer than REVIEW_ROUND_CAP rounds were
    recorded, and only when the last round was already acted on: a reject spends the
    round it follows."""
    task = run["task"]
    if not approvals.persistent():
        return "", ("--review-round belongs to the persistent level: below it the User sends a "
                    "task back, with --reject")
    if not clean_reason(reason):
        return "", "--review-round needs --reason \"<the Critical/High findings>\""
    if (run["stage"] != REVIEW_STAGE or state.is_paused(run)
            or run.get("stage_status") in (state.ST_BLOCKED, state.ST_ABANDONED)):
        return "", (f"{task} is at '{run['stage']}' ({run.get('stage_status')}): a review round "
                    f"is recorded for a live run at '{REVIEW_STAGE}'")
    rounds, sent = int(run.get("review_rounds") or 0), int(run.get("review_sent_back") or 0)
    if rounds >= approvals.REVIEW_ROUND_CAP:
        return "", (f"{task} already used its {approvals.REVIEW_ROUND_CAP} review rounds. Park "
                    f"it for the User: approve.py --task {task} --pause \"<why>\" (add --dirty "
                    f"while the tree holds uncommitted work)")
    if sent < rounds:
        return "", (f"{task} has a recorded review round that was not acted on yet: send the "
                    f"task back with --reject --reason before recording another")
    if not claim_round(conn, task, "review_rounds",
                       "review_rounds < ? AND review_sent_back >= review_rounds",
                       approvals.REVIEW_ROUND_CAP):
        return "", f"the review rounds of {task} changed while this call ran: read them again"
    return (f"review round {rounds + 1} of {approvals.REVIEW_ROUND_CAP} recorded for {task}. "
            f"Now: approve.py --task {task} --reject --reason \"<why>\""), ""


def trunk_name() -> str:
    """The configured trunk, with the template placeholder resolved - the same
    reader the leak guard compares against (leak_guard.trunk_name)."""
    return leak_guard.trunk_name()


def record_trunk_push(remote: str = pretool_gate.TRUNK_PUSH_DEFAULT_REMOTE) -> int:
    """Record the User's approval to publish the trunk once, to `remote`.

    The remote is part of the approval: a push of the trunk to any other remote
    name or URL is a different push and does not spend or use it.

    Solo mode only. In `pr` mode the trunk is reached by a pull request, so a
    marker there would be an approval for a step that has no legitimate
    spelling - it is refused at write time rather than written and ignored."""
    mode = pretool_gate.workflow_mode()
    if mode != pretool_gate.WORKFLOW_SOLO:
        print(json.dumps({"error": (
            f"workflow mode is '{mode}' - a push to the trunk is refused there in every "
            f"case, because the trunk is reached by a pull request. Only "
            f"'{pretool_gate.WORKFLOW_SOLO}' mode can publish the trunk by push.")}))
        return 2
    trunk = trunk_name()
    if trunk not in pretool_gate.PUSH_PROTECTED_ALWAYS:
        print(json.dumps({"error": (
            f"the configured trunk is '{trunk}', and the gate grants this approval for "
            f"{' / '.join(pretool_gate.PUSH_PROTECTED_ALWAYS)} only. Writing the marker "
            f"would record an approval no push can ever use.")}))
        return 2
    if not remote.strip() or remote != remote.strip() or remote.startswith("-"):
        print(json.dumps({"error": f"'{remote}' is not a remote name the gate can match: give "
                                   f"the remote exactly as the push command will name it."}))
        return 2
    path = pretool_gate.trunk_push_marker_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "trunk": trunk,
        "remote": remote,
        "lane": state.LANE,
        "approved": datetime.now(timezone.utc).isoformat(),
    }), encoding="utf-8")
    state.emit("approved", "", outcome="trunk_push", detail={"trunk": trunk, "remote": remote})
    print(json.dumps({"ok": True, "message": (
        f"trunk push approved - ONE push to '{trunk}' on remote '{remote}' is now permitted "
        f"in lane '{state.LANE or 'default'}'; that push consumes the approval."),
        "marker": str(path)},
        indent=2))
    return 0


def _git(repo: Path, *args: str) -> tuple[int, str]:
    """(exit code, stdout) of one git call. Unlike git_state._git the output is
    NOT stripped: the first `status --porcelain` line starts with a space."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, encoding="utf-8",
            errors="replace", timeout=GIT_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return 1, ""
    return proc.returncode, proc.stdout


def assess_pause(task: str, dirty: bool = False) -> tuple[str, str]:
    """(kind, problem) for setting `task` aside.

    `problem` is non-empty when the pause must be refused: uncommitted work in a
    repo the task lives in, or a git state this cannot read (a pause that cannot
    show the tree is clean would be a guess). Otherwise `kind` is PAUSE_COMMITTED
    when the task's branch already carries commits beyond the trunk, and
    PAUSE_CLEAN when it carries none - the two cases a later reader must be able
    to tell apart ("nothing to commit" versus "forgot to commit").

    With `dirty` the roles of the tree swap: uncommitted work is what the caller
    asked to record, so it is accepted and the kind is state.PAUSE_DIRTY, while a
    tree with no uncommitted work is the refusal (the record would say something
    false; a plain pause fits). An unreadable git state is a refusal either way.

    A task that lives in a worktree is read THERE. Its tree being MISSING or
    INVALID is a refusal, never a fall back to `src/`: the clean `src/` checkout
    would answer "nothing to commit" for work it cannot see."""
    kind = PAUSE_CLEAN
    broken = worktree.status(task)
    if broken in (worktree.STATUS_MISSING, worktree.STATUS_INVALID):
        return "", (f"the worktree of {task} is {broken}, so it cannot be shown that {task} "
                    f"has no uncommitted work. Repair it first: python "
                    f"\"$AGENTRY_ROOT/tools/pipeline/worktree.py\" --repair --task {task}")
    for repo in git_state.work_trees_for_task(task) or [state.ROOT]:
        code, out = _git(repo, "status", "--porcelain")
        if code != 0:
            return "", (f"the git state of {repo} could not be read, so it cannot be shown "
                        f"that {task} has no uncommitted work")
        changed = [path for path in (line[3:].split(" -> ")[-1].strip('"')
                                     for line in out.splitlines() if line.strip())
                   if not path.replace("\\", "/").startswith(BOOKKEEPING_PREFIX)]
        if changed and dirty:
            kind = state.PAUSE_DIRTY
            continue
        if changed:
            shown = ", ".join(changed[:5]) + (f" (+{len(changed) - 5} more)" if len(changed) > 5 else "")
            return "", (f"{task} has uncommitted work in {repo}: {shown}. Commit it first - "
                        f"force-majeure step 1 in rules/orchestration.md (the User's declaration "
                        f"is the commit approval: approve.py --task {task} --gate commit) - then "
                        f"pause again.")
        ref = git_state.branch_for(repo, task)
        if not ref:
            continue
        code, count = _git(repo, "rev-list", "--count", f"{git_state.trunk(repo)}..{ref}")
        if code != 0 or not count.strip().isdigit():
            return "", (f"the commits of {ref} in {repo} could not be counted, so the pause "
                        f"record could not say whether {task} has any")
        if int(count) > 0 and kind != state.PAUSE_DIRTY:
            kind = PAUSE_COMMITTED
    if dirty and kind != state.PAUSE_DIRTY:
        return "", (f"{task} has no uncommitted work, so a dirty pause would record something "
                    f"false. Pause it without --dirty: approve.py --task {task} --pause "
                    f"\"<why>\".")
    return kind, ""


def pause_run(conn, run: dict, reason: str, dirty: bool = False) -> tuple[str, str]:
    """Set a run aside. (message, "") on success, ("", error) on refusal.

    Touches stage_status and the three pause columns only: `stage`, `retries`,
    `continuations` and every approval flag are left exactly as they are, so a
    task paused after its commit checkpoint is not asked to re-earn it and one
    paused before it does not look approved. `dirty` is the pause for a tree that
    holds uncommitted work (see assess_pause); the edits stay where they are."""
    task = run["task"]
    reason = clean_reason(reason)
    if not reason:
        return "", "a pause needs a reason, so a later reader can tell a preemption from a failure"
    if run["stage"] == "done":
        return "", f"{task} is already done - there is nothing to pause."
    if state.is_paused(run):
        return "", (f"{task} is already paused ({run.get('pause_kind')}: "
                    f"{run.get('pause_reason')}).")
    kind, problem = assess_pause(task, dirty)
    if problem:
        return "", problem
    state.set_fields(conn, task, stage_status=state.ST_PAUSED,
                     paused_status=run["stage_status"] or state.ST_IN_PROGRESS,
                     pause_reason=reason, pause_kind=kind)
    stop_gate.clear_stop_repeats()
    if kind == state.PAUSE_DIRTY:
        return (f"{task} paused at '{run['stage']}' with uncommitted work: the edits, the stage, "
                f"the retries and the approvals are untouched. It is no longer driven but it "
                f"still holds the working tree, so nothing else starts on top of it. "
                f"Resume: approve.py --task {task} --resume."), ""
    detail = ("it has no commits and no edits - nothing was written yet" if kind == PAUSE_CLEAN
              else "its branch carries commits and the tree is clean")
    return (f"{task} paused at '{run['stage']}': {detail}. It is no longer driven and does "
            f"not hold the working tree. Resume: approve.py --task {task} --resume."), ""


def resume_run(conn, run: dict) -> tuple[str, str]:
    """Bring a paused run back at the stage it was set aside at. (message, "") on
    success, ("", error) on refusal. `retries`, `continuations` and the approval
    flags are untouched."""
    task = run["task"]
    if not state.is_paused(run):
        return "", f"{task} is not paused (stage_status={run['stage_status']})."
    pipeline = state.load_pipeline()
    which = state.run_pipeline(run)
    slots = stop_gate.parallel_slots()
    umbrella = run.get("umbrella") == "true"
    in_tree = slots > 1 and bool(run.get("worktree"))
    if slots > 1 and (in_tree or umbrella):
        # A run in its own worktree takes a SLOT back, whatever its stage, and the
        # slots are the limit; it never competes for the `src/` checkout. An
        # umbrella has no tree and holds `src/` itself, so it is exclusive in both
        # directions: it does not resume beside a tree run, and a tree
        # run does not resume beside it. Doubt about the live set is "not now".
        try:
            rows = worktree.live()
            used = stop_gate.slots_in_use(slots)
            if in_tree and run.get("pause_kind") == state.PAUSE_DIRTY:
                used -= 1  # its own tree is already counted; resuming takes nothing more
        except Exception:
            return "", (f"the task slots could not be read, so {task} was not resumed. "
                        f"Retry once the run store is readable.")
        trees = ", ".join(r["task"] for r in rows if r.get("worktree") and not r.get("umbrella"))
        if umbrella and used > 0:
            return "", (f"{task} is an umbrella and runs in the checkout itself, so it cannot "
                        f"resume while task worktrees are in use ({trees or 'unknown'}). "
                        f"Finish or pause them first, then resume {task}.")
        if not umbrella:
            others = ", ".join(r["task"] for r in rows if r.get("umbrella"))
            if others:
                return "", (f"{others} is a swarm umbrella running in the checkout itself, so "
                            f"{task} cannot take a slot beside it. Finish or pause {others} "
                            f"first, then resume {task}.")
            if used >= slots:
                return "", (f"all {slots} task slots are in use ({trees or 'unknown'}), so {task} "
                            f"cannot take one back. Finish or pause one of them first, then "
                            f"resume {task}.")
    if not in_tree and run["stage"] in state.editing_stages(pipeline, which):
        for other in state.all_runs(conn):
            # With several slots a task in its own worktree is no rival for the
            # checkout a legacy run takes; with one slot, every task is.
            if slots > 1 and other.get("worktree"):
                continue
            if other["task"] == task or other["stage"] == "done":
                continue
            # A run paused dirty has its edits in the checkout at whatever stage it sits
            # (stop_gate.holds_tree), and it is paused already, so the way out is to
            # resume or abandon it.
            if other.get("pause_kind") == state.PAUSE_DIRTY and state.is_paused(other):
                return "", (f"{other['task']} is paused with uncommitted work in the checkout "
                            f"('{other['stage']}'). Resume or abandon {other['task']} first, "
                            f"then resume {task}.")
            if (not state.is_paused(other)
                    and other["stage"] in state.editing_stages(pipeline, state.run_pipeline(other))):
                return "", (f"{other['task']} holds an editing stage ('{other['stage']}'), and at "
                            f"most one task may. Finish or pause {other['task']} first, then "
                            f"resume {task}.")
    restored = run.get("paused_status") or state.ST_IN_PROGRESS
    # An approval flag on a run that has not reached its checkpoint can only be
    # the force-majeure commit approval (a normal one is recorded AT the
    # checkpoint). Left set, the finished work would skip the User's read of the
    # diff, so it is cleared here. A run paused at a checkpoint keeps its flags.
    stale = {}
    if (run["stage"] in state.editing_stages(pipeline, which)
            and run["stage"] not in state.checkpoint_stages(pipeline, which)):
        stale = {f: 0 for f in ("commit_approved", "push_approved") if run[f]}
        if "commit_approved" in stale:
            stale["approved_tree"] = ""
    state.set_fields(conn, task, stage_status=restored, paused_status="", pause_reason="",
                     pause_kind="", **stale)
    stop_gate.clear_stop_repeats()
    note = (f" Cleared {', '.join(stale)}: it was recorded before the checkpoint, so the "
            f"finished work needs its own approval." if stale else "")
    return (f"{task} resumed at '{run['stage']}' (status {restored}); retries and "
            f"continuations were kept.{note} Re-run advance.py when the stage work is "
            f"done."), ""


def live_dependents(task: str) -> list[str]:
    """Backlog tasks whose `depends_on:` names `task`, sorted. Empty on any error."""
    found: list[str] = []
    try:
        for path in sorted(state.TASK_DIRS["backlog"].glob("task-*.md")):
            head = stop_gate.frontmatter(path.read_text(encoding="utf-8", errors="replace"))
            raw = stop_gate.DEPENDS_RE.search(head)
            if raw and task in stop_gate.TASK_ID_RE.findall(raw.group(1)):
                found.append(path.stem)
    except OSError:
        pass
    return found


def abandon_run(conn, run: dict, reason: str) -> tuple[str, str]:
    """Retire a run on the User's decision, without a merge. (message, "") on success,
    ("", error) on refusal; every refusal comes before any write.

    The run goes to stage `done` with stage_status `abandoned`, the task file moves
    to done/ stamped `abandoned: <reason>`, and the commit, push and plan approvals
    are cleared (the gates read them; an abandoned run must not leave a standing
    permission). A run parked at `done` awaiting its merge (file still in active/)
    can be abandoned; a merged one cannot. No git command runs here - the branch,
    its commits and the working tree stay for the User to deal with."""
    task = run["task"]
    reason = clean_reason(reason)
    if not reason:
        return "", "--abandon needs --reason \"<why>\": the journal records why the work was dropped"
    if run["stage"] == "done" and run.get("awaiting_human") != "merge":
        how = "already abandoned" if run.get("stage_status") == state.ST_ABANDONED else "already merged"
        return "", f"{task} is {how} - there is nothing to abandon."
    if state.task_dir(task) in ("backlog", "active") and not state.move_task(
            task, "done", abandoned=reason):
        return "", (f"{task}.md could not be moved to tasks/done/: a different file already sits "
                    f"there. Compare the two and remove one by hand, then abandon again.")
    state.set_fields(conn, task, stage="done", stage_status=state.ST_ABANDONED,
                     awaiting_human="", paused_status="", pause_reason="", pause_kind="",
                     commit_approved=0, push_approved=0, plan_approved=0, approved_tree="",
                     abandon_reason=reason, event="abandoned", reason=reason)
    dependents = live_dependents(task)
    after = (f"Dependents are ready at once: {', '.join(dependents)} (at the auto level they "
             f"start unattended)." if dependents else "No backlog task depends on it.")
    return (f"{task} abandoned at '{run['stage']}': the run is closed and its file is in "
            f"tasks/done/. Git was not touched: the branch, its commits and the working tree "
            f"are left as they were - clean the tree before the next task. {after}"), ""


def reject_target(pipeline: dict, run: dict) -> tuple[str, bool]:
    """(stage a rejected run goes back to, whether its plan approval is cleared).

    Every flow sends a rejection to its first stage and clears the plan approval,
    with one exception that exists for the build flow's plan step: a
    build run that is already PAST its plan checkpoint was rejected on its code,
    at the commit checkpoint, not on its plan. It goes to the stage after the
    checkpoint (`implement`) and keeps the approval, so the User is not asked to
    sign the same approach twice. A run still in the plan phase stays there and
    loses nothing but the plan. A flow without a plan checkpoint, or a stage the
    config no longer knows, takes the old answer."""
    which = state.run_pipeline(run)
    names = state.stage_names(pipeline, which)
    gate = pretool_gate.plan_checkpoint_index(pipeline, which)
    if which != state.BUILD or gate is None or run["stage"] not in names:
        return names[0], True
    if names.index(run["stage"]) <= gate:
        return names[0], True
    return (names[gate + 1] if gate + 1 < len(names) else names[0]), False


def commit_binding(run: dict) -> tuple[dict, str]:
    """({"approved_tree": binding}, "") to record with the commit approval of a run that
    works in a worktree, ({}, "") for one that does not, ({}, refusal) when the approval
    must not be recorded.

    The binding is the change set the User is approving. advance.py recorded the one it
    showed at the commit park; the tree is read again now, and an approval is recorded
    only when it is still that one (a run approved with no park behind it, force majeure,
    has nothing stored and takes the fresh value). A tree that cannot be read records
    nothing: an unbound approval is never written."""
    task = run["task"]
    if not run.get("worktree"):
        return {}, ""
    try:
        current = pretool_gate.task_binding(task)
    except Exception as exc:
        return {}, (f"the change set of the worktree of {task} cannot be read ({exc}), so the "
                    f"approval was not recorded: an approval that is not bound to a tree is "
                    f"never written. Repair the tree, then approve again.")
    stored = str(run.get("approved_tree") or "")
    if stored and stored != current:
        return {}, (f"the tree of {task} changed after the diff was shown (change set "
                    f"{stored[:12]}, now {current[:12]}), so the approval was not recorded. "
                    f"Re-run advance.py --task {task} to surface the diff again, then approve.")
    return {"approved_tree": current}, ""


def main() -> int:
    parser = argparse.ArgumentParser(description="Record a checkpoint decision")
    parser.add_argument("--task")
    parser.add_argument("--gate", choices=list(approvals.APPROVAL_FIELD))
    parser.add_argument("--reject", action="store_true",
                        help="send the task back (implement, or plan while the plan is "
                             "unapproved), clearing approvals")
    parser.add_argument("--reason", metavar="TEXT",
                        help="with --reject or --abandon: why the User sent the task back or "
                             "dropped it (required); "
                             "recorded in the event journal, capped at 500 characters, "
                             "control characters become spaces")
    parser.add_argument("--pause", metavar="REASON",
                        help="set the task aside (User force majeure): refused while it has "
                             "uncommitted work; records REASON and whether it had commits")
    parser.add_argument("--dirty", action="store_true",
                        help="with --pause: the User is leaving and the tree holds uncommitted "
                             "work; the run is set aside with its edits, stage and approvals "
                             "untouched, and still holds the working tree. Refused on a clean tree")
    parser.add_argument("--resume", action="store_true",
                        help="bring a paused task back at the stage it was paused at")
    parser.add_argument("--abandon", action="store_true",
                        help="retire the task without a merge (User decision): run closed, file "
                             "moved to done/, git untouched; needs --reason")
    parser.add_argument("--decide", action="store_true",
                        help="append the option taken instead of asking to the decision "
                             "journal; needs --task, --question, --option (repeatable), "
                             "--chosen and --why")
    parser.add_argument("--question", metavar="TEXT", help="with --decide: the question")
    parser.add_argument("--option", action="append", metavar="TEXT",
                        help="with --decide: one option; repeat it for each")
    parser.add_argument("--chosen", metavar="TEXT",
                        help="with --decide: the option taken, equal to one --option")
    parser.add_argument("--why", metavar="TEXT", help="with --decide: why it was taken")
    parser.add_argument("--review-round", action="store_true",
                        help="persistent level only: record that the reviewer's Critical/High "
                             "findings justify sending the task back (needs --reason); at "
                             "most 2 per task. --reject follows")
    parser.add_argument("--trunk-push", action="store_true",
                        help="solo mode only: allow ONE push of the trunk to the remote")
    parser.add_argument("--remote", default=pretool_gate.TRUNK_PUSH_DEFAULT_REMOTE,
                        help="with --trunk-push: the remote name the push will use "
                             "(default origin); a push naming another remote or a URL is refused")
    args = parser.parse_args()

    if args.trunk_push:
        if approvals.persistent():
            print(json.dumps({"error": unattended_refusal("publishing the trunk")}))
            return 2
        return record_trunk_push(args.remote)
    if not args.task:
        print(json.dumps({"error": "need --task task-XXXX (or --trunk-push)"}))
        return 2

    if args.decide:
        if (args.reject or args.gate or args.abandon or args.resume or args.review_round
                or args.pause is not None):
            print(json.dumps({"error": "--decide stands alone: combine it with none of --gate, "
                                       "--reject, --review-round, --pause, --resume, --abandon"}))
            return 2
        path, err = record_decision(args)
        print(json.dumps({"error": err} if err else {"ok": True, "journal": path}))
        return 2 if err else 0

    refused = users_decision(args) if approvals.persistent() else ""
    if refused:
        print(json.dumps({"error": unattended_refusal(refused)}))
        return 2

    if args.abandon and (args.reject or args.gate or args.pause is not None or args.resume
                         or args.dirty):
        print(json.dumps({"error": "--abandon stands alone: combine it with none of --gate, "
                                   "--reject, --pause, --dirty, --resume"}))
        return 2

    conn = state.connect()
    run = state.get_run(conn, args.task)
    if run is None:
        conn.close()
        print(json.dumps({"error": f"no active run for {args.task}"}))
        return 1

    if run.get("stage_status") == state.ST_ABANDONED and (args.reject or args.gate):
        conn.close()
        print(json.dumps({"error": f"{args.task} was abandoned - it takes no further decision."}))
        return 2

    if args.abandon:
        msg, err = abandon_run(conn, run, args.reason)
        if err:
            conn.close()
            print(json.dumps({"error": err}))
            return 2
        run = state.get_run(conn, args.task)
        conn.close()
        print(json.dumps({"ok": True, "message": msg, "run": run}, indent=2))
        return 0

    if args.review_round:
        if args.reject or args.gate or args.pause is not None or args.dirty:
            conn.close()
            print(json.dumps({"error": "--review-round stands alone: combine it with none of "
                                       "--gate, --reject, --pause, --dirty"}))
            return 2
        msg, err = record_review_round(conn, run, args.reason)
        if err:
            conn.close()
            print(json.dumps({"error": err}))
            return 2
        conn.close()
        print(json.dumps({"ok": True, "message": msg}))
        return 0

    if args.dirty and args.pause is None:
        conn.close()
        print(json.dumps({"error": "--dirty goes with --pause \"<why>\" and nothing else"}))
        return 2

    if args.pause is not None or args.resume:
        if args.reject or args.gate or (args.pause is not None and args.resume):
            conn.close()
            print(json.dumps({"error": "--pause and --resume stand alone: combine neither "
                                       "with each other, --gate nor --reject"}))
            return 2
        msg, err = (resume_run(conn, run) if args.resume
                    else pause_run(conn, run, args.pause, args.dirty))
        if err:
            conn.close()
            print(json.dumps({"error": err}))
            return 2
        run = state.get_run(conn, args.task)
        conn.close()
        print(json.dumps({"ok": True, "message": msg, "run": run}, indent=2))
        return 0

    if args.reject:
        reason = clean_reason(args.reason)
        if not reason:
            conn.close()
            print(json.dumps({"error": "--reject needs --reason \"<why>\": the reason is "
                                       "recorded against the rejection, and a task sent back "
                                       "without one cannot be learned from"}))
            return 2
        # The run's own flow: a rejected plan goes back to its first planning
        # stage, not to the build flow's `implement`.
        first, clear_plan = reject_target(state.load_pipeline(), run)
        plan_reset = {"plan_approved": 0} if clear_plan else {}
        if approvals.persistent():
            # The orchestrator's own reject: only a live run at its review stage, and it
            # spends the review round it recorded. A pause, a block, a plan checkpoint or
            # a finished run is the User's to reopen.
            rounds = int(run.get("review_rounds") or 0)
            sent = int(run.get("review_sent_back") or 0)
            problem = ""
            if (run["stage"] != REVIEW_STAGE or state.is_paused(run)
                    or run.get("stage_status") == state.ST_BLOCKED):
                problem = (f"{args.task} is at '{run['stage']}' ({run.get('stage_status')}), "
                           f"and only a live run at '{REVIEW_STAGE}' is sent back this way. "
                           f"Park the task for the User with --pause instead.")
            elif sent >= rounds:
                problem = (f"--reject needs a recorded review round, and {args.task} has none "
                           f"open ({rounds} of {approvals.REVIEW_ROUND_CAP} used). Record one "
                           f"with --review-round --reason \"<the Critical/High findings>\", or "
                           f"park the task for the User with --pause.")
            elif not claim_round(conn, args.task, "review_sent_back",
                                 "review_sent_back < review_rounds"):
                problem = (f"the review rounds of {args.task} changed while this call ran: "
                           f"read them again.")
            if problem:
                conn.close()
                print(json.dumps({"error": f"persistent: {problem}"}))
                return 2
        state.set_fields(conn, args.task, stage=first, stage_status=state.ST_IN_PROGRESS,
                         awaiting_human="", commit_approved=0, push_approved=0, approved_tree="",
                         **plan_reset,
                         retries=0, continuations=0,
                         paused_status="", pause_reason="", pause_kind="",
                         event="rejected", reason=reason)
        msg = f"rejected - {args.task} sent back to '{first}'."
    elif args.gate in approvals.APPROVAL_FIELD and run[approvals.APPROVAL_FIELD[args.gate]]:
        # Recorded once, durably. A second call changes nothing, so a repeated
        # approval cannot be mistaken for a second decision.
        msg = f"{args.gate} already approved for {args.task} - nothing to do."
    elif args.gate == "commit":
        bound, refusal = commit_binding(run)
        if refusal:
            conn.close()
            print(json.dumps({"error": refusal}))
            return 2
        state.set_fields(conn, args.task, commit_approved=1, **bound)
        msg = (f"commit approved for {args.task} - git commit now permitted"
               + (f", bound to change set {bound['approved_tree'][:12]}." if bound else "."))
    elif args.gate == "push":
        state.set_fields(conn, args.task, push_approved=1)
        msg = f"push approved for {args.task} - git push now permitted."
    elif args.gate == "plan":
        state.set_fields(conn, args.task, plan_approved=1)
        msg = (f"plan approved for {args.task} - edits outside .agentry/ are allowed again. "
               f"Re-run advance.py and the run leaves its approval stage.")
    else:
        conn.close()
        print(json.dumps({"error": "need --gate commit|push|plan or --reject"}))
        return 2

    run = state.get_run(conn, args.task)
    conn.close()
    print(json.dumps({"ok": True, "message": msg, "run": run}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
