# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.3.0] - 2026-12-16

### Added

- A fourth approvals level, `persistent`, for unattended runs: the main-thread gate refuses `AskUserQuestion` and tells the orchestrator to take the recommended option and record it with `approve.py --decide` in `.agentry/state/decision-journal.md`; `approve.py` refuses plan approval, push, trunk push, abandon and resume and allows a reject only after `--review-round`, twice per task; the Stop hook starts the next ready task past a run parked at its plan approval and ends with a summary.

### Changed

- The 12 combination commands are folded into the arguments of /pipeline-build: `/pipeline-build [manual|assisted|auto|persistent] [swarm|noswarm]`, where a dial with no argument keeps its value. `/pipeline-talk`, `/pipeline-plan` and `/pipeline-show` stay (task-0184).

### Removed

- The handoff chain: `handoff.py`, its `SubagentStart` injection, the registration refusal and Stop hook demand for a handoff doc, the edit freeze, the `handoff` block of `pipeline.json` and `.agentry/tasks/handoffs/`. A task starts from its task file, spec, project overlay and the memory store; the memory chain stays (task-0172).

### Fixed

- The main-thread gate judges where `cp`, `mv`, `rm`, `mkdir` and the other shell writers resolve, following `cd`, including nested bodies, redirects and git calls that rewrite the working tree. Its allowlist is anchored at the project root.
- The shell scanners stay in step with bash, so a command can no longer hide from the readonly and docs default-deny or from the push gate. This covers escaped quotes, arithmetic expansion, false heredoc openers, ANSI-C quoting, `$$`, quotes inside `${...}` and heredoc delimiter prefixes.
- Readonly and docs agents are refused arithmetic and test words that bash evaluates as code.
- `$'...'` escapes are decoded before option checks.
- The Stop hook's reason-repeat backstop parks on the third consecutive identical nag, and `approve.py --pause --dirty` lets the User leave with uncommitted work.
- Only one supervisor runs per lane, even when launchers race a takeover.
- The dashboard server reads a refused request's body before answering 405, so Windows does not reset the connection, and it accepts only ASCII digits in `Content-Length`.
- Hook work is bounded per call, so a long command cannot outlast the hook timeout.

## [0.2.4] - 2026-12-08

### Changed

- The supervisor daemon now lives and dies with the Claude Code session that started it. It
  records the session's `CLAUDE_PID` at start and exits, releasing its lock, on the first poll
  after that session is gone. A new session's `--ensure-running` takes over a lock whose session
  is gone instead of backing off. A daemon started without `CLAUDE_PID` still exits on
  `idle_exit_polls` (task-0162).

### Removed

- The headless `claude -p` relaunch of stalled or dead work, with everything that only served it:
  the `spawn_cmd`, `max_actions_per_task` and `max_actions_per_hour` settings (an old
  `pipeline.json` that still carries them is read without error), the per-task and hourly
  action caps, the `supervisor-runs` log directory, the DEAD classification (a run whose
  dispatching session is gone is reported STALLED), and the `AGENTRY_UNATTENDED` mark with its
  merge, pull, push and approval refusal in the pre-tool gate. STALLED is now report-only like
  HUNG; LOOPING is still parked blocked (task-0162). Closing every session no longer leaves a
  process running tests on the project.

## [0.2.3] - 2026-12-06

### Fixed

- Hooks decode their stdin payload as UTF-8 on Windows. A hook's stdin is a pipe that Python
  opens with the ANSI code page (cp1252), so `json.load(sys.stdin)` raised on payloads that
  carry Cyrillic (bytes 0x81, 0x8D, 0x8F, 0x90) and each hook's fail-open handler turned that
  into "no payload": the dangerous-patterns warning, the SubagentStop lesson reminder, the Stop
  hook's repeat backstop, and the agent-rules injection (an unread payload meant no agent type,
  so no rules) silently did nothing. They now read the bytes through `paths.read_stdin_text()`,
  the one reader the pre-tool gate already used in its own copy (task-0161).

## [0.2.2] - 2026-12-05

### Fixed

