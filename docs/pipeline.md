# Pipeline and approvals

This page explains what you see and what you decide while a task moves through Agentry.

## Table of contents

- [Two pipelines](#two-pipelines)
- [The build pipeline](#the-build-pipeline)
- [The plan pipeline](#the-plan-pipeline)
- [How a checkpoint works](#how-a-checkpoint-works)
- [Where waiting checkpoints show up](#where-waiting-checkpoints-show-up)
- [The three dials](#the-three-dials)
- [Workflow mode: solo or pr](#workflow-mode-solo-or-pr)
- [Swarm](#swarm)
- [Worktrees](#worktrees)
- [Memory between tasks](#memory-between-tasks)
- [When something stops](#when-something-stops)

## Two pipelines

| Pipeline | Used for | Ends with |
|---|---|---|
| `build` | Shipping one task | Code merged into your main branch |
| `plan` | Turning an idea into work | An approved spec, an epic and task files in the backlog |

Both are driven by the same script, `advance.py`, and both advance a stage only when its gate passes. The pipeline never asks you a clarifying question halfway through. All questions are answered in plan mode, before any task is registered for build. Which pipeline a new task follows is set by the mode dial.

## The build pipeline

<p align="center"><a href="assets/build-pipeline.png"><img src="assets/build-pipeline.png" alt="Build pipeline in order: plan, plan-approval (you approve the plan), implement, test, review, ready (you approve the commit), done. Bugfix and techdebt tasks skip the plan and start at implement. A rejected plan returns to plan; a rejected commit returns to implement." width="100%"></a></p>

| Stage | Owner | The gate that must pass | You |
|---|---|---|---|
| `plan` | The task's developer agent | A plan file for this task exists in the plans folder and has real content | |
| `plan-approval` | You | Your recorded approval of the plan | Read the plan and approve or reject it |
| `implement` | Developer agent | Your build command exits 0 | |
| `test` | `qa-engineer` | Your test command exits 0 | |
| `review` | `reviewer`, plus `security-engineer` when relevant | Your lint command exits 0 and every Critical or High finding is closed. The stage is read-only | |
| `ready` | The orchestrator | All gates green, diff prepared | Read `/diff` and approve or reject the commit. Under `assisted`, `auto` and `persistent` this prompt is skipped |
| `done` | Pipeline in `solo` mode, you in `pr` mode | Git confirms the branch is merged | |

The task type decides the first stage. Every type except `bugfix` and `techdebt` starts at `plan`. Those two start at `implement`, with no plan step and no plan approval.

Which command each gate runs is yours to set during onboarding: see [Configuration](configuration.md).

## The plan pipeline

<p align="center"><a href="assets/plan-pipeline.png"><img src="assets/plan-pipeline.png" alt="Plan pipeline in order: formalize (brief written), draft (plan written), plan-review (findings closed), approval (you approve the plan), breakdown (spec and task files written), done." width="100%"></a></p>

| Stage | Owner | Output |
|---|---|---|
| `formalize` | `architect` | A brief: the problem, scope, non-goals and open questions. It waits for your answers |
| `draft` | `architect` | The plan |
| `plan-review` | `reviewer` | A read-only review. Critical and High findings must close before approval |
| `approval` | You | Your approval. One wrong assumption would be copied into every task below it, so this checkpoint is never automatic |
| `breakdown` | `product-manager` | A spec with testable acceptance criteria, then task files in the backlog |
| `done` | | |

A spec cannot be approved while it still lists open questions. Work that spans several tasks needs a spec and an epic. A single feature or bugfix can go straight from a plan to a task.

## How a checkpoint works

A checkpoint is the only place the pipeline stops for you. This is the commit checkpoint:

<p align="center"><a href="assets/commit-approval-sequence.jpg"><img src="assets/commit-approval-sequence.jpg" alt="Commit approval sequence between the Orchestrator, advance.py, your gate command, you, approve.py and the hook. Step 1: the Orchestrator asks advance.py to advance the task. Step 2: advance.py runs the stage gate. Step 3: the gate returns its exit code. Step 4: advance.py reports to the Orchestrator that the task passed and is parked at ready. Step 5: the Orchestrator asks you to approve the commit. Step 6: you answer yes in chat. Step 7: the Orchestrator has approve.py record the approval. Step 8: the Orchestrator runs git commit. Step 9: the hook allows it because the approval exists." width="100%"></a></p>

Three rules sit behind that diagram:

- The model never writes a transition. Only the scripts do, after reading a real exit code.
- A hook denies `git commit` until the approval is recorded, and `git push` until its own approval is recorded. Asking nicely in chat is not enough, because the hook checks the record.
- You can reject at the commit checkpoint. The task returns to `implement` and your comments are attached to it.

## Where waiting checkpoints show up

A run that waits for you (a plan, commit, push or merge approval, or a task that needs an unblock) shows up in three places, so it cannot sit unnoticed. A run you paused does not count: you set it aside.

| Where | What you see | Covers |
|---|---|---|
| Status line | A first segment, `Needs you: 2 (task-0128 plan)`: how many runs wait and the oldest one with its checkpoint. The segment is absent when nothing waits. The rest of the line is coloured `Label: value` fields: `Task: task-0128 +1 (plan-approval)` (the run to look at first, how many others are in flight, its stage and a non-running status), `Owed: commit approval` (only when you owe something), `Lane: web [frontend]` (only off the default lane), then `Mode`, `Approvals` and `Swarm`. Only `Needs you` looks across lanes; `Task`, `Owed` and `Lane` describe this session's lane | `Needs you`: every lane |
| Your next prompt | A short "Harness pipeline reminder" in Claude's context, one line per waiting run (at most 5), asking Claude to raise each as an `AskUserQuestion` card in that turn. Nothing is added when nothing waits | Every lane, main conversation only |
| Dashboard | The "Needs you" list, read-only | Every lane |

The status line needs no setup, although a plugin cannot ship one. On the first session start, and again after each plugin version change, the plugin copies it into your project at `.claude/statusline/` and writes this into your `.claude/settings.local.json` (a `.gitignore` in that folder keeps the copy out of git):

```json
{
  "statusLine": {
    "type": "command",
    "command": "python \"$CLAUDE_PROJECT_DIR/.claude/statusline/status_line.py\""
  }
}
```

The path is the project's own: the command never names the plugin or where it is installed, and `$CLAUDE_PROJECT_DIR` is your project root. The copy carries a `.version` stamp and is replaced when the installed plugin version differs from it (a plugin update), and left alone otherwise. Other keys of `settings.local.json` are kept. The first session that wires it prints one line saying so; the status line shows from the next session start.

To opt out, replace the `statusLine` the plugin wrote in `.claude/settings.local.json` with your own command. The plugin never overwrites or removes a `statusLine` that is not exactly its own, and with one present it copies nothing. A `statusLine` in `.claude/settings.json` also stops the plugin from wiring, but it does not remove ours from `settings.local.json`, and the local file outranks the shared one, so edit the local file. A line you added by hand earlier with the plugin's absolute path counts as your own: delete it to get the auto-wiring. The project-local line shadows a `statusLine` in your user-level `~/.claude/settings.json` inside this project, by design. A settings file that is not valid JSON is left untouched and reported at session start, in the session notice as well as in the context.

The reminder needs no setup: the plugin registers it on `UserPromptSubmit`. Both read the run stores read-only and take about 30 to 45 ms more than starting Python itself. If something goes wrong the reminder adds nothing and the status line falls back to a degraded line (`Task: run.db unreadable` or `pipeline status unavailable`), never an error.

## The three dials

<p align="center"><a href="assets/dials.png"><img src="assets/dials.png" alt="Three dials. Mode: /pipeline-build, /pipeline-plan, /pipeline-talk. Approvals and swarm: arguments of /pipeline-build." width="100%"></a></p>

**Mode** picks the flow.

| Mode | What runs |
|---|---|
| `build` | The build pipeline: `plan`, `plan-approval`, `implement`, `test`, `review`, `ready`, `done` |
| `plan` | The plan pipeline: `formalize`, `draft`, `plan-review`, `approval`, `breakdown`, `done`. No product code is written |
| `talk` | Nothing is registered. Claude answers, investigates and prototypes in scratch space. No task files, no branches, no product edits |

If you ask for an implementation while plan or talk mode is on, Claude says which mode is active and asks before switching.

**Approvals** pick how many checkpoints pass without asking you.

| Level | Take a task | Commit | Push |
|---|---|---|---|
| `manual` | You start each task | You approve | You approve |
| `assisted` | You start each task | Passes unasked | You approve |
| `auto` | Next ready task starts on its own | Passes unasked | You approve |
| `persistent` | Next ready task starts on its own | Passes unasked | Never granted |

In plain terms: `assisted` skips the commit prompt, so you never see the `/diff` step. `auto` skips both the take step and the commit prompt. Use `manual` when you want to read every diff. A push is never automatic.

`persistent` is for a run nobody watches, such as overnight. Claude never asks you a question: it takes the option it recommends and writes the decision to `.agentry/state/decision-journal.md`. Anything that is yours (plan approval, push, abandon, resuming a paused task) waits, and the next ready task starts. The run ends when everything left waits on you, with a short summary. When you are back, switch to `auto` yourself from your own terminal (`! python "<abs path>/approvals.py" auto` in the session; the `!` prefix runs in your own shell, and the summary and the gate message print the exact line with the resolved path): Claude cannot lower the level.

Two checkpoints are never granted by any level: the plan approval, and every push. The shipped configuration lists `push` and `trunk_push` as never granted, so even `auto` stops at a push. Moving a task to `done` and answering planning questions are never automatic either.

**Swarm** is `on` or `off`, default `off`. See [Swarm](#swarm).

## Workflow mode: solo or pr

The `workflow.mode` key in `pipeline.json` says how work reaches your main branch. It is a project setting you choose at onboarding, not a dial.

| Mode | For | After the commit approval |
|---|---|---|
| `pr` | A project with a second person who reviews and merges | You push the branch, with its own approval, and a human opens and merges the pull request |
| `solo` | One author with nobody to hand a pull request to | The pipeline merges locally. The merge still needs a task branch, a run record and an approved commit |

Working alone does not loosen the push rule. A push to the remote needs your explicit approval in chat in both modes. In `solo` mode, publishing the main branch is a one-shot approval that covers exactly one push.

## Swarm

With swarm on, an epic with two or more subtasks registers as one umbrella task. Several agents then work in parallel inside its `implement` stage, and QA runs once after all of them report done. With swarm off, tasks run one at a time. Switch with `/pipeline-build swarm` and `/pipeline-build noswarm`. The protocol is the `swarm` skill.

## Worktrees

Worktrees are a project setting, not a dial. In `pipeline.json`:

```json
"worktrees": { "enabled": false, "max_parallel": 2 }
```

When `enabled` is true, each task gets its own git worktree next to your repository, its gates run there, and up to `max_parallel` tasks can be in an editing stage at once. When it is false, only one task edits at a time. Check the current state with `worktree.py --list`. Swarm umbrellas always stay in the main tree.

## Memory between tasks

A task takes its context from its task file, its spec, the project notes and the memory store. One debt must be paid before the next task starts: the finished task is distilled into lessons and patterns in the project memory, then stamped.

The debt is enforced at registration and by the stop hook. The memory store is queried with the text of the active task and the best matches are added to every agent dispatch.

## When something stops

| What you see | What it means | What to do |
|---|---|---|
| The task is parked at `plan-approval` or `ready` | It is waiting for you | Read the plan or the diff, then approve or reject |
| The task is `blocked` | A gate failed more times than the retry budget (3) | Read the failure, fix the cause or send guidance, then ask Claude to continue |
| A tool call is denied with a message | A hook enforced a rule | See [Troubleshooting](troubleshooting.md) |
| Claude keeps working and does not ask "what next" | The stop hook is driving in-flight work | This is intended. Use `/pipeline-talk` if you want a conversation instead |

To drop a task, tell Claude to abandon it. It closes the run, moves the file to `done/`, touches no git state and owes no memory review.
