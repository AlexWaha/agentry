---
name: pipeline-build
description: Switch the pipeline to build mode, optionally setting the approval level (manual, assisted, auto, persistent) and the swarm flag (swarm, noswarm) in the same command. Without an argument the approval level and swarm flag stay as they are. Part of the /pipeline-* command family; semantics in the pipeline skill.
argument-hint: [manual|assisted|auto|persistent] [swarm|noswarm]
---

# /pipeline-build [manual|assisted|auto|persistent] [swarm|noswarm]

Switch the pipeline to build mode. An argument sets its dial; a dial with no argument keeps its current value.

| Argument | Sets |
|---|---|
| `manual`, `assisted`, `auto`, `persistent` | approval level (the values `set_approvals` accepts in the adapter) |
| `swarm`, `noswarm` | swarm flag on, off |

Arguments: `$ARGUMENTS`. They may come in either order, at most one per row.

At the `persistent` level the gate refuses `set_approvals` (any level), so this command cannot lower it: tell the User to run `! python "$AGENTRY_ROOT/tools/pipeline/approvals.py" auto` themselves, then stop.

Run, using the commands in the project adapter `.claude/pipeline-adapter.md`:

1. Check every argument first. If one is not in the table, or two name the same dial, change nothing: tell the User which argument is invalid and list the valid ones (`manual`, `assisted`, `auto`, `persistent`, `swarm`, `noswarm`), then stop.
2. `set_mode` with `build`.
3. With a level argument, `set_approvals` with it.
4. With `swarm` or `noswarm`, `set_swarm` with `on` or `off`.
5. `show`, then tell the User the resulting state in one line.

Rules: `${CLAUDE_PLUGIN_ROOT}/skills/pipeline/SKILL.md`. No adapter in this project: stop and say so.