- Hooks that print plain text no longer lose it on Windows, where a hook's stdout is a pipe. With neither `PYTHONUTF8`
  nor `PYTHONIOENCODING` set, Python opens stdout as cp1252, so printing an arrow or a
  box-drawing character (the codegraph line, a task note, a source line) raised
  `UnicodeEncodeError` and the SessionStart context, the PreCompact resume summary and the
  dangerous-patterns warning silently never arrived while the hook still exited 0. They now write
  UTF-8 (`paths.utf8_stdout()`), which is what Claude Code reads (task-0160).

## [0.2.1] - 2026-12-05

### Added

- The status line turns on by itself. The SessionStart hook copies it into the project at
  `.claude/statusline/` (refreshed when the plugin version changes) and writes `statusLine`
  into `.claude/settings.local.json`. A `statusLine` of your own, in `settings.json` or
  `settings.local.json`, is never touched; an unreadable settings file is left alone and
  reported (task-0158). If you added a `statusLine` by hand with the plugin's absolute path,
  delete it to get the auto-wiring; to opt out, replace ours in `settings.local.json` with
  your own command.

### Changed

- The test gate runs the suite in parallel: `scripts/run_suite.py` runs one test module per
  process, 16 at a time by default, each under a 240 s timeout that kills a hung module and
  names it, and `test_zz_tmp_policy` last. The full suite went from 777 s to about 110 s
  (4368 tests). Test setup now copies a template git repository instead of running `git init`
  in every test, and `test_zz_tmp_policy` no longer fails on temp directories written by other
  processes (task-0157).
- The status line is shorter and coloured: `Label: value` fields with a bold grey label and a
  value coloured by meaning. `Task:` merges the run, the number of other runs and its stage;
  `Owed:` shows only when you owe something; `Lane:` shows only off the default lane
  (task-0156).

## [0.2.0] - 2026-10-16

First public release. 0.1.0 was the version on `main` before the first release
(never tagged).

The LICENSE holder, the plugin author in `plugin.json` and the marketplace owner in
`marketplace.json` are all "Oleksandr Vakhovskyi (Alex Waha)".

### Added

- Plugin layout: the pipeline tools, skills and hook registration now live under
  `plugin/` (`plugin/tools`, `plugin/skills` with 43 skills,
  `plugin/hooks/hooks.json` with all 47 hooks, `plugin/.claude-plugin/plugin.json`)
  (task-0038).
- GitHub marketplace manifest `.claude-plugin/marketplace.json`: marketplace
  `agentry` serving the plugin `agentry` from `./plugin`, installable with
  `claude plugin marketplace add AlexWaha/agentry` (task-0039).
- Install records for a local install and for the first install from GitHub,
  `docs/technical/plugin-install-2.1.299.md` (task-0039, task-0040).
- Record of the two green phase-7 entry cycles,
  `docs/technical/phase7-entry-cycles.md` (task-0037).
- Release notes for this version, `docs/release/v0.2.0.md`, and this changelog.
- Runs that wait for the User are no longer easy to miss: the status line starts with
  `Needs you: N (task-XXXX checkpoint)` over every lane while any run waits, and a new
  `UserPromptSubmit` hook (`plugin/tools/hooks/needs_you_reminder.py`) puts one line per
  waiting run in front of the orchestrator on every prompt, asking for an `AskUserQuestion`
  card. Both read the run stores read-only, fail open, and skip paused runs. The rule for
  "this run owes the User" moved to `plugin/tools/pipeline/waiting.py`, shared with the Stop
  hook. A plugin cannot ship a status line, so enabling it is a `statusLine` entry in your own
  settings, documented in `docs/pipeline.md` (task-0153).
- Add `docs/extending.md`, a user guide page on adding agents, rules and skills and on
  running beside other plugins (task-0148).
- Read-only local dashboard: the command `/agentry:dashboard` starts a stdlib Python
  server on `127.0.0.1` (`plugin/tools/dashboard/server.py`) that opens the browser on a
  per-launch token URL, and `/agentry:dashboard stop` ends it. It shows the pipeline,
  tasks, activity, memory and harness over a versioned REST API and a WebSocket, and
  never writes to the project (task-0149, from task-0140 to task-0147).
