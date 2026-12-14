# Design notes

This page is for readers who want to know how Agentry enforces its rules and where the enforcement stops. The user guide in [docs/](../README.md) covers what you do. This page covers what the machinery does, including its known gaps.

## Table of contents

- [The enforcement model](#the-enforcement-model)
- [State](#state)
- [Approvals](#approvals)
- [Orchestrator write limit](#orchestrator-write-limit)
- [Agent profiles](#agent-profiles)
- [Editing stages and exclusivity](#editing-stages-and-exclusivity)
- [Why there is no visual-diff stage](#why-there-is-no-visual-diff-stage)
- [Known gaps](#known-gaps)

## The enforcement model

Agentry does not ask the model to follow the pipeline. It puts Python scripts where the model's tool calls pass through, and the scripts decide.

| Hook event | Script | What it does |
|---|---|---|
| `PreToolUse` | `pretool_gate.py` | Denies commits and pushes without a recorded approval, edits before plan approval, writes outside the orchestrator's allowed folders, and a list of unsafe command shapes |
| `PreToolUse` (subagents) | `agent_gate.py` | Applies the agent's gate profile inside the subagent itself, independent of permission mode |
| `Stop` | `stop_gate.py` | Keeps the session driving in-flight work and blocks it from ending while a memory debt stands |
| `SubagentStart` | memory injector | Adds the best-matching lessons, patterns and module notes to the agent's context |
| `SubagentStop` | reminder hook | Reminds the orchestrator to record any lesson from the agent's report |

The model proposes that a stage is done. `advance.py` runs the stage's exit command, reads its exit code and writes the transition. The hook layer and the script layer share one source of truth: `.agentry/state/run.db`.

## State

| Store | Contents |
|---|---|
| `run.db` | One row per task in flight: pipeline, stage, stage status, outstanding approvals |
| `events.db` | A journal of stage transitions, gate results, approvals, rejections with reasons, and merges. Read it with `events.py` |
| `memory.db` | SQLite with a full-text index: lesson, pattern and module rows |
| Task folders | `backlog/`, `active/`, `done/`. The folder is the state, so there is no status field to disagree with the run record |

Memory is queried with the text of the active task file, not with a fixed file whose first lines are injected whatever the task is. An absent or corrupt store injects nothing and does not fail the dispatch.

## Approvals

Each checkpoint has a field in `run.db` that only `approve.py` sets, and `approve.py` is run by the orchestrator only after you say yes in chat.

The approval level (`manual`, `assisted`, `auto`) decides which checkpoints clear without asking you. Before the level is consulted, the code checks the `approvals_never_granted` list in `pipeline.json`. A checkpoint on that list is withheld from every level and from any per-stage `auto_approve` entry. A missing, malformed or unreadable list withholds `push` and `trunk_push` too, so only an explicit list can loosen anything. The plan approval is withheld in code whatever the list says.

Subagent Write and Edit calls, and shell writes to an explicit path, are denied for `pipeline.json`, so an agent cannot edit the list. Shell writes that change directory first, and writes made by an interpreter, are not yet covered. Treat editing that file as something only you do.

At `assisted` and `auto`, the level itself supplies the commit approval. In `solo` mode that means no human decides each merge at those levels.

## Orchestrator write limit

The `orchestrator_gate` block in `pipeline.json` lists the folders the main session may write: the `.claude/`, `.agentry/` and `docs/` trees of the project root, any `README*` file at any depth, and the root `CLAUDE.md`. A relative path of an Edit or Write is judged against the cwd of the call. `pretool_gate.py` checks every tool call from the main thread against it, including shell redirects, `sed -i`, `patch` and the shell writers it reads: `tee`, `cp`, `mv`, `rm`, `ln`, `mkdir`, `chmod`, `truncate`, `touch`, `rmdir`, `unlink`, `install`, `dd of=`, `find -delete` (and the files of `find -fprint` and the operands of `find -exec`), `rsync`, `tar`, `unzip`, `curl -o`, `wget`, `sort -o`, `robocopy`, `xcopy`, the `cmd /c` builtins, and the git calls that rewrite the working tree (`restore`, `checkout` of paths or with `-f`, `clean`, `rm`, `mv`, `am`, `reset --hard`, `stash`). A call that rewrites the whole tree (`reset --hard`, `stash`, `am`, `checkout -f`) is judged at the top of its repository, whatever directory it starts from, so it is refused when that repository lies outside the allowed folders or cannot be found. A branch switch, `merge` and `add` touch no path and stay allowed. `find -delete` and an exec'd `rm` judge their start points as the paths they are, unless `-mindepth 1` is given, and `rsync --remove-source-files`, `tar --remove-files` and `robocopy /MOV` are refused. A writer's operand, and a redirect target, is judged where it resolves: in the directory of its own command, after any `cd` in front of it, and a subshell's `cd` ends with it. A write the text cannot place is refused: an operand the shell expands (`$var`, a substitution, a leading `~`, a brace list), a relative operand after `popd`, `cd -`, a bare `cd` or `cd ~`, `xargs <writer>` without `-t`, a variable as the command, `find -exec` of a shell, PowerShell text that names a writer, and a command the tokeniser cannot read that contains a writer. `rm` of a `NUL` entry or of `.git/index.lock`, and `find -iname nul -delete`, are the documented cleanup and stay allowed. The writers the gate does not read are listed under "NOT COVERED" in `rules/orchestration.md`. Subagent calls are exempt from this block, because their gate profiles apply instead. Dispatching the owning agent is the only path to a code change.

Interpreter-written files, for example `python -c "open(...)"`, are outside what the gate can read.

## Agent profiles

Each agent file declares `profile:` as `dev`, `docs` or `readonly`. The plugin's `hooks.json` runs `agent_gate.py` for subagents, and the profile is resolved from the agent's definition in the project. A caller the gate cannot resolve is treated as read-only. Because agents run with prompts bypassed so that nothing interrupts you, the profile gates are the actual restraint.

## Editing stages and exclusivity

`plan`, `implement`, `test` and `review` are editing stages. With worktrees off, only one task occupies one at a time, so two tasks never edit the same working tree. With worktrees on, each task has its own tree and up to `max_parallel` tasks can edit at once. An epic registered as a swarm umbrella task is the exception: it runs several agents inside `implement` and stays in the main tree. `done` is reached only when `git_state.py` confirms the branch is merged into the main branch, not merely pushed.

## Why there is no visual-diff stage

Earlier versions had a stage backed by a local browser UI for reading the diff. It was removed once Claude Code shipped a built-in `/diff`. You now read the diff at the commit checkpoint, where the approval already waits. Rejecting there sends the task back to `implement`.

## Known gaps

| Gap | Effect |
|---|---|
| Interpreter and change-directory shell writes to `pipeline.json` are not blocked for subagents | A determined agent could edit the never-granted list. Review the diff of that file |
| Interpreter-written files bypass the plan gate and the orchestrator write limit | The gates read tool calls and shell text, not what a script does when it runs |
| Tag-form pin, upgrade and rollback are not yet measured | See [Upgrade, pin and roll back](../upgrade.md) |
| Hooks fail open on an unreadable state file | A corrupt state file loosens a check rather than freezing every edit. The trade-off favors recoverability |
