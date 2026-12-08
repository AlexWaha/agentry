# Architecture

**Date:** 2026-10-16
**Author:** technical-writer (task-0052, swarm task-0118; task-0132; task-0038), senior-backend-dev (task-0140)
**Status:** Draft
**Version:** 2.3

Agentry has no application layers (no controllers, services or models) and no
request cycle. Its architecture is the set of scripts that sit between the
User's instruction and the model's next tool call. This file describes the tree
as it is. Product context is in `project-context.md`; commands and versions are
in `stack.md`.

## Table of contents

- [Project structure](#project-structure)
- [Modules](#modules)
- [Data flow](#data-flow)
- [Dependency rules](#dependency-rules)
- [Where new code goes](#where-new-code-goes)
- [State and storage](#state-and-storage)
- [Conventions that bind every script](#conventions-that-bind-every-script)
- [Cross-check against the memory store](#cross-check-against-the-memory-store)
- [Version history](#version-history)

## Project structure

```
src/                              # git repository root; commands run here
├── .claude/                      # project side of the harness: stays in each adopting project
│   ├── CLAUDE.md                 # orchestrator doc and team roster
│   ├── settings.json             # permissions, env, claudeMdExcludes
│   ├── agents/                   # 31 agent definitions (profile: dev, docs, readonly)
│   ├── rules/                    # policy the hooks enforce
│   ├── pipeline-adapter.md       # project values for the swarm skill
│   └── skills/verify/            # the one skill that stays project-side
├── plugin/                       # the plugin root: ${CLAUDE_PLUGIN_ROOT}, $AGENTRY_ROOT
│   ├── .claude-plugin/           # plugin.json
│   ├── hooks/                    # hooks.json (every hook registration)
│   ├── skills/                   # procedures agents invoke
│   └── tools/                    # all executable code, stdlib only
│       ├── payload.py            # measures what a dispatch costs
│       ├── pipeline/             # stage machine, gates, run state, supervisor
│       ├── hooks/                # session, rule-injection and notice hooks
│       ├── memory/               # memory store CLI, injection, sync
│       ├── dashboard/            # read-only web dashboard server (stdlib) and its committed dist/
│       ├── setup/                # onboarding, fleet and repo-scan scripts
│       └── tests/                # unittest suite (one test_*.py per concern)
├── .agentry/                     # the project's own work product
│   ├── pipeline.json             # declarative stage machine and gate config
│   ├── project/                  # this overlay
│   ├── tasks/                    # backlog/, active/, done/, handoffs/, epics/, swarm/
│   ├── specs/  plans/            # approved specs and per-task plans
│   ├── memory/                   # memory.db (gitignored)
│   └── state/                    # run.db and lane files (gitignored, never edited by agents)
├── dashboard/                    # SPA source (React, Vite): dev only, never in the plugin payload
├── scripts/                      # dev-time gate wrapper for dashboard/ (dashboard_gate.py)
├── docs/                         # memory notes and technical documents
├── pyproject.toml                # ruff configuration
└── README.md
```

The harness has two roots. The plugin root (`plugin/`, exported to prose and Bash
as `$AGENTRY_ROOT`) holds code and skills; the project root (`$CLAUDE_PROJECT_DIR`)
holds everything the project owns. Until task-0039 switches the live harness to
the plugin, `AGENTRY_ROOT` is the workspace root `.claude`. Layout, path
resolution and what stays project-side and why: `docs/technical/plugin-layout.md`.

The Agentry workspace holds a second copy of `.claude/` (still carrying `tools/`
and `skills/`) and `.agentry/` one level up, with `"cwd": "src"` in its `pipeline.json` and `repos.agentry.path`
set to `src`. The code lives in `src/`; the workspace copy is the harness the
orchestrator session itself runs.

### Worktree layout (when `worktrees.enabled`)

```
E:/Personal/Agenty/              # workspace root (not a git repo); live .claude/ and .agentry/
├── src/                         # trunk checkout: stays on main, never edited, the solo merge runs here
├── src-wt/                      # <repo path>-wt: one linked worktree per in-flight task
│   ├── task-0130/               # branch feature/task-0130, its own tmp/, gates run here
│   └── task-0131/
└── .agentry/state/run.db        # run row per task; the `worktree` column holds "src-wt/task-0130"
```

Pipeline state stays at the workspace root, so a tree carries code only. Hooks run
the live scripts at the root; the `plugin/tools` and `pipeline.json` copies inside
a tree are inert for hooks and are what the exit gates test. Swarm umbrellas and
runs registered before the flag keep working in `src/` and are exclusive. Codegraph
indexes the trunk only (`.codegraph/` at the root), so a tree's unmerged symbols
are not in the graph.

## Modules

All code is under `plugin/tools/` (`$AGENTRY_ROOT/tools/`). Each script is standard-library Python and
runs as its own process (a hook or a CLI). There are no packages and no
`__init__.py` outside `tests/`, so scripts import their siblings by extending
`sys.path`.

### pipeline/ (stage machine)

| Module | Responsibility |
|---|---|
| `waiting.py` | Which runs wait for the User, across every lane (`needs_you`, `owed_reason`, `waiting_runs`); standard library only, read-only, shared by `stop_gate.owed_to_ceo`, the status line and the reminder |
| `state.py` | Run state in SQLite, lane resolution (`PIPELINE_LANE`), paths to the task folders, `is_paused` and `is_parked`. Every other pipeline script reads and writes through it |
| `advance.py` | Registers a task and advances it one stage by running the stage's exit gate |
| `gate.py` | Runs an exit-gate command and logs the result |
| `stack_gate.py` | Runs the per-repo stage commands declared in `repos{}` |
| `artifact_gate.py` | Checks that a plan, brief or spec file exists, names the task and is long enough |
| `ui_evidence.py` | Checks for real-browser evidence on UI-touching tasks |
| `approvals.py` | Approval levels (`manual`, `assisted`, `auto`) and the checkpoints never granted |
| `approve.py` | Records a checkpoint approval, pause, resume or reject. Orchestrator only |
| `pretool_gate.py` | PreToolUse hook: commit, push, merge, branch, plan and review-stage rules; main-thread write scope |
| `agent_gate.py` | PreToolUse hook inside subagents: the `dev`, `docs` and `readonly` profiles |
| `stop_gate.py` | Stop hook: keeps a session advancing in-flight work, reports owed handoff and memory debt |
| `git_state.py` | Repo discovery from `repos{}` (a linked worktree, whose `.git` is a file, is never taken for a repo), merge detection, per-task branch reports, `work_trees_for_task` (where to read a task's changes) and `behind_trunk` (commits the trunk has that a ref lacks) |
| `worktree.py` | Single owner of worktree facts: config (`enabled`, `max_parallel`), `add` and `remove` (the only functions that run git), `status` (OK, LEGACY, MISSING, INVALID), `work_dir`, `owner_of`, `is_trunk_checkout`, slot counting, the dispatch line, orphan report; CLI `--list`, `--sweep`, `--remove`, `--repair`. Read-only functions are subprocess-free so hooks can call them |
| `handoff.py` | Validates, injects and indexes the handoff docs |
| `diff_checkpoint.py` | Builds the diff preview shown at the commit checkpoint |
| `mode.py`, `swarm.py`, `busy.py` | Session mode, the swarm dial, the busy marker |
| `supervisor.py` | Daemon bound to the session that started it (exits on the first poll after it ends): classifies runs healthy, stalled, looping or hung, parks looping work blocked and only reports the rest; never starts a session |

### hooks/

| Module | Responsibility |
|---|---|
| `session_start.py` | SessionStart wiring; copies `status_line.py` and its modules into the project's `.claude/statusline/` and wires `statusLine` into `.claude/settings.local.json` unless a `statusLine` of someone else's is there |
| `main_thread_rules.py`, `inject_rules.py` | Deliver rule files to the main thread and to agents |
| `subagent_stop.py` | Reminds the orchestrator to record lessons when a subagent ends |
| `status_line.py` | Prints the one-line pipeline status as coloured `Label: value` fields (read-only access to `run.db`), led by `Needs you: N (task checkpoint)` while any run in any lane waits for the User |
| `needs_you_reminder.py` | `UserPromptSubmit` hook: one line per waiting run, across lanes, asking the orchestrator to raise an `AskUserQuestion` card; main thread only, read-only, fail-open |
| `refusal_notice.py` | Turns an `advance.py` refusal into a message the human sees |
| `dangerous_patterns.py` | Shared command patterns used by the gates |

### memory/

| Module | Responsibility |
|---|---|
| `memory.py` | CLI over `.agentry/memory/memory.db`: `--record`, `--query`, `--export`, `--stats` |
| `inject.py` | SubagentStart hook: queries the store with the active task's text and injects ranked rows |
| `update.py` | Post-task review gate: distilled rows must exist before the next task registers |
| `codebase_sync.py` | Detects module-map drift against git heads |

### dashboard/ (read-only web dashboard)

Added by epic-0005 (spec-0002); the folder was approved by the User on 2026-10-16.
`/agentry:dashboard` starts one `server.py` per project. It binds 127.0.0.1 only, serves the
committed SPA build from `dist/` and the REST API under `/api/v1` (contract:
`docs/technical/dashboard-api.yaml`), and pushes changes over `/ws`. Every SQLite store is
opened `mode=ro`; no module writes anything.

| Module | Responsibility |
|---|---|
| `server.py` | Arguments, stable per-project port, per-launch token, Host / Origin / token checks, static serving of `dist/`, routing, JSON envelope, idle exit, signals |
| `stores.py` | `ro_connect` (the only `sqlite3.connect` in the folder), `store()`, lane discovery, task and epic parsing with a stat-keyed cache, query-string validation, the `ApiError` type, byte caps |
| `views_pipeline.py` | `/status`, `/runs`, `/tasks`, `/tasks/{id}`, `/epics`, `/events`, `/metrics` |
| `views_memory.py` | `/memory`, `/memory/stats`, `/graphs/memory`, `/codegraph`, `/codegraph/{key}/graph` |
| `views_harness.py` | `/harness`, `/handoffs`, `/handoffs/{id}` |
| `ws.py`, `watch.py` | RFC 6455 handshake, frame codec and client sessions; the 1 s change watcher that feeds them (task-0141) |
| `dist_manifest.py` | `--write` (run by `npm run build`) and `check()` (server start and the Python suite): one hash algorithm over `dist/` and the `dashboard/` source |
| `dist/` | The built SPA, committed and marked `binary linguist-generated`; its `manifest.json` is verified at server start |

### setup/

| Module | Responsibility |
|---|---|
| `repo_scan.py` | Finds the repos under a root and writes `repos` and `lanes` into `pipeline.json` |
| `apply_optimization.py`, `rebuild_pipeline.py`, `substitute_tokens.py` | Onboarding: wire settings, rebuild stage commands, fill tokens |
| `fleet_rollout.py`, `finalize_fleet.py` | Roll the harness out across projects |

### payload.py

Measures the size of a dispatch (rules, agent definition, injected context) so
the token budget can be checked against numbers.

## Data flow

```mermaid
flowchart TD
    USR[User instruction] --> ORCH[Orchestrator session]
    ORCH -->|Agent tool| AG[Subagent]
    ORCH -->|advance.py| ADV[advance.py]
    ADV -->|reads stages and gates| CFG[(.agentry/pipeline.json)]
    ADV -->|runs exit gate| GATE[gate.py / stack_gate.py]
    ADV -->|records stage| RUN[(.agentry/state/run.db)]
    AG -->|every tool call| PRE[pretool_gate.py + agent_gate.py]
    ORCH -->|every tool call| PRE
    PRE -->|reads approvals and stage| RUN
    STOP[stop_gate.py] -->|reads in-flight runs| RUN
    STOP -->|keeps session advancing| ORCH
    SUB[supervisor.py] -->|observes| RUN
    SUB -->|parks looping work| RUN
    START[SubagentStart] --> INJ[memory/inject.py + handoff.py --inject]
    INJ -->|reads| MEM[(.agentry/memory/memory.db)]
    INJ -->|context| AG
```

The model proposes a transition; only `advance.py`, `approve.py` and the other
scripts that write `run.db` record one. The hooks read the same store, so a
denial does not depend on what the model remembers.

## Dependency rules

- `state.py` is the base layer. It imports only the standard library. The rest of
  `pipeline/` imports it, and `mode.py`, `approvals.py` and `swarm.py` take
  their lane suffix from `state.LANE_SUFFIX` instead of re-reading the
  environment.
- Gates (`pretool_gate.py`, `agent_gate.py`, `stop_gate.py`) read state and
  config. They do not call `advance.py`.
- `worktree.py` imports `state` and `git_state` only. `git_state` imports
  `worktree` lazily inside the functions that need it, so there is no cycle;
  `gate.py`, `advance.py` and the gates import `worktree`, never the reverse. A
  read-only `worktree` function never starts a subprocess (hook budget).
- `pretool_gate.normalize` is the one path normaliser; `agent_gate` re-exports
  it rather than keeping a copy.
- `dashboard/` reads, it never writes. The harness readers it reuses are an allowlist of
  pure functions (`state` stage and lane readers, `handoff.owed`, `update.unstamped_done_tasks`,
  `memory.fts_query`, `inject.render`, ...) enforced by an AST test; the four that used to write
  take an optional connection so the dashboard hands them its read-only one
  (`state.is_abandoned` and `covering_umbrella`, `handoff.owed`, `update.unstamped_done_tasks`),
  and `events._open_existing` opens `mode=ro`. A hook keeps calling them without a connection and
  behaves as before. `ws.py` never imports `server.py`; the handler passes itself in.
- Nothing in `plugin/tools/` imports a third-party package. `ruff` is a
  development tool, not a dependency.
- Tests import the module under test; no module imports from `tests/`.

## Where new code goes

| Type | Location |
|---|---|
| New stage logic or gate | `plugin/tools/pipeline/` |
| New hook script | `plugin/tools/hooks/`, then register it in `plugin/hooks/hooks.json` |
| New memory behaviour | `plugin/tools/memory/` |
| New dashboard route or view | `plugin/tools/dashboard/` (`views_*.py`, route table in `server.py`, `docs/technical/dashboard-api.yaml`) |
| Onboarding or rollout script | `plugin/tools/setup/` |
| Test | `plugin/tools/tests/test_<concern>.py` (use `tmproot.sandbox()`, not `tempfile`) |
| Stage or gate configuration | `.agentry/pipeline.json`, orchestrator only |
| New policy | `.claude/rules/`, then list it in `claudeMdExcludes` if it is not core |
| Project-specific fact | `.agentry/project/` |

Check sibling files first and match their naming. Do not add a new top-level
folder under `plugin/tools/` without User approval.

## State and storage

| Path | Contents | Committed |
|---|---|---|
| `.agentry/state/run.db` (`run.<lane>.db` per lane) | One row per run (current state only) | No |
| `.agentry/state/events.db` (one per workspace) | The append-only event journal: transitions, gate runs, approvals, rejections, merges (history; only `supervisor.progress_at` reads it, and only to tell a hung dispatch from a slow one; no gate reads it) | No |
| `.agentry/memory/memory.db` | `lesson`, `pattern` and `module` rows with an FTS5 index (the dashboard reads it with `mode=ro`) | No |
| `.agentry/tasks/` | Task files; the folder is the state | Yes |
| `.agentry/pipeline.json` | Stage machine, gates, repos, lanes, supervisor limits, `worktrees` block | Yes |
| `<repo path>-wt/<task>` (for example `src-wt/task-0130`) | A task's linked git worktree, created at registration and removed after the merge is confirmed; the relative path is the run row's `worktree` column (written only by `create_run`) | No (outside every repo) |

Task state is the folder a task file sits in (`backlog/`, `active/`, `done/`),
not a field. Agents never write under `.agentry/state/` or to `pipeline.json`;
the orchestrator applies configuration changes.

## Conventions that bind every script

- Hooks fail open. A bug in a gate allows the action instead of bricking the
  session. `pyproject.toml` leaves broad `except` and `pass` unlinted for this
  reason.
- Exit code 2 means "deny" for PreToolUse and "do not stop" for Stop. A
  script that can exit 2 by accident must not.
- Config is read at call time from `pipeline.json`; a missing or unreadable key
  falls back to a documented default.
- No Unix output redirects to `/dev/null` and none to `NUL` in any command a
  script builds or an agent runs (see `rules/quality-standard.md`).

## Cross-check against the memory store

The module rows in `.agentry/memory/memory.db` were recorded from the real
tree and can be compared with this layout through
`python "$AGENTRY_ROOT/tools/memory/memory.py" --query "module"` (exit status 0 on
2026-10-12). The module list above was taken from a directory listing of
the tools directory (then `.claude/tools/`, now `plugin/tools/`) on 2026-10-09 and the responsibilities from each script's
docstring and the swarm board. Any module present in one and missing from
the other is a defect in this file.

## Version history

| Version | Date | Change |
|---|---|---|
| 2.3 | 2026-10-16 | `plugin/tools/dashboard/` (read-only web dashboard, epic-0005, task-0140): modules, the read-only dependency rule, the four write-free harness readers. |
| 2.2 | 2026-10-14 | Plugin layout (task-0038): `tools/` and `skills/` move to `plugin/`, hook registration moves to `plugin/hooks/hooks.json`, project structure and "where new code goes" redrawn, two-roots paragraph added. |
| 2.1 | 2026-10-13 | Added `worktree.py`, the worktree layout, the import rule and the `worktree` run column (task-0132, epic-0004). |
| 2.0 | 2026-10-09 | Replaced the onboarding template (Laravel-style layers, module and database sections) with the real Agentry module layout (task-0052). |