- The dashboard front end (`dashboard/`: React, TypeScript, Vite) with its built output
  committed in `plugin/tools/dashboard/dist/`, so a user needs no Node; the server checks
  the build against a manifest before it binds a port (task-0142).
- The dashboard Graphs page draws the memory graph and the code graph as a live force
  simulation, in 3D by default (three.js, a lazy chunk fetched only when a 3D graph opens:
  orbit rotation, zoom, node drag) with a 2D/3D switch kept in the address; 2D is the
  default under prefers-reduced-motion and the fallback when WebGL is missing or the 3D code
  cannot be loaded. Hovering or selecting a node lights it and its neighbours with rings and
  thick accent links (particles in 3D) and strongly dims the rest; labels are placed so they
  do not overlap one another, except that the labels of the active node itself are always
  shown. Fit to view and Reset view controls, and a details strip with a link for task nodes.
  A graph over the node cap keeps its most linked nodes together with the nodes that connect
  them. The view is one tab stop with the same keys in 2D and 3D (arrow keys, Home, End,
  PageUp and PageDown walk the nodes, Enter selects, Shift with an arrow key orbits the 3D
  camera), a selection is announced to screen readers, "Show as table" stays, and the
  JavaScript gzip budget is two numbers: 204800 bytes for the app and 256000 bytes for the 3D
  chunk (task-0152).
- User page `docs/dashboard.md`: start, stop, security model, SSH tunnel note and
  troubleshooting, with the measured behaviour of the server on stop and on session end
  (task-0143).

### Changed

- The project root is resolved only from `CLAUDE_PROJECT_DIR`, and the plugin
  root from `CLAUDE_PLUGIN_ROOT` (exported as `AGENTRY_ROOT`); hook commands
  quote `${CLAUDE_PLUGIN_ROOT}` (task-0038).
- Agents carry a `profile:` key that the gates look up by `agent_type`; an
  unknown agent is treated as read-only (task-0038).
- Documentation rewritten as a landing README plus a user guide under `docs/`,
  with a local preview tool (`scripts/docs_preview.py`) (task-0138).
- The five gate commands in the template `pipeline.json` that run
  `artifact_gate.py` (plan, brief and spec) and `ui_evidence.py` (test) now use
  `{plugin}/tools/pipeline/` instead of `{root}/.claude/tools`. Verified: the plan
  gate of a feature task passes in a project that has only the plugin installed.
  The test-stage command is specific to this repository; a new project sets its
  own at onboarding (task-0137).
- The harness deploy runbook in `rules/orchestration.md` describes the GitHub
  release flow: version bump and changelog on a task branch, gated merge, tag,
  approved push of `main` and the tag, `claude plugin update`, restart (task-0137).
  It now starts with a dashboard build check: in a clean clone `npm ci && npm run
  build` must leave `git status --porcelain plugin/tools/dashboard/dist` empty before
  the version bump and tag (task-0143).
- The template `settings.json` no longer registers a status line, because
  `AGENTRY_ROOT` is not known to be set for a status line command; the script stays
  in the plugin for an opt-in by absolute path (task-0137).
- The README describes the harness as a plugin to install, pin, upgrade and roll
  back. The plugin ships the tools, skills and hooks; agents and rules come from
  `.claude/`; the pipeline config, project overlay and task templates come from
  `.agentry/`.

### Fixed

- The test suite no longer appends to the host session's `CLAUDE_ENV_FILE`
  (task-0039).
- The dashboard showed every finished run as "Done - In progress" with a pulsing ring: a
  run at the last stage with nothing awaited now has no current stage, and the Overview
  lists only runs in flight (task-0151).
- The dashboard stepper of an abandoned run read "Merged" and "Approved"; it now reads
  "Abandoned" and claims neither (task-0152).

[Unreleased]: https://github.com/AlexWaha/agentry/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/AlexWaha/agentry/compare/v0.2.4...v0.3.0
[0.2.4]: https://github.com/AlexWaha/agentry/compare/v0.2.3...v0.2.4
[0.2.3]: https://github.com/AlexWaha/agentry/compare/v0.2.2...v0.2.3
[0.2.2]: https://github.com/AlexWaha/agentry/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/AlexWaha/agentry/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/AlexWaha/agentry/releases/tag/v0.2.0
