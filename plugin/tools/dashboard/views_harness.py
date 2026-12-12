"""Harness inventory read model.

Agents, rules, skills and hooks are read from the project's `.claude/`, the plugin's own
skills and hooks.json, and the roster tables of `.claude/CLAUDE.md`. Document text is
returned as data and never interpreted.
"""

from __future__ import annotations

import re
from itertools import pairwise
from pathlib import Path

import stores

stores.ensure_tool_paths()

import main_thread_rules  # noqa: E402  (harness module: the tool folders were put on sys.path above)

ROSTER_ROW = re.compile(r"^\|\s*([\w-]+)\s*\|\s*(dev|docs|readonly)\s*\|")
CORE_RULE = re.compile(r"^@rules/([\w.-]+\.md)\s*$", re.MULTILINE)
SCRIPT_TOKEN = re.compile(r"""([^\s"']{1,300}\.(?:py|sh|js|mjs|cjs))""")
# A roster line or hook command longer than this is not matched: the patterns stay linear.
MAX_ROSTER_LINE = 400
MAX_COMMAND_SCAN = 2000
PLUGIN_VAR = re.compile(r"\$\{?CLAUDE_PLUGIN_ROOT\}?")
PROJECT_VAR = re.compile(r"\$\{?CLAUDE_PROJECT_DIR\}?|%CLAUDE_PROJECT_DIR%")


def _as_list(value) -> list[str]:
    """A frontmatter value as a list: block list, `[a, b]` flow list or `a, b` string."""
    if isinstance(value, list):
        return [str(v) for v in value]
    text = str(value or "").strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    return [part.strip().strip("\"'") for part in text.split(",") if part.strip()]


def _front(path: Path) -> dict:
    return stores.parse_head(stores.split_frontmatter(stores.read_capped(path, stores.HEAD_CAP_BYTES))[0])


def _text(front: dict, key: str) -> str:
    value = front.get(key, "")
    return value if isinstance(value, str) else ""


def _department_heading(line: str) -> str:
    """`**Technical department [ACTIVE]:**` -> `Technical`; "" for any other line. A linear
    scan for the word; the former lazy regex over `**<text> department` backtracked quadratically."""
    lowered = line.lower()
    if not line.startswith("**") or len(lowered) != len(line):
        return ""
    at = lowered.find("department", 3)
    while at != -1:
        end = at + len("department")
        before = line[2:at]
        if before[-1:].isspace() and before.strip() and not (line[end:end + 1].isalnum()
                                                               or line[end:end + 1] == "_"):
            return before.strip()
        at = lowered.find("department", at + 1)
    return ""


def _roster(text: str) -> tuple[dict[str, str], dict[str, str]]:
    """agent -> department and agent -> gate profile from the roster tables."""
    department, profile = {}, {}
    current = ""
    for line in text.splitlines():
        if len(line) > MAX_ROSTER_LINE:
            continue
        heading = _department_heading(line)
        if heading:
            current = heading
            continue
        row = ROSTER_ROW.match(line)
        if row:
            department[row.group(1)] = current
            profile[row.group(1)] = row.group(2)
    return department, profile


def _install_kind(plugin_root: Path) -> str:
    parts = [p.casefold() for p in plugin_root.absolute().parts]
    return "cache" if any(a == "plugins" and b == "cache" for a, b in pairwise(parts)) else "directory"


def _agents(claude: Path, department: dict, profile: dict) -> list[dict]:
    out = []
    for path in sorted((claude / "agents").glob("*.md")):
        front = _front(path)
        name = _text(front, "name") or path.stem
        out.append({
            "name": name,
            "description": _text(front, "description"),
            "department": department.get(name, ""),
            "profile": profile.get(name) or _text(front, "profile"),
            "model": _text(front, "model"),
            "tools": _as_list(front.get("tools", "")),
            "rules": _as_list(front.get("rules", "")),
            "skills": _as_list(front.get("skills", "")),
        })
    return out


