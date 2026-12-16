---
name: pipeline
description: Semantics of the pipeline dials (mode, approval level, swarm flag) and the /pipeline-* command family. Use when the User asks to switch mode, approvals or swarm, or types "/pipeline", "переключи режим", "смени уровень одобрения", "включи swarm", "давай обсудим", "просто поговорим".
---

# Pipeline dials and commands

This skill and the `pipeline-*` command skills belong to this project and are
edited here. Project commands and paths live in the adapter
`.claude/pipeline-adapter.md`.

## Three dials

| Dial | Values | Meaning |
|---|---|---|
| mode | `build`, `plan`, `talk` | which flow runs: implementation, design (brief, plan, spec, task files; no product code), or plain discussion (nothing tracked) |
| approvals | `manual`, `assisted`, `auto`, `persistent` | how many checkpoints the User must still answer (default grants below) |
| swarm | `on`, `off` | build only: `on` runs each epic as a parallel agent swarm (`${CLAUDE_PLUGIN_ROOT}/skills/swarm/SKILL.md`), `off` runs one task at a time |

Default grants per approval level (what passes WITHOUT asking the User):

| Level | Take a task | Commit | Push |
|---|---|---|---|
| `manual` | no | no | no |
| `assisted` | no | yes | no |
| `auto` | yes | yes | yes, work branch only, unless `approvals_never_granted` lists it |
| `persistent` | yes | yes | never |

`manual` grants nothing. `assisted` grants the commit only and does not take the
next task. `auto` grants take and commit, and the push of the work branch unless
`pipeline.json` `approvals_never_granted` lists it; the shipped config lists
`push` and `trunk_push`, so no level grants them and `auto` stops at the push.
Subagent Write/Edit and explicit-path shell writes to that file are denied;
cd-relative and interpreter writes are not covered.

`persistent` is for a run nobody watches: it grants what `auto` grants and never the
push, the gate refuses `AskUserQuestion` (the recommended option is taken and recorded
in `.agentry/state/decision-journal.md`), `approve.py` refuses plan approval, push,
trunk push, abandon and resume, and the Stop hook keeps taking ready tasks until
every run left waits on the User. Only the User steps back in, from their own
terminal (`! python "<abs path>/approvals.py" auto`, run by the `!` prefix in the User's
own shell, so the gate does not see it): the gate refuses the model any change of the
level while it is `persistent`, and its deny prints the exact line with the resolved path.
Details: "The persistent level" in `rules/orchestration.md`.

Push to the main branch is never granted at any level. Only the project config
can allow it (adapter key `push_to_main`, default forbidden), and the hooks
enforce it. In `solo` mode (`workflow.mode`) the merge into main happens locally
after the commit approval; there is no push step.
Trunk-based projects (adapter key `trunk_based`) commit and push on the main branch; the hooks take the task from the single active run and apply the same commit and push approvals, denying when zero or several runs are active.

Adapter key `approvals_grants` names the config that lists checkpoints never
granted at any level, enforced in code. Never answered by any level: planning
questions and moving a task to done. Merging into main needs the User unless the
adapter defines a local merge mode (e.g. `solo`) and its trigger.

All three dials persist across sessions until changed; the SessionStart hook
prints any non-default value.

## Commands

Four commands, one per flow, plus the dial arguments of the build command. A dial
with no argument keeps its value.

| Command | Sets |
|---|---|
| `/pipeline-show` | nothing, prints all three |
| `/pipeline-plan`, `/pipeline-talk` | mode |
| `/pipeline-build [manual\|assisted\|auto\|persistent] [swarm\|noswarm]` | mode build; an approval level argument sets approvals, `swarm` / `noswarm` sets the swarm flag on / off |

An invalid argument changes nothing: the command names it and lists the valid ones.

After any switch, run the adapter's `show` and report the state in one line.

## Worktrees (config, not a dial)

Parallel tasks are switched by `pipeline.json` `worktrees`, not by a command:
`{"enabled": false, "max_parallel": 2}`. It is independent of the three dials and
applies to the `build` flow only. With `enabled` true, `advance.py` registers each
non-umbrella task into its own git worktree (`<repo path>-wt/<task>`, branch
`<type>/<task>`), its gates run there, and up to `max_parallel` tasks hold an
editing stage at once (the swarm dial's umbrellas and any run registered before the
flag stay in `src/` and exclusive). Every dispatch for such a task starts with
`Task worktree: task-NNNN` and carries the `Worktree:` guidance line that
`advance.py` prints. Read the current state with
`python "${CLAUDE_PLUGIN_ROOT}/tools/pipeline/worktree.py" --list`. Rules,
rollout and rollback: "Parallel tasks in worktrees" in `rules/orchestration.md`.

## Behaviour per mode

- **build**: drive the build flow through the project's gated scripts; with swarm on follow the swarm skill, with swarm off one task at a time. The build flow is `plan -> plan-approval -> implement -> test -> review -> ready -> done`; every type except those in `skip_for_types` (`bugfix`, `techdebt`) starts at `plan` and needs the User's plan approval (`approve.py --gate plan`) before any edit outside `.agentry/`, while `bugfix` and `techdebt` start at `implement`.
- **abandon** (inside build): when the User drops a task, after a card, run `approve.py --task T --abandon --reason "<why>"`. It closes the run as done/abandoned, moves the file to `done/`, touches no git and owes no memory stamp. Details: "Abandon" in `rules/orchestration.md`.
- **plan**: gated design flow; task files land in the backlog; no product code.
- **talk**: answer, investigate, prototype in scratch; no task files, no branches, no product edits. Offer to capture anything worth keeping.

When the User asks to implement something while `plan` or `talk` is active, say which mode is on and ask before switching. Safety gates stay on in every mode: no push to protected branches, no destructive commands, no AI attribution, no em dash.