def _rules(claude: Path, roster: str, agents: list[dict]) -> list[dict]:
    core = set(CORE_RULE.findall(roster))
    main_thread = set(main_thread_rules.RULES)
    out = []
    for path in sorted((claude / "rules").glob("*.md")):
        users = [a["name"] for a in agents if path.name in a["rules"]]
        if path.name in core:
            delivery = "core"
        elif path.name in main_thread:
            delivery = "main-thread"
        else:
            delivery = "targeted" if users else "unused"
        out.append({"name": path.name, "bytes": path.stat().st_size, "delivery": delivery,
                    "agents": users})
    return out


def _skills(skill_dir: Path, source: str, prefix: str, agents: list[dict]) -> list[dict]:
    out = []
    for path in sorted(skill_dir.glob("*/SKILL.md")):
        front = _front(path)
        name = _text(front, "name") or path.parent.name
        out.append({
            "name": name,
            "description": _text(front, "description"),
            "source": source,
            "command": f"/{prefix}{name}",
            "user_only": _text(front, "disable-model-invocation").lower() == "true",
            "preloaded_by": [a["name"] for a in agents if name in a["skills"]],
        })
    return out


def _script(command: str, plugin_root: Path, project_root: Path) -> tuple[str, bool]:
    """(script as written relative to its root, whether the file exists)."""
    found = SCRIPT_TOKEN.search(command[:MAX_COMMAND_SCAN])
    if not found:
        return "", True
    token = found.group(1)
    if PLUGIN_VAR.match(token):
        shown = PLUGIN_VAR.sub("", token).lstrip("/\\")
        return shown.replace("\\", "/"), (plugin_root / shown).is_file()
    if PROJECT_VAR.match(token):
        shown = PROJECT_VAR.sub("", token).lstrip("/\\")
        return shown.replace("\\", "/"), (project_root / shown).is_file()
    path = Path(token)
    return token, (path if path.is_absolute() else project_root / path).is_file()


def _hooks(source: str, config: dict, plugin_root: Path, project_root: Path) -> list[dict]:
    blocks = config.get("hooks")
    out = []
    for event, groups in (blocks.items() if isinstance(blocks, dict) else []):
        for group in groups if isinstance(groups, list) else []:
            if not isinstance(group, dict):
                continue
            for hook in group.get("hooks", []):
                if not isinstance(hook, dict):
                    continue
                command = str(hook.get("command") or "")
                script, exists = _script(command, plugin_root, project_root)
                timeout = hook.get("timeout")
                out.append({
                    "source": source, "event": str(event), "matcher": str(group.get("matcher") or ""),
                    "command": command, "script": script, "script_exists": exists,
                    "timeout": timeout if isinstance(timeout, (int, float))
                    and not isinstance(timeout, bool) else None,
                })
    return out


def harness(ctx: stores.Ctx, params: stores.Params):
    params.check()
    root, plugin_root = ctx.project_root, ctx.plugin_root
    claude = root / ".claude"
    roster = stores.read_capped(claude / "CLAUDE.md")
    department, profile = _roster(roster)
    agents = _agents(claude, department, profile)
    plugin = stores.plugin_manifest(plugin_root)
    name = str(plugin.get("name") or "")
    return {
        "plugin": {"name": name, "version": str(plugin.get("version") or ""),
                   "root": str(plugin_root), "install": _install_kind(plugin_root)},
        "agents": agents,
        "rules": _rules(claude, roster, agents),
        "skills": (_skills(plugin_root / "skills", "plugin", f"{name}:" if name else "", agents)
                   + _skills(claude / "skills", "project", "", agents)),
        "hooks": (_hooks("plugin", stores.read_json(plugin_root / "hooks" / "hooks.json"),
                         plugin_root, root)
                  + _hooks("settings", stores.read_json(claude / "settings.json"), plugin_root, root)),
    }, None
