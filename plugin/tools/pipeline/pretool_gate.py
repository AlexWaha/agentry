#!/usr/bin/env python3
"""PreToolUse brain - deterministic backstop for the human checkpoints.

Wired to Claude Code's `PreToolUse` event (matchers: Bash, Edit|Write|MultiEdit|NotebookEdit). It denies
(exit code 2, reason on stderr; a deny that waits on the User also prints a
{"systemMessage": ...} document on stdout for the User - see HUMAN_NOTICES) when:
  - `git commit` runs while the current task's commit is not yet approved;
  - `git commit` / `git push` runs on a task branch whose run row cannot be
    read, or is absent from the lane's run store - the approval cannot be
    verified, so these two checks fail CLOSED (see handle_bash);
  - `git push` runs while push is not approved, or targets ANY protected branch
    (main and master always, plus the configured trunk and pipeline.json
    "protected_branches" - default staging / production). Two things lift that
    for the trunk alone, never for an extra protected branch and never for a
    force or delete push: the one-shot `approve.py --trunk-push` marker (solo
    mode) and pipeline.json `allow_push_to_main` = true (default false);
  - `git merge` or `git pull` runs while HEAD sits on a protected branch, unless
    the project is in `solo` workflow mode AND the source is an approved task
    branch - see check_trunk_merge();
  - a code file is edited while the active task sits in the read-only `review`
    stage (bookkeeping under .claude/, .agentry/ and docs/ is always allowed);
  - the ORCHESTRATOR (main thread) writes outside its bookkeeping allowlist
    (.claude/, .agentry/, docs/ of the project root, README*, root CLAUDE.md) - config block
    pipeline.json "orchestrator_gate". The orchestrator formalizes, delegates,
    verifies and synthesizes; it never authors code. Subagents are exempt
    (their own frontmatter hooks run agent_gate.py profiles instead): when the
    hook payload carries an agent identity, the orchestrator checks are skipped.

Everything else is allowed (exit 0). Fail-open: any error allows the tool, so a
bug here can never brick the agent.

STATED LIMITATIONS of the command analysis below. All of them are
textual: the gate reads the command it is given and nothing else.
  - A target reached through a VARIABLE is not resolved: `X=/dev/null; ls > $X`
    redirects to the forbidden target and reads here as a redirect to `$X`.
    Shell variables are not expanded, and expanding them would mean executing
    the command to find out. `eval` with a redirect operator in its operand is
    therefore refused outright rather than guessed at (see eval_redirect).
  - A body built at runtime (`bash -c "$CMD"`), decoded (`base64 -d | sh`), or
    held in a script file invoked by path is invisible. So is nesting deeper
    than MAX_SHELL_DEPTH.
  - A gate that RAISES is an allow: every main() here catches Exception and
    returns allow(), by design (fail-open, so a bug cannot brick the agent), so
    any parser added to this file must be TOTAL over arbitrary text - one
    IndexError on a crafted string silently disables every check. The fuzz test
    over quote / newline / heredoc combinations is the guard on that.
  - A command that takes more than SCAN_BUDGET characters of scanning work is
    refused ("too complex to check", see too_complex): a hook that outlasts its
    timeout is an allow, and a 300-character run of `"$(` would take minutes.
    Every gate treats it like text it cannot tokenise.
  - These are the profile gates' floor, not a proof of absence. A pass means
    "no forbidden thing is written in this text", never "this command cannot do
    the forbidden thing".
"""

from __future__ import annotations

import functools
import json
import os
import posixpath
import re
import shlex
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import state

TASK_PREFIX = "task-"

# Branch-naming gate: a newly created work branch must follow
# <work-type>/...task-<id>... per .claude/rules/git-workflow.md, so agents stop
# cutting branches without a task number.
BRANCH_TYPES = ("feature", "bugfix", "hotfix", "enhancement", "techdebt",
                "fix", "refactor", "chore")
PROTECTED_BRANCHES = ("main", "staging", "production", "master", "develop")

# Push protection is a SET, not the single `main_branch` name. Two names are
# protected unconditionally: `main` and `master` are never a work branch in any
# project, so there is no legitimate push to weigh against - and a template that
# only reads `main_branch` ships with ZERO protection for a `master` project
# until someone remembers to set the key, failing silently. The configured trunk
# and the optional pipeline.json "protected_branches" list join them, so extra
# environments need config, not code.
PUSH_PROTECTED_ALWAYS = ("main", "master")
PUSH_PROTECTED_DEFAULT = ("staging", "production")

# `git push` options that consume the NEXT argv entry (the `--opt=value`
# spelling is one token and falls through the generic flag skip).
PUSH_OPTS_WITH_ARG = frozenset({"--repo", "-o", "--push-option",
                                "--receive-pack", "--exec"})

# `git push` options that rewrite or remove what is already on the remote. The
# trunk-push approval publishes the trunk; it never authorizes overwriting or
# deleting it, so these gate even when the marker is present.
PUSH_DESTRUCTIVE_LONG = frozenset({"--force", "--force-with-lease", "--mirror",
                                   "--delete", "--prune"})
PUSH_DESTRUCTIVE_SHORT = frozenset("fd")  # -f, -d, and bundles like -fu

# `git push` options that push every local branch, trunk and task branches alike.
PUSH_FANOUT_LONG = frozenset({"--all", "--branches", "--mirror"})

def is_long_option_prefix(name: str, option: str) -> bool:
    """True when `name` (`--target`, `--t`) abbreviates `option`; a bare `--` ends the
    options and abbreviates nothing. The one abbreviation rule of both gates: git, argparse
    and getopt_long all accept any unambiguous prefix of a long option, and an ambiguous
    one is an error, so matching the first candidate is fail-closed."""
    return len(name) > 2 and option.startswith(name)


# git push options, by their abbreviations (git 2.51: `--al`, `--mir`, `--bra`,
# `--del`, `--force-with`, `--pru` all act as the full option), so a token that merely
# abbreviates one of the sets above is that option.
def push_option_in(tok: str, names) -> str:
    """The member of `names` that the long option `tok` spells or abbreviates, or ''.
    An ambiguous prefix (`--a`, `--fo`) is refused by git itself; matching the first
    member is fail-closed for it."""
    name = tok.split("=", 1)[0]
    return next((full for full in sorted(names) if is_long_option_prefix(name, full)), "")


# A refspec side naming a branch: `main`, `heads/main` and `refs/heads/main` are one.
HEADS_PREFIX_RE = re.compile(r"^(?:refs/)?heads/")

# --- Generic gates (no project/stack scope - safe in the universal template) ---
# D: AI-authorship trailers forbidden in commit messages.
AI_ATTRIB_RE = re.compile(r"co-authored-by|generated by|generated with|ai-assisted|\U0001F916", re.IGNORECASE)
# F: em dash / en dash are forbidden anywhere. Referenced by escape so this
# source file itself stays free of the literal characters it bans.
EM_EN_DASH = (chr(0x2014), chr(0x2013))  # em dash, en dash

# --- Stack/project-specific gates are DATA, read from pipeline.json "gates" ---
# so the code stays language-agnostic and the template ships with empty defaults.
# Keys (all optional):
#   forbid_dev_null: bool          - block Unix /dev/null redirects (Windows)   [B]
#   destructive_command_patterns: [regex,...] - deny these commands              [A]
#   destructive_allow_if: [substr,...]        - ... unless one of these appears
#   repl_write_keyword: str        - REPL command name (e.g. a live shell)       [G]
#   repl_write_patterns: [regex,...] - write ops denied inside that REPL
#   forbid_piped_test_suite: bool  - block unittest / pytest runs piped          [H]
#                                     into head/tail/grep/wc/more/less
def gates_cfg() -> dict:
    cfg = state.load_pipeline().get("gates", {})
    return cfg if isinstance(cfg, dict) else {}


# --- Shared redirect detection (used here and by agent_gate.py) ---
# A file-writing redirect (mutation) vs a read-only-safe descriptor dup / discard.
# `> file` and `2>> log` write files; `2>&1`, `>&2` only dup descriptors;
# `/dev/null` discards. Only the first kind is a mutation. The lookbehind
# `(?<![<>])` skips only the second `>` of `>>` / `<>`. It does NOT skip a word
# character: `echo hi>src/app.py`, `cat a.txt>f` and `ls 2>&1>f` are real
# redirects, and refusing a glued word would let readonly
# and docs agents overwrite any file. Nor does it skip a `-`:
# an unquoted `echo x -> f`, `echo x-->f` and `git log
# --format=%h->%s` are redirects to `f` / `f` / `%s` in the shell, so an arrow
# guard would let readonly and docs agents write through them. Arrows in text
# are quoted, in a comment or in a heredoc body, which the callers mask or strip.
# `(?<!\d)` keeps the descriptor digits from starting inside a digit run: `\d*`
# there retried from every digit and went quadratic.
#
# Operators: `>`, `>>`, `>|` (clobber) and `<>` (read-write open)
# always name a file. `>&word` is a file too (both streams, bash manual) unless
# the word is a descriptor - `2`, `2-`, `-` - which DUP_TARGET_RE recognises.
#
# A bare `NUL` is NOT a discard target. Under git-bash there is no device of
# that name, so the redirect creates a regular file called NUL, which Windows
# then cannot unlink by name.
#
# The two-character operators come BEFORE `>>?` in the alternation: REDIR_OP_RE
# has nothing after the operator to force a backtrack, so `>` would win on `>&x`
# and leave `&x` as the "target".
_REDIR_OP = r"(?:(?<!\d)\d+)?(?:>&|>\||<>|>>?)"
REDIR_RE = re.compile(rf"(?<![<>])(?P<op>{_REDIR_OP})\s*(?P<t>[^\s;|&<>]+)")
DUP_TARGET_RE = re.compile(r"\d+-?|-")
REDIR_OP_RE = re.compile(rf"^{_REDIR_OP}\s*")
DISCARD_TARGETS = ("/dev/null",)
BARE_NUL_NOTE = (
    "`NUL` is a real file on this host: bash has no device of that name, so the "
    "redirect creates an entry named NUL that Windows cannot unlink by name. Drop "
    "the redirect and let the output through, or capture it with `out=$(cmd 2>&1)`.")


def redirect_target(frag: str) -> str:
    """The target of a fragment redirect_write_target() reported: the text after
    its operator (`2>x`, `>&x`, `>|x` and `<>x` all give `x`)."""
    return REDIR_OP_RE.sub("", frag, count=1).strip()


def bare_nul_note(frag: str) -> str:
    """The explanation to append to a deny whose fragment writes a bare NUL,
    else ''. Exact name, any case, quotes and a closing `)` or backtick from a
    command substitution ignored. `nullable.py` gets no note, and neither does a
    path-qualified `./NUL`: readonly and docs deny it like any other path and
    test_nul_entry pins that no note is added. check_bare_nul() DOES deny a
    path-qualified NUL, with the note, because the dev profile has no other
    reason to."""
    target = redirect_target(frag).strip("'\"`)")
    return " " + BARE_NUL_NOTE if target.lower() == "nul" else ""

# A nested sh-family shell: the `-c` argument is a whole command in its own
# right, and quoting it is what hides it from every whole-string scan here.
SHELL_TOKEN_RE = re.compile(r"^(?:.*[\\/])?(?:ba|z|k|da)?sh(?:\.exe)?$", re.IGNORECASE)
MAX_SHELL_DEPTH = 3

# READ THIS BEFORE TOUCHING THE REDIRECT SCAN.
#
# Each way of scanning a command has a blind spot: shlex tokenisation misses glued
# separators (`git status&&git add -A`), a narrow regex refuses ordinary reads,
# and quote masking hides the body of a nested shell
# (`bash -c "echo x > src/app.py"` scans as the empty string).
#
# So: every change here must be diffed against adversarial input on BOTH sides -
# what it starts refusing, AND what it stops refusing. A passing suite proves
# neither, because the suite only holds the cases somebody already thought of.
# Run the changed and the unchanged version over the same list and compare the answers.


def _mask_span(text: str) -> str:
    """Blank ONE quoted span character for character, keeping its newlines.

    Equal length is not enough. split_heredocs() indexes the mask BY LINE, and
    a multi-line quoted argument whose newlines were masked away collapsed into
    one masked line, so `masked[i]` would run off the end and raise IndexError -
    and every main() here catches Exception and allows, so the raise would not
    fail the command, it would disable the whole gate (`git commit -m
    'msg<newline><<' && git push origin main` against a protected branch).
    Keeping the newlines keeps the line counts
    equal while the offsets stay exact."""
    return "".join("\n" if c == "\n" else "Q" for c in text)


# How many `"$( ... "$( ... )" )"` levels _dq_end / _subst_end follow. Real
# commands nest one or two; the cap keeps adversarial input from recursing.
MAX_QUOTE_NEST = 16

# --- The scan budget ---------------------------------------------
# `redirect_write_fragments('"$(' * 100)` takes tens of seconds unbudgeted.
# Each primitive is cheap on its own; the cost is the FAN-OUT. The
# recursing gates (redirect_write_fragments, runs_approve_script, git_invokes, ...)
# visit every nested body, a body's own substitutions are flattened into the list
# again, and the list holds up to 64 entries, so a 300-character command ran ~64^3
# scans. A hook that outlasts its timeout is an allow, so this is a bypass, not a
# slowdown.
#
# too_complex() is the guard. It walks the same tree the gates walk, with every
# primitive charging the characters it scans, and answers True when the walk spends
# SCAN_BUDGET. Callers treat True like an unparseable command: refuse. Outside that
# walk _SCAN is None and nothing is charged, so no other behaviour changes and no
# state leaks between commands. gate_tokens() asks first (every agent profile calls
# it before anything else), handle_bash() asks with its own message, and
# redirect_write_fragments() and unscannable_depth() ask for a direct caller.
SCAN_BUDGET = 250_000
SCAN_PER_CHAR = 8  # work a longer command is owed on top: ordinary scans are linear
_SCAN: list | None = None


class ScanBudgetExceeded(Exception):
    """Raised inside too_complex() only, and caught there. It never leaves it: a gate
    that raises is an allow (see the module docstring)."""


def _charge(chars: int) -> None:
    """Spend `chars` of the scan budget; a no-op outside too_complex()."""
    if _SCAN is not None:
        _SCAN[0] -= chars
        if _SCAN[0] < 0:
            raise ScanBudgetExceeded


def _dq_end(s: str, i: int, nest: bool = True, _depth: int = 0) -> int:
    """Index just past the double-quoted span that opens at s[i], or -1 when it
    never closes. A backslash makes the next character literal, so an escaped
    quote does not end the span. With `nest`, a `$( ... )` inside it is a command
    of its own whose quotes pair up among themselves (`"$(echo "a>b")"` is ONE
    span, not three); without it the span ends at the next unescaped quote."""
    j, n = i + 1, len(s)
    while j < n:
        c = s[j]
        if c == "\\":
            j += 2
        elif c == '"':
            return j + 1
        elif nest and c == "$" and s.startswith("$(", j):
            j = _subst_end(s, j + 2, _depth + 1)
            if j < 0:
                return -1
        elif nest and c == "$" and s.startswith("${", j):
            # quotes inside a parameter expansion pair among themselves, as inside `$( )`
            j = _pair_end(s, j + 2, "}", _depth + 1)
            if j < 0:
                return -1
        else:
            j += 1
    return -1


def _subst_end(s: str, j: int, _depth: int = 0) -> int:
    """Index just past the `)` that closes a `$(` whose body starts at s[j], or
    -1. Quotes inside the body are skipped as spans, so a `)` in one does not
    end it."""
    if _depth > MAX_QUOTE_NEST:
        return -1
    depth, n = 1, len(s)
    while j < n:
        c = s[j]
        if c == "\\":
            j += 2
            continue
        if c == "'":
            j = s.find("'", j + 1) + 1
            if not j:
                return -1
            continue
        if c == '"':
            j = _dq_end(s, j, True, _depth)
            if j < 0:
                return -1
            continue
        if c == "$":
            if _skip_dollar_pair(s, j) != j:
                j += 2
                continue
            k = _ansi_end(s, j)
            if k > 0:
                j = k
                continue
        depth += (c == "(") - (c == ")")
        j += 1
        if not depth:
            return j
    return -1


def _ansi_end(s: str, i: int) -> int:
    """Index just past the ANSI-C quoted span `$'...'` that opens at s[i], or -1 when none
    does: s[i] is no `$'`, or the span never closes. Every scanner takes the span only when
    this is above 0 and otherwise reads the apostrophe as a plain quote, which ends at the
    next apostrophe. Unlike a plain single-quoted span, a backslash escapes the next
    character, so `$'a\\'b'` is one word and the apostrophe after the backslash is text."""
    if not s.startswith("$'", i):
        return -1
    j, n = i + 2, len(s)
    while j < n:
        if s[j] == "\\":
            j += 2
        elif s[j] == "'":
            return j + 1
        else:
            j += 1
    return -1


ANSI_SIMPLE_ESCAPES = {"a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n",
                       "r": "\r", "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?"}
# kind -> (digits it takes, base). `o` is the octal `\NNN`, whose digits start right behind the
# backslash; the others carry a letter first.
ANSI_NUMERIC_ESCAPES = {"x": (re.compile(r"[0-9a-fA-F]{1,2}"), 16), "o": (re.compile(r"[0-7]{1,3}"), 8),
                        "u": (re.compile(r"[0-9a-fA-F]{1,4}"), 16),
                        "U": (re.compile(r"[0-9a-fA-F]{1,8}"), 16)}


def ansi_c_value(body: str) -> str:
    """The text bash makes of the ANSI-C quoted word `$'body'`: `\\xHH`, `\\uHHHH`, `\\UHHHHHHHH`,
    `\\NNN`, `\\cX` and the one-letter escapes are decoded, an escape bash does not know stays as
    written, and the word ends at a NUL. `$'\\x2d\\x2doutput=f'` is the option `--output=f`; a
    gate that reads the escapes as text matches no option and no program name."""
    out, i, n = bytearray(), 0, len(body)
    while i < n:
        c = body[i]
        if c != "\\" or i + 1 >= n:
            out += c.encode("utf-8", "surrogatepass")
            i += 1
            continue
        e = body[i + 1]
        if e in ANSI_SIMPLE_ESCAPES:
            out += ANSI_SIMPLE_ESCAPES[e].encode()
            i += 2
            continue
        if e == "c" and i + 2 < n:
            out.append(ord(body[i + 2]) & 0x1f)
            i += 3
            continue
        kind = "o" if e in "01234567" else e
        pattern, base = ANSI_NUMERIC_ESCAPES.get(kind, (None, 0))
        digits = pattern.match(body, i + (1 if kind == "o" else 2)) if pattern else None
        if digits:
            value = int(digits.group(), base)
            if kind in ("x", "o"):  # one byte, as bash writes it
                out.append(value & 0xff)
            else:
                out += chr(value if value < 0x110000 else 0xfffd).encode("utf-8", "surrogatepass")
            i = digits.end()
            continue
        out += ("\\" + e).encode("utf-8", "surrogatepass")
        i += 2
    return bytes(out).split(b"\0", 1)[0].decode("utf-8", "replace")


def _pair_end(s: str, j: int, closer: str, _depth: int = 0) -> int:
    """Index just past the `closer` that ends a `${` (closer `}`) or `$[` (closer `]`) whose
    body starts at s[j], or -1. Quotes and nested pairs inside are stepped over, so a `)`
    or a closer in one does not end the body."""
    if _depth > MAX_QUOTE_NEST:
        return -1
    n = len(s)
    while j < n:
        c = s[j]
        if c == "\\":
            j += 2
            continue
        if c == "'":
            j = s.find("'", j + 1) + 1
            if not j:
                return -1
            continue
        if c == '"':
            j = _dq_end(s, j, True, _depth)
            if j < 0:
                return -1
            continue
        if c == "$":
            if _skip_dollar_pair(s, j) != j:
                j += 2
                continue
            if s[j + 1:j + 2] in ("{", "["):
                j = _pair_end(s, j + 2, "}" if s[j + 1] == "{" else "]", _depth + 1)
                if j < 0:
                    return -1
                continue
        if c == closer:
            return j + 1
        j += 1
    return -1


def _arith_end(s: str, j: int, _depth: int = 0) -> int:
    """Index just past the `))` that closes an arithmetic span `((` whose body starts at
    s[j], or -1 when bash would not read it as one. Bash reads `$(( ... ))` as arithmetic
    only when the paren that closes the inner level is followed by another `)`; anything
    else (`$((a) | (b))`) is a substitution holding a subshell. A `$( ... )` inside is a
    command of its own and is stepped over as a whole. The text it reads is charged to the
    scan budget: an unmatched `((` reads to the end, and so does every one behind it."""
    end = _arith_scan(s, j, _depth)
    _charge(4 * (len(s) - j) if end < 0 else end - j)
    return end


def _arith_scan(s: str, j: int, _depth: int) -> int:
    if _depth > MAX_QUOTE_NEST:
        return -1
    depth, n = 2, len(s)
    while j < n:
        c = s[j]
        if c == "\\":
            j += 2
            continue
        if c == "'":
            j = s.find("'", j + 1) + 1
            if not j:
                return -1
            continue
        if c == '"':
            j = _dq_end(s, j, True, _depth)
            if j < 0:
                return -1
            continue
        if c == "`":
            j = s.find("`", j + 1) + 1
            if not j:
                return -1
            continue
        if c == "$":
            if _skip_dollar_pair(s, j) != j:
                j += 2
                continue
            if s[j + 1:j + 2] in ("{", "["):
                j = _pair_end(s, j + 2, "}" if s[j + 1] == "{" else "]", _depth + 1)
                if j < 0:
                    return -1
                continue
            if s.startswith("$(", j) and not s.startswith("$((", j):
                j = _subst_end(s, j + 2, _depth + 1)
                if j < 0:
                    return -1
                continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 1 and s[j + 1:j + 2] != ")":
                return -1
            if not depth:
                return j + 1
        j += 1
    return -1


def expansion_spans(masked: str) -> list:
    """[(start, end)] of every `${ ... }` and `$[ ... ]` span of `masked`, outside quotes
    (see _pair_end). A `<<` inside one is text or a shift, not a heredoc operator: bash
    reads `${x:-<<W}` and `$[1<<W]` as one word."""
    out, i, n = [], 0, len(masked)
    while i < n:
        c = masked[i]
        if c == "\\" or masked.startswith("$$", i):
            i += 2
        elif c == "$" and masked[i + 1:i + 2] in ("{", "["):
            end = _pair_end(masked, i + 2, "}" if masked[i + 1] == "{" else "]")
            _charge(4 * (n - i) if end < 0 else end - i)
            if end > 0:
                out.append((i, end))
                i = end
            else:
                i += 2
        else:
            i += 1
    return out


def arithmetic_spans(masked: str) -> list:
    """[(start, end)] of every `((  ))` arithmetic span of `masked` (see _arith_end), and of
    every span expansion_spans() reads. A `<<` inside one is a shift, not a heredoc operator."""
    out = expansion_spans(masked)
    if "((" not in masked:
        return out
    for m in re.finditer(r"\(\(", masked):
        end = _arith_end(masked, m.end())
        if end > 0:
            out.append((m.start(), end))
    return out


# A `#` starts a comment only as the first character of a word: after a blank, a
# command separator or an opening parenthesis. `a#b`, `$#` and `${x#p}` are not.
COMMENT_LEADERS = " \t\n;&|("


def mask_quoted(command: str) -> str:
    """Blank quoted spans and comments so a `>` inside a quoted SQL comparison, a
    commit message or a `# note` is not read as a redirect.

    Observed, not theoretical: a tool call carrying `>` inside a Python format
    string was denied as shell file-authoring. Length is preserved, so match
    offsets still index the ORIGINAL command - which is what lets a quoted
    TARGET (`> "out.txt"`) stay detectable while a quoted OPERATOR (`n >= 2`)
    stops matching.

    The scan follows the shell, not a regex: a backslash, outside
    quotes and inside double quotes, makes the next character literal, so an
    escaped quote opens and closes nothing; a `$( ... )` inside double quotes
    carries its own quotes; a comment runs to the end of its line. A `#` inside
    `${ ... }` is never a comment (`${x/ #/y}`), because masking from there
    would hide the rest of the line. A span that never closes is left alone -
    unmasked text is the fail-closed direction. A double-quoted span whose
    `$( ... )` pairing fails ends at its next unescaped quote instead.

    NOT masked, on purpose: `(( n>0 ))`, `[[ a>b ]]`, `$((a>b))` and
    `${x:-a>b}`. The shell reads no redirect in them, but `[[` and `((` are
    keywords only in command position (`echo [[ > f` is a real write) and `$((`
    is ambiguous with `$( (`, so masking them needs a command parser. Each is
    still read as a redirect; test_mask_quoted_escapes pins that as the known
    false positive.

    Masking alone is NOT enough: a quoted span can be a whole nested command
    (`bash -c "echo x > f"`), and blanking it makes the redirect invisible. That
    is what shell_c_bodies() + the recursion in redirect_write_target() cover.

    NEWLINES inside the span survive the mask (see _mask_span). Do not
    "simplify" that back to plain filler."""
    out, last, i, n, braces = [], 0, 0, len(command), 0
    while i < n:
        c = command[i]
        if c == "\\":
            i += 2
            continue
        if c == "$":
            if _skip_dollar_pair(command, i) != i:
                i += 2
                continue
            if command.startswith("${", i):
                braces += 1
                i += 2
                continue
        if c == "}" and braces:
            braces -= 1
        end = -1
        if c == "'":
            end = command.find("'", i + 1) + 1 or -1
        elif c == '"':
            end = _dq_end(command, i)
            if end < 0:
                # A pairing attempt that fails has read to the end of the text,
                # level after level: the cost the budget has to see.
                _charge(4 * (n - i))
                end = _dq_end(command, i, False)
            else:
                _charge(end - i)
        elif c == "$":
            end = _ansi_end(command, i)
        elif c == "#" and not braces and (i == 0 or command[i - 1] in COMMENT_LEADERS):
            end = command.find("\n", i)
            end = n if end < 0 else end
        if end < 0:
            i += 1
            continue
        out.append(command[last:i])
        out.append(_mask_span(command[i:end]))
        last = i = end
    out.append(command[last:])
    return "".join(out)


def _skip_dollar_pair(s: str, i: int) -> int:
    """`i` moved past a `$$` (the shell's process id) that starts at s[i], else `i`. Bash lexes
    `$$` as one pair, so in `$$'x'` the apostrophe is a plain quote and not the opener of
    an ANSI-C span, and in `$${x}` the brace is text. Every scanner steps over the pair
    before it tests for `$'` or `${`."""
    return i + 2 if s.startswith("$$", i) else i



# --- One tokenisation for every gate here -----------------------
# The defect these close: every gate matched its forbidden literal as a
# SUBSTRING of the raw command text, so text that merely DESCRIBES a forbidden
# thing was indistinguishable from doing it. Truthful text that a substring net
# would deny: a commit message quoting the redirect literal, a memory row
# whose prose field named a git verb, a `git show -- <path to approve.py>`, and
# a task file written through a heredoc whose markdown described a push.
#
# Quoting is already handled by shlex: `--fix "never run git commit"` collapses
# to ONE token, which matches no command name. What shlex has no notion of is a
# heredoc, so its body was tokenised as argv - that is what strip_heredocs()
# removes before any tokenisation happens.
#
# Fail-closed is preserved throughout: every helper below returns None (not an
# empty result) when the text cannot be tokenised, and every caller must treat
# None as "refuse", exactly as git_invocations() already treats GIT_UNKNOWN.

# `<<WORD`, `<<'WORD'`, `<<-WORD`. The lookbehind keeps a herestring (`<<<x`)
# out: its trailing `<<x` would otherwise read as a heredoc opener. The lookahead keeps
# the delimiter whole: bash ends the word at a blank or a metacharacter, so in `<<W.x`
# the delimiter is `W.x` and a line `W` ends nothing. Such an opener is not read, and the
# lines behind it stay visible to every scan.
HEREDOC_RE = re.compile(r"(?<!<)<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1(?=[\s;&|()<>]|$)")
# Same set as SHELL_SEPARATORS below, spelled out because that constant is
# defined further down the file; a test pins the two together.
SEPARATOR_TOKENS = frozenset({"&&", "||", "|&", ";", "|", "&"})
# Both feed the next command's stdin; `|&` sends stderr as well.
PIPE_SEPS = frozenset({"|", "|&"})
# Words that open or continue a compound command and run nothing themselves: the
# command that runs is the word behind them (`then python x`, `{ python x; }`).
SHELL_RESERVED = frozenset({"!", "{", "(", "((", "if", "then", "elif", "else",
                            "while", "until", "do"})
# Words that only CLOSE a group. Alone in a segment (`{ cat x; } | python -` leaves
# a `}` between the `;` and the `|`) they are no command, and must not stand as a
# segment of their own: that segment would break the pipe chain.
SHELL_CLOSERS = frozenset({"}", "fi", "done", "esac"})
# Words that OPEN a group a closer above ends; `for`, `select` and `case` open one
# too, but only as the first word of a command (their `in` list is not a command).
GROUP_OPENERS = frozenset({"{", "(", "((", "if", "while", "until"})
GROUP_LOOPS = frozenset({"for", "select", "case"})
# What pad_separators emits for the `)` that ends a group. A control character in
# front keeps it distinct from a quoted `")"` after shlex has stripped the quotes.
GROUP_CLOSE_MARK = "\x1f"
GROUP_CLOSE = GROUP_CLOSE_MARK + ")"
# The two other `)` it pads, kept apart from a group's closer because only that one
# ends a group (group_marks): the `)` that ends a `$( ... )` or backtick substitution
# holding a separator, and the one that ends a case pattern (`a) cmd ;;`). Counting
# either as a group closer popped an enclosing group early.
SUBST_CLOSE = GROUP_CLOSE_MARK + "s"
PATTERN_CLOSE = GROUP_CLOSE_MARK + "p"
CLOSE_MARKERS = frozenset({GROUP_CLOSE, SUBST_CLOSE, PATTERN_CLOSE})
# Not a token of its own: pad_separators puts it IN FRONT of a substitution closer
# that stays glued to a path (`$(echo x; git push origin main)/foo`), so a push
# can tell that closer from a `)` the user quoted into a ref name (`'x)y:main'`),
# which shlex turns into the very same character. Only an unquoted closer is ever
# marked; the control character itself is rewritten to `?` before padding, so no
# command text can forge it.
GLUED_CLOSE = GROUP_CLOSE_MARK + "g"
# argv0 forms that run their first non-flag argument as a script, so the script
# name is an invocation rather than a path argument. Shells are absent on
# purpose: their `-c` body is handled by shell_c_bodies() instead.
INTERPRETER_RE = re.compile(
    r"^(?:.*[\\/])?(?:python[\d.]*|pythonw|py|node|ruby|perl|php)(?:\.exe)?$", re.IGNORECASE)
ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# argv0 forms that run ANOTHER command given as their argument, so the real
# argv0 is the word behind them. Without this, `env python .../approve.py` had
# argv0 `env`, which is not an interpreter, and the script argument was never
# read as executed - the gate saw a path.
WRAPPER_RE = re.compile(
    r"^(?:.*[\\/])?(?:env|command|nohup|time|sudo|xargs|exec|timeout|uv|cmd"
    r"|nice|stdbuf|setsid|uvx|pipenv|ionice|taskset|flock|chrt|numactl|doas|unbuffer)(?:\.exe)?$",
    re.IGNORECASE)
# These run the command behind them as a child, and find does so behind -exec / -execdir / -ok /
# -okdir. They stay out of WRAPPER_RE and are read by exec_tokens alone: their own argv0 is the
# program that is judged (find by the removal checks, parallel by the default-deny of the
# readonly and docs profiles, since `parallel --joblog=f ls` writes f).
LAUNCHER_RE = re.compile(r"^(?:.*[\\/])?(?:winpty|parallel)(?:\.exe)?$", re.IGNORECASE)
FIND_RE = re.compile(r"^(?:.*[\\/])?find(?:\.exe)?$", re.IGNORECASE)
FIND_EXEC_RE = re.compile(r"^-(?:exec|execdir|ok|okdir)$")
# What a wrapper takes ahead of the command it runs that is not a flag: timeout's
# duration (`30`, `1.5`, `30s`; also the `10` of `nice -n 10`), the `run` of uv and
# pipenv, cmd's `/c` (`//c` under git-bash, which rewrites a lone `/c` into a drive
# path).
WRAPPER_OPERAND_RE = re.compile(r"^(?:\d+(?:\.\d+)?[smhd]?|run|/{1,2}[ck])$", re.IGNORECASE)
# flock takes a lock file in front of the command it runs (`flock f python x`), so the
# word behind its options is not argv0.
LOCK_WRAPPER_RE = re.compile(r"^(?:.*[\\/])?flock(?:\.exe)?$", re.IGNORECASE)
# Programs that run a command given as the argument of `-c` / `--command`, the way a
# shell does, with positionals of their own in front (`su root -c cmd`, `flock f -c cmd`).
COMMAND_OPTION_RE = re.compile(r"^(?:.*[\\/])?(?:flock|su|runuser)(?:\.exe)?$", re.IGNORECASE)
CMD_RE =re.compile(r"^(?:.*[\\/])?cmd(?:\.exe)?$", re.IGNORECASE)
PYTHON_RE = re.compile(r"^(?:.*[\\/])?(?:python[\d.]*|pythonw|py)(?:\.exe)?$", re.IGNORECASE)
# A redirect operator opening a token: `>`, `>>`, `2>`, `&>`, `>&`, `<`, `<<<`, `2>&1`.
# A token that is ONLY the operator takes the NEXT token as its target.
REDIR_TOKEN_RE = re.compile(r"^(?:\d*|&)(?:>>?|<{1,3})&?")
REDIR_BARE_RE = re.compile(r"^(?:\d*|&)(?:>>?|<{1,3})&?$")
# `< file`, `<file`, `0< file` - stdin redirection. An interpreter reading a
# script this way RUNS it, exactly as it would as an argument. The negative
# lookahead keeps a heredoc / herestring operator out.
STDIN_REDIR_RE = re.compile(r"^\d*<(?!<)(.*)$")
EVAL_RE = re.compile(r"^(?:.*[\\/])?eval$", re.IGNORECASE)
# Any redirect operator, target unread: what eval_redirect() looks for in an
# eval operand it cannot resolve.
ANY_REDIR_RE = re.compile(r"(?<![-<>=])\d*[<>&]{0,2}[<>](?!<)")


# Text-level twin of SHELL_TOKEN_RE for a command shlex cannot read. Quote
# characters are deleted first, so `'s'h` and `ba""sh` read as the shell they spawn.
SHELL_WORD_RE = re.compile(r"(?<![\w.-])(?:ba|z|k|da)?sh(?:\.exe)?(?![\w.-])", re.IGNORECASE)


def runs_a_shell(command: str) -> bool:
    """True when any token is an sh-family shell - then a heredoc body may BE a
    script (`bash <<EOF ... EOF`) rather than data.

    An unbalanced quote makes shlex fail, and answering True for the whole
    command would be wrong: `python - <<'PY'` with an apostrophe in a comment of
    the body would keep the body unstripped, which then could not be tokenised
    either, so the approval-script check would refuse it as if approve.py ran.
    The fallback looks for a shell NAME anywhere in the text, body included, so
    the strip is lost only when a shell could really be the consumer."""
    try:
        return any(SHELL_TOKEN_RE.match(t)
                   for t in shlex.split(pad_separators(command), posix=True))
    except ValueError:
        return bool(SHELL_WORD_RE.search(re.sub(r"['\"]", "", command).replace("\\", "/")))


def strip_heredocs(command: str) -> str:
    """`command` with every heredoc BODY - and its `<<WORD` operator - removed.

    A heredoc body is data on stdin, not words the shell runs. shlex tokenises
    it exactly like the command line, so a task file written with
    `cat > file <<EOF` handed the gates its own markdown as argv, and a
    paragraph describing a push was denied as a push.

    Two rules keep the strip from DELETING text that must still be scanned -
    both would be bypasses:

      1. The opener must sit outside quotes. `echo "see <<EOF in docs"` is a
         sentence, and reading it as an opener made every following line a
         heredoc body: a real `git push origin main` on the next line, an
         `rm -rf`, a redirect - all deleted before any gate saw them. An opener
         counts only when its `<<` OPERATOR sits outside quotes; the delimiter
         itself may be quoted, which is the ordinary `<<'EOF'` spelling, so the
         test is on the operator offset alone (mask_quoted preserves length, so
         the mask can be indexed by an offset into the original).
      2. A MISSING terminator keeps the remaining lines. The shell would indeed
         swallow them, but a gate that deletes text on the strength of an
         unterminated opener can be made to delete anything. Keeping them is
         the fail-closed direction: at worst a document is scanned as argv and
         gets denied, which is visible, rather than a command being hidden,
         which is not.

    Nothing is stripped at all when a shell could be executing the body
    (runs_a_shell)."""
    return split_heredocs(command)[0]


def expanding_heredoc_bodies(command: str) -> list:
    """The bodies of heredocs whose delimiter is UNQUOTED.

    `<<EOF` expands `$(...)` and backticks inside the body; `<<'EOF'` does not.
    The body is data either way - it is never argv - but a substitution in an
    unquoted body really does run, so those bodies are handed to
    command_substitutions() and to nothing else."""
    return [body for quoted, body in split_heredocs(command)[1] if not quoted]


def split_heredocs(command: str, any_shell: bool = False) -> tuple:
    """(text with the heredocs removed, [(delimiter-was-quoted, body), ...]). With a shell
    word among the tokens nothing is stripped, since the shell may be what runs the body;
    `any_shell` splits anyway, for a caller that only wants the bodies."""
    if "<<" not in command or (runs_a_shell(command) and not any_shell):
        return command, []
    lines = command.split("\n")
    mtext = mask_quoted(command)
    masked = mtext.split("\n")
    spans = arithmetic_spans(mtext)
    starts = [0]
    for text in lines:
        starts.append(starts[-1] + len(text) + 1)
    out, bodies, i = [], [], 0
    while i < len(lines):
        line = lines[i]
        base = starts[i]
        # The mask is line-aligned by construction (_mask_span keeps newlines),
        # so this bound never trims. It stays because when it DID trim, the
        # IndexError was caught by main() as an allow and every gate went off.
        # An unreadable mask line yields no openers, so the line is KEPT for the
        # gates to scan - the fail-closed direction, never a silent drop.
        mline = masked[i] if i < len(masked) else ""
        i += 1
        # An escaped `<<` and a shift inside `(( ))` are not openers: the shell runs the
        # lines behind them, so stripping those lines would hide them from every gate.
        openers = [m for m in HEREDOC_RE.finditer(line)
                   if m.start() < len(mline) and mline[m.start()] == line[m.start()]
                   and not escaped(line, m.start())
                   and not any(a <= base + m.start() < b for a, b in spans)]
        if not openers:
            out.append(line)
            continue
        # Find each body's terminator BEFORE dropping anything: one missing
        # terminator disqualifies the whole line (rule 2 above).
        end, terminated, found = i, True, []
        for m in openers:
            word, start = m.group(2), end
            while end < len(lines) and lines[end].strip() != word:
                end += 1
            _charge(end - start + 1)  # an opener with no terminator reads to the end
            if end >= len(lines):
                terminated = False
                break
            found.append((bool(m.group(1)), "\n".join(lines[start:end])))
            end += 1  # drop the terminator line too
        if not terminated:
            out.append(line)
            continue
        kept, pos = [], 0
        for m in openers:
            kept.append(line[pos:m.start()])
            pos = m.end()
        kept.append(line[pos:])
        out.append("".join(kept))
        bodies.extend(found)
        i = end
    return "\n".join(out), bodies


def gate_tokens(command: str) -> list | None:
    """shlex tokens of `command`, heredoc bodies removed and glued shell
    separators padded. None when the text cannot be tokenised - or is too complex
    to scan (too_complex), which every caller must refuse the same way."""
    if too_complex(command):
        return None
    try:
        return shlex.split(pad_separators(strip_heredocs(command)), posix=True)
    except ValueError:
        return None


def ungroup(segment: list) -> list:
    """`segment` without the shell grouping syntax that opens it: `(python x)`
    and `( python x )` open with `(`, `{ python x; }` with `{`, and a compound
    command's keyword (`then`, `do`, `else`, ...) sits in front of the command it
    introduces. None of those runs anything, so the word behind them is argv0."""
    out = list(segment)
    while out:
        head = out[0]
        if head in SHELL_RESERVED or not head.strip("("):
            out.pop(0)
        elif head.startswith("("):
            out[0] = head.lstrip("(")
        else:
            break
    # pad_separators leaves a group's `)` as a marker token of its own; it ends the
    # group and is no argument of the command in front of it (`(git push origin main)`).
    # Only the marker goes: a quoted `")"` is an operand (`git -C ")" push`).
    # The substitution and case-pattern markers end a word and nothing more. Only the
    # markers go: the tokens in front of a pattern's `)` stay, since a stray `)` can
    # be typed anywhere (`git -C x) push origin main`) and must not hide the git.
    out = [tok for tok in out if tok not in CLOSE_MARKERS]
    # A closer is no command, with or without the redirects that follow it
    # (`{ cat x; } 2>&1 | python -`): kept as a segment it would break the pipe chain.
    if out and out[0] in SHELL_CLOSERS and (len(out) == 1 or REDIR_TOKEN_RE.match(out[1])):
        return []
    return out


class SegmentPairs(list):
    """The result of segments_with_separators(): a plain list of (separator,
    tokens), plus `groups` - the (first, last) indices of every group (`{ ...; }`,
    `( ... )`, `if ... fi`, `for ... done`) that holds more than one command. A
    group's closing word is no segment, so without the spans a pipe after it
    could only see the command right behind the closer."""

    def __init__(self):
        super().__init__()
        self.groups = []
        # The spans of the groups a `( ... )` opens, single-command ones included: a
        # subshell's `cd` ends with it, a `{ ... }` group's does not.
        self.subshells = []


def group_openers(raw: list) -> list:
    """The group openers leading the RAW tokens of one segment, in order: `{`, `(`,
    `if`, `while`, `until`, and the loop word (`for`, `select`, `case`) behind them."""
    found, i = [], 0
    while i < len(raw) and (raw[i] in SHELL_RESERVED or not raw[i].strip("(")):
        if raw[i] in GROUP_OPENERS:
            found.append(raw[i])
        i += 1
    if i < len(raw) and raw[i] in GROUP_LOOPS:
        found.append(raw[i])
    return found


def group_marks(raw: list) -> tuple:
    """(openers, closers) the RAW tokens of one segment carry: the group openers
    leading it (see group_openers) and the closers - a group's `)` marker, or a lone
    `}` / `fi` / `done` / `esac` (see ungroup). The substitution and case-pattern
    markers close nothing."""
    closes = raw.count(GROUP_CLOSE)
    if raw and raw[0] in SHELL_CLOSERS and (len(raw) == 1 or REDIR_TOKEN_RE.match(raw[1])):
        closes += 1
    return len(group_openers(raw)), closes


def closer_redirects(raw: list) -> list:
    """The tokens behind a group's closer in `raw`, where its redirects sit:
    `} < f`, `done 2>&1 < f`, or the `< f` after a group's `)` marker."""
    if raw and raw[0] in SHELL_CLOSERS:
        return raw[1:]
    if GROUP_CLOSE in raw:
        return raw[len(raw) - raw[::-1].index(GROUP_CLOSE):]
    return []


def feed_group(pairs: list, first: int, operands: list) -> None:
    """Hand `< operand` to every interpreter of the group that starts at pairs[first].
    A redirect on a group's closer is the stdin of each command inside it, so
    `{ python - auto; } < approve.py` runs the script like `python - auto < approve.py`
    does. Only an interpreter gets it: nothing else turns stdin into code."""
    for k in range(first, len(pairs)):
        sep, seg = pairs[k]
        if runs_interpreter(exec_names_of(seg)):
            pairs[k] = (sep, seg + [tok for op in operands for tok in ("<", op)])


def segments_with_separators(command: str) -> list | None:
    """[(separator-before, tokens), ...] - one entry per simple command. The
    separator of the first entry is ''. None when the text cannot be tokenised.

    The separator is kept because a PIPE changes what the next command runs:
    `cat script.py | python` executes the script on the left. The list also
    carries `.groups` (SegmentPairs) for `{ cat script.py; echo; } | python`."""
    tokens = gate_tokens(command)
    if tokens is None:
        return None
    pairs, starts = SegmentPairs(), []

    def take(raw: list, sep: str) -> None:
        openers, closes = group_openers(raw), group_marks(raw)[1]
        starts.extend((len(pairs), opener == "(") for opener in openers)
        cmd = ungroup(raw)
        if cmd:
            pairs.append((sep, cmd))
        stdin = stdin_operands(closer_redirects(raw)) if closes else []
        for _ in range(closes):
            if starts:
                first, subshell = starts.pop()
                if subshell and first < len(pairs):
                    pairs.subshells.append((first, len(pairs) - 1))
                if first < len(pairs) - 1:
                    pairs.groups.append((first, len(pairs) - 1))
                if stdin:
                    feed_group(pairs, first, stdin)

    current, sep = [], ""
    for tok in tokens:
        if tok in SEPARATOR_TOKENS:
            take(current, sep)
            current, sep = [], tok
        else:
            current.append(tok)
    take(current, sep)
    return pairs


def command_segments(command: str) -> list | None:
    """Tokens of `command` grouped into simple commands, split on the shell
    separators. None when the text cannot be tokenised."""
    pairs = segments_with_separators(command)
    return None if pairs is None else [seg for _, seg in pairs]


def _argv0(segment: list) -> tuple:
    """(index of the word a simple command RUNS, whether a wrapper stood in
    front of it). The index is None when the segment runs nothing."""
    i, wrapped, lock = 0, False, False
    while i < len(segment):
        tok = segment[i]
        after_option = i > 0 and segment[i - 1].startswith("-")
        if REDIR_TOKEN_RE.match(tok):
            i += 2 if REDIR_BARE_RE.match(tok) else 1
        elif ASSIGNMENT_RE.match(tok) or tok.startswith("-"):
            i += 1
        elif WRAPPER_RE.match(tok):
            wrapped = True
            lock = lock or bool(LOCK_WRAPPER_RE.match(tok))
            i += 1
        elif wrapped and WRAPPER_OPERAND_RE.match(tok) and (after_option or not lock):
            i += 1
        elif lock:
            # flock's lock file, or its descriptor number, sits in front of the
            # command it runs: `flock f x/approve.py` runs the script, not `f`
            lock = False
            i += 1
        else:
            return i, wrapped
    return None, wrapped


def argv0_index(segment: list) -> int | None:
    """Index of the word a simple command actually RUNS: past leading
    `VAR=value` assignments, redirects (`2>&1 python x`), flags, and wrapper
    commands that run their own argument (`env`, `sudo`, `nohup`, `xargs`,
    `timeout 30`, `uv run`, `cmd /c`, ...). None when the segment runs
    nothing."""
    return _argv0(segment)[0]


def stdin_operands(segment: list) -> list:
    """Every `< file` operand of one simple command, glued or spaced."""
    out = []
    for n, tok in enumerate(segment):
        m = STDIN_REDIR_RE.match(tok)
        if not m:
            continue
        if m.group(1):
            out.append(m.group(1))
        elif n + 1 < len(segment):
            out.append(segment[n + 1])
    return out


def script_operand(segment: list, i: int) -> tuple | None:
    """(index, word) of the script the interpreter at segment[i] is handed as
    its first operand, or the `-m` module resolved to its file path
    (`pipeline.approve` -> `pipeline/approve.py`), else None.

    Redirects between the interpreter and the script are not operands. For
    python the flags are read the way python reads them, as short-option
    clusters: `-X utf8` and `-W ignore` take the NEXT word as their value, and
    `-m` ends a cluster with the module glued on (`-mapprovals`, `-Bmapprovals`)
    or as the next word (`-m approvals`, `-Bm approvals`). Taking `utf8` for the
    script is what let `python -X utf8 approve.py` through."""
    python = bool(PYTHON_RE.match(segment[i]))
    n = i + 1
    while n < len(segment):
        tok = segment[n]
        if REDIR_TOKEN_RE.match(tok):
            n += 2 if REDIR_BARE_RE.match(tok) else 1
            continue
        if not tok.startswith("-"):
            return n, tok
        n += 1
        if python and not tok.startswith("--"):
            for k, c in enumerate(tok[1:], 1):
                if not c.isalpha():
                    break
                glued = tok[k + 1:]
                if c == "m":
                    module = glued or (segment[n] if n < len(segment) else "")
                    return (n - 1 if glued else n), module.replace(".", "/") + ".py"
                if c in "XW":
                    n += 0 if glued else 1
                    break
                if c == "c":
                    break
        elif python and tok == "--check-hash-based-pycs":
            n += 1  # the one long python option that takes its value as the next word
        elif tok == "-m" and n < len(segment):
            return n, segment[n].replace(".", "/") + ".py"
    return None


def exec_tokens(segment: list) -> list:
    """[(index, word), ...] for the words ONE simple command actually runs: argv0
    (see argv0_index), plus - when argv0 is an interpreter - the script it is
    handed, whether as its first non-flag argument, on stdin (index -1), or as a
    `-m` module. `python .../approve.py`, `python < .../approve.py` and `python -m
    approve` all run that script; `git show -- x.py` does not run x.py.

    The `-m` operand went unread, and that was the whole of a bypass: the flag
    loop skipped `-m` as a flag and `approve` as its value, so
    `cd tools/pipeline && python3 -m approve --gate commit` named no
    script and passed every profile. A module is resolved to its file path so the
    script regexes, which anchor on a path separator, match it the same way they
    match the argument spelling.

    A wrapper has options of its own that this file cannot enumerate per wrapper
    (`sudo -u root`, `uv run --with pkg`, `timeout --signal KILL`), and the word
    behind such an option is then taken for argv0. So behind a wrapper every
    interpreter further along the segment counts as run too: more names than the
    shell runs is a deny at worst, fewer is a bypass."""
    i, wrapped = _argv0(segment)
    if i is None:
        return []
    found = [(i, segment[i])]
    if INTERPRETER_RE.match(segment[i]):
        found.extend((-1, name) for name in stdin_operands(segment))
        script = script_operand(segment, i)
        if script:
            found.append(script)
    first = i + 1
    if not wrapped and LAUNCHER_RE.match(segment[i]):
        wrapped = True
    elif not wrapped and FIND_RE.match(segment[i]):
        execs = [j for j in range(first, len(segment)) if FIND_EXEC_RE.match(segment[j])]
        if execs:
            wrapped, first = True, execs[0] + 1
    if wrapped:
        for j in range(first, len(segment)):
            if INTERPRETER_RE.match(segment[j]):
                found.extend((j + k if k >= 0 else k, name)
                             for k, name in exec_tokens(segment[j:]))
    return found


def exec_names_of(segment: list) -> list:
    """The words ONE simple command actually runs; see exec_tokens()."""
    return [name for _, name in exec_tokens(segment)]


def runs_interpreter(names: list) -> bool:
    """True when `names` (exec_names_of output) include an interpreter - not only
    as argv0, because a wrapper's option value can push the real one behind it."""
    return any(INTERPRETER_RE.match(name) for name in names)


def pipe_sources(pairs: list, n: int) -> list:
    """Indices of every earlier command in the unbroken pipe chain that feeds
    pairs[n]: `cat x | cat | python -` feeds the interpreter from BOTH cats, and
    `{ cat x; echo; } | python -` from every command of the group. The same chain
    feeds every command INSIDE a group that sits behind the pipe:
    `cat x | { echo; python -; }`."""
    out, groups = [], getattr(pairs, "groups", ())
    # A command inside a group that sits behind a pipe reads that pipe too:
    # `cat x/approve.py | { echo; python - auto; }` feeds the python.
    for first, last in groups:
        if first < n <= last and pairs[first][0] in PIPE_SEPS:
            out.extend(pipe_sources(pairs, first))
    while n and pairs[n][0] in PIPE_SEPS:
        last = n - 1
        first = min((f for f, g in groups if g == last), default=last)
        out.extend(range(first, last + 1))
        n = first
    return out


def executed_names(command: str) -> list | None:
    """Every word `command` actually runs, across all its simple commands.
    None when the text cannot be tokenised (callers gate that).

    A pipe INTO an interpreter runs what the commands before it emitted, so
    their operands count as executed: `cat x/approve.py | python`,
    `echo x/approve.py | xargs python` and `cat x/approve.py | cat | python -`
    all run the script the gate would otherwise have read as a path argument."""
    pairs = segments_with_separators(command)
    if pairs is None:
        return None
    names = []
    for n, (_, seg) in enumerate(pairs):
        seg_names = exec_names_of(seg)
        names.extend(seg_names)
        if runs_interpreter(seg_names):
            for k in pipe_sources(pairs, n):
                names.extend(tok for tok in pairs[k][1][1:] if not tok.startswith("-"))
    return names


# H: piping a test-suite run into a pager/filter deadlocks in Git Bash on
# Windows - a test child can inherit the pipe's write end, so the sink never
# sees EOF and blocks past any timeout, holding a live process behind it
# (orphaned `unittest discover` runs stay alive for hours, and a QA agent stalls
# for the full tool timeout). Any unittest or pytest run can spawn such a child,
# so a narrowed run (module list, -k, -p, a test id) is covered as well.
PIPED_SUITE_SINKS = frozenset({"head", "tail", "grep", "wc", "more", "less"})


def basename_no_ext(token: str) -> str:
    """`token` reduced to its bare, extension-stripped, lowercased filename -
    `C:/tools/tail.exe` and `tail` compare equal."""
    name = token.lower().replace("\\", "/").rsplit("/", 1)[-1]
    return re.sub(r"\.exe$", "", name)


# `python -m unittest`, `python -Im pytest`, `python -munittest`: the -m flag, alone or
# glued to its module (or to other single-letter flags), and the module name it takes.
TEST_MODULES = frozenset({"unittest", "pytest"})
MODULE_FLAG_RE = re.compile(r"^-[a-z]*m(.*)$")


def runs_test_module(low: list) -> bool:
    """True when a lowercased argv has a `-m unittest` / `-m pytest` (or `-munittest`) pair.
    Any `-m` counts, wherever it sits, so `python script.py -m unittest` is read as a test
    run too: fail-closed, like the pytest rule, which treats every `-m` alike."""
    for n, tok in enumerate(low):
        match = MODULE_FLAG_RE.match(tok)
        if not match:
            continue
        module = match.group(1) or (low[n + 1] if n + 1 < len(low) else "")
        if module.split(".")[0] in TEST_MODULES:
            return True
    return False


# `coverage run -m unittest`: a program that runs a test module for another program.
COVERAGE_RE = re.compile(r"^(?:.*[\\/])?coverage[\d.]*(?:\.exe)?$", re.IGNORECASE)
PYTEST_NAMES = frozenset({"pytest", "py.test"})


def runs_suite_at(segment: list, j: int) -> bool:
    """True when segment[j] starts a unittest / pytest run: a pytest binary, or an
    interpreter / `coverage` handed `-m unittest` / `-m pytest` further along."""
    if basename_no_ext(segment[j]) in PYTEST_NAMES:
        return True
    if INTERPRETER_RE.match(segment[j]) or COVERAGE_RE.match(segment[j]):
        return runs_test_module([t.lower() for t in segment[j:]])
    return False


def is_test_suite_segment(segment: list) -> bool:
    """True when `segment` (one simple command's tokens) is a unittest or pytest run of any
    shape: `unittest discover`, a bare `pytest`, or an interpreter / `coverage run` running
    `-m unittest` / `-m pytest` with whatever arguments follow (module list, `-k`, `-p`, test
    ids). Wrappers (`uv run`, `env`, `timeout 60`, `VAR=x`) are skipped by argv0_index.

    A wrapper's own option takes a value this file cannot enumerate per wrapper (`timeout -s
    KILL 60`, `env -u X`, `uv run --with pkg`), and that value is then taken for argv0. When
    argv0 follows an option behind a wrapper every later word is tried as the real command
    too, the way exec_tokens() does: more than the shell runs is a deny at worst.

    Not covered, because spelling alone cannot tell them from other commands: `coverage run`
    around a script, `tox`, `nox`, `make test`, `python tests/test_x.py`."""
    low = [t.lower() for t in segment]
    if "unittest" in low and "discover" in low:
        return True
    i, wrapped = _argv0(segment)
    if i is None:
        return False
    if runs_suite_at(segment, i):
        return True
    return wrapped and segment[i - 1].startswith("-") and any(
        runs_suite_at(segment, j) for j in range(i + 1, len(segment)))


def pipe_chain_sink(pairs: list) -> str:
    """The forbidden sink name when the pipe chain feeding a sink holds a test run anywhere:
    `run | tail`, `run | tee f | tail`, `{ run; } | tail`, `run 2>&1 | cat | tail`."""
    for n in range(1, len(pairs)):
        sep, seg = pairs[n]
        if sep not in PIPE_SEPS:
            continue
        i = argv0_index(seg)
        if i is None or basename_no_ext(seg[i]) not in PIPED_SUITE_SINKS:
            continue
        if any(is_test_suite_segment(pairs[k][1]) for k in pipe_sources(pairs, n)):
            return basename_no_ext(seg[i])
    return ""


def piped_test_suite_sink(command: str, _depth: int = 0) -> str:
    """The forbidden sink name when `command` pipes a test-suite invocation
    (unittest / pytest, any arguments, anywhere earlier in the same pipe chain) into head,
    tail, grep, wc, more or less - the shape that deadlocks (see PIPED_SUITE_SINKS above).
    '' when nothing matches, including when the text cannot be tokenised: this gate is
    additive on top of the suite commands, which already run elsewhere in
    the pipeline, so failing open here never hides a mutation another gate
    would have caught.

    The pipe may sit inside `$( ... )`, a backtick, `bash -c '...'` or an `eval` operand
    (`out=$(python -m unittest x 2>&1 | tail)` is the shape an agent reaches for when told
    to capture), so every nested body is read too, down to MAX_SHELL_DEPTH. Past that depth
    the body goes unread, as unparseable text does."""
    pairs = segments_with_separators(command)
    sink = pipe_chain_sink(pairs) if pairs else ""
    if sink or _depth >= MAX_SHELL_DEPTH:
        return sink
    for body in nested_command_bodies(command):
        sink = piped_test_suite_sink(body, _depth + 1)
        if sink:
            return sink
    return ""


def command_substitutions(command: str, _arith: bool = False) -> list:
    """The inner text of every `$( ... )` and backtick substitution, and of every
    process substitution `<( ... )` / `>( ... )` - bash runs that body as a command
    too (`cat <(git commit -m x)`), and an unquoted one is no word shlex can read.

    The shell runs these as commands; shlex does not know them, so
    `echo $(git push origin main)` tokenises to `$(git`, `push`, `main)` and no
    gate ever saw a `git` token, while the quoted `"$(git push)"` was a single
    token. Both are returned here as ordinary command strings for the caller to
    analyse recursively.

    Single quotes suppress substitution, so their content is skipped; double
    quotes do not. `$(( ... ))` is arithmetic, not a command - its own text is skipped,
    or its `>` would be read as a redirect, but a `$( )` or backtick inside it is
    returned (`_arith` marks such a body, where `>(` is a comparison, not a process
    substitution). An unbalanced opener yields the rest of the text (fail-closed: the
    caller then resolves what it can and refuses what it cannot).

    Heredocs are removed first, so a backtick inside a document being written
    is prose - but the body of an UNQUOTED heredoc is scanned too, because
    `<<EOF` really does expand a substitution written in it."""
    out = []
    if not _arith:
        # The text of an arithmetic span is no command line: it has no heredocs and no
        # comments, and is read as if double-quoted, so a quote in it protects nothing.
        text, _ = split_heredocs(command)
        for body in expanding_heredoc_bodies(command):
            out.extend(command_substitutions(body))
        command = text
    i, n, dq = 0, len(command), False
    _charge(n)
    while i < n:
        ch = command[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "$" and _skip_dollar_pair(command, i) != i:
            i += 2
            continue
        if ch == "$" and dq and command.startswith("${", i):
            # a parameter expansion inside double quotes holds quotes of its own, and
            # may hold a substitution that runs
            j = _pair_end(command, i + 2, "}")
            if j > 0:
                out.extend(command_substitutions(command[i + 2:j - 1]))
                i = j
                continue
        if ch == '"':
            if not _arith:
                dq = not dq
            i += 1
            continue
        if ch == "$" and not dq and not _arith:
            j = _ansi_end(command, i)
            if j > 0:
                i = j
                continue
        if ch == "'" and not dq and not _arith:
            j = command.find("'", i + 1)
            i = n if j < 0 else j + 1
            continue
        if ch == "$" and command.startswith("$[", i):
            # legacy arithmetic: a quote in it protects nothing, a substitution in it runs
            j = _pair_end(command, i + 2, "]")
            if j > 0:
                out.extend(command_substitutions(command[i + 2:j - 1], True))
                i = j
                continue
        if ch == "(" and not dq and command.startswith("((", i):
            j = _arith_end(command, i + 2)
            if j > 0:
                out.extend(command_substitutions(command[i + 2:j - 2], True))
                i = j
                continue
        if ch == "`":
            j = command.find("`", i + 1)
            out.append(command[i + 1:] if j < 0 else command[i + 1:j])
            if j < 0:
                break
            i = j + 1
            continue
        if ch in ("$" if _arith else "$<>") and command.startswith(ch + "(", i) and (ch == "$" or not dq):
            if command.startswith("$((", i):
                # Arithmetic is no command, but a substitution inside it runs.
                j = _arith_end(command, i + 3)
                if j > 0:
                    out.extend(command_substitutions(command[i + 3:j - 2], True))
                    i = j
                    continue
            # Quotes pair up inside the body, so a `(` or `)` in one is text
            # (`$(grep -c "it(" f)`): the parenthesis count below read it as
            # structure and cut the body in the wrong place. Quotes
            # that do not pair up fall back to counting parentheses alone.
            j = _subst_end(command, i + 2)
            if j > 0:
                _charge(j - i)
                out.append(command[i + 2:j - 1])
                i = j
                continue
            _charge(4 * (n - i))  # the pairing failed after reading to the end
            depth, j = 1, i + 2
            while j < n:
                if command[j] == "(":
                    depth += 1
                elif command[j] == ")":
                    depth -= 1
                    if not depth:
                        break
                j += 1
            if depth:
                out.append(command[i + 2:])
                break
            out.append(command[i + 2:j])
            i = j + 1
            continue
        i += 1
    return out


def eval_operands(command: str) -> list:
    """The string operands of every `eval` in `command`. What eval runs is a
    command, so the operand is analysed as one."""
    segments = command_segments(command)
    if segments is None:
        return []
    out = []
    for seg in segments:
        i = argv0_index(seg)
        if i is not None and EVAL_RE.match(seg[i]):
            out.extend(tok for tok in seg[i + 1:] if not tok.startswith("-"))
    return out


def eval_redirect(command: str, _depth: int = 0) -> str:
    """The `eval` operand carrying a redirect operator, or ''.

    Its TARGET cannot be resolved - that is the whole point of eval, and
    `eval 'ls > $X'` after `X=/dev/null` is the shape that motivates this. So
    the operator alone is refused, rather than guessing at the target. An eval
    with no redirect operator in it is not this function's business."""
    for operand in eval_operands(command):
        if ANY_REDIR_RE.search(operand):
            return operand
    if unscannable_depth(command, _depth):
        return DEPTH_EXCEEDED
    for body in nested_command_bodies(command):
        hit = eval_redirect(body, _depth + 1)
        if hit:
            return hit
    return ""


# Windows drops trailing dots and spaces from a file name (`python
# .../mode.py. --show` runs the script), and a `)` closing a `( ... )` group is
# glued to the last word, so the name may carry either behind `.py`.
APPROVE_SCRIPT_RE = re.compile(r"(?:^|[\\/])approve\.py[. )]*$", re.IGNORECASE)


def runs_approve_script(command: str, _depth: int = 0) -> bool:
    """True when approve.py is INVOKED (not merely named as a path argument).

    Fail-closed on untokenisable text. Nested `sh -c` bodies are unwrapped, the
    same layering git resolution uses."""
    names = executed_names(command)
    if names is None:
        return True
    if any(APPROVE_SCRIPT_RE.search(n) for n in names):
        return True
    if unscannable_depth(command, _depth):
        return True
    return any(runs_approve_script(body, _depth + 1)
               for body in nested_command_bodies(command))


def shell_c_bodies(command: str) -> list:
    """The `-c` argument of every nested sh-family shell in `command`.

    shlex removes the quoting, so the body comes back as a plain command string
    the caller can scan exactly like a top-level one. Same two-layer shape the
    file already uses for git (git_invocations plus a nested-body pass): argv
    walking is the real check, and this is what stops a quoted subshell from
    being scanned as an empty string."""
    tokens = gate_tokens(command)
    if tokens is None:
        return []
    bodies = []
    for i, tok in enumerate(tokens):
        if CMD_RE.match(tok):
            # `cmd /c "python x"`: cmd's switches open with `/` (`//` under git-bash).
            for j in range(i + 1, len(tokens)):
                if not tokens[j].startswith("/"):
                    break
                if WRAPPER_OPERAND_RE.match(tokens[j]) and j + 1 < len(tokens):
                    bodies.append(tokens[j + 1])
                    break
            continue
        if COMMAND_OPTION_RE.match(tok):
            # `flock f -c 'cmd'`, `su root -c 'cmd'`: the body is the option's
            # argument, and positionals may stand in front of the option.
            for j in range(i + 1, len(tokens)):
                arg = tokens[j]
                if arg in SEPARATOR_TOKENS:
                    break
                if arg.startswith("--command="):
                    bodies.append(arg.partition("=")[2])
                    break
                if arg == "--command" or (arg.startswith("-") and not arg.startswith("--")
                                          and arg.endswith("c")):
                    if j + 1 < len(tokens):
                        bodies.append(tokens[j + 1])
                    break
            continue
        if not SHELL_TOKEN_RE.match(tok):
            continue
        for j in range(i + 1, len(tokens)):
            arg = tokens[j]  # not `tok`: that is the outer loop's shell token
            if not arg.startswith("-"):
                break  # a positional argument: this shell runs a script, not -c
            # `-c`, and the clusters that end in it (`-lc`, `-ec`, `-xc`) - a
            # shell takes the command as the argument of whichever cluster ends
            # with c, so matching only the bare `-c` missed `bash -lc "..."`.
            if arg == "-c" or (not arg.startswith("--") and arg.endswith("c")):
                if j + 1 < len(tokens):
                    bodies.append(tokens[j + 1])
                break
    return bodies


def nested_command_bodies(command: str) -> list:
    """Every command string `command` carries INSIDE itself: a nested shell's
    `-c` body, an `eval` operand, and the inner text of a `$( ... )` or
    backtick substitution.

    One list, because every gate that recurses needs all three and any gate
    that knows only some of them is a bypass with extra steps.

    Substitutions are FLATTENED (substitution_bodies), so they all arrive at
    one depth charge; only a nested shell or an eval costs a level."""
    _charge(len(command) + 64)
    return (shell_c_bodies(command) + eval_operands(command)
            + substitution_bodies(command))


def substitution_bodies(command: str, _limit: int = 64) -> list:
    """Every `$( ... )` / backtick body in `command`, transitively flattened.

    A substitution is not a nested shell, so it must not cost recursion depth.
    Otherwise `echo $($($($(git push origin main))))` would exhaust
    MAX_SHELL_DEPTH and be ALLOWED against a protected branch. Each `$(` is two
    characters; the depth ceiling is there for `sh -c` and
    `eval`, which is where each level really is a separate shell. Flattening
    here means an arbitrarily deep stack of substitutions is resolved at the
    single charge the outermost one pays.

    `_limit` caps pathological input; the bodies a real command carries are few."""
    out, queue = [], command_substitutions(command)
    while queue and len(out) < _limit:
        body = queue.pop(0)
        out.append(body)
        queue.extend(command_substitutions(body))
    if queue:
        # Past the cap the rest must not be dropped: `echo $(:) x64 $(git push origin
        # main)` would hide the push. They are kept as
        # ONE more body, a line each, so every later gate still reads them.
        out.append("\n".join(queue))
    return out


TOO_COMPLEX = ("command too complex to check: it nests more shells, substitutions and "
               "quotes than the gate scans, so what it runs cannot be told and it is refused")


def _scan_walk(command: str, depth: int) -> None:
    """The work the recursing gates do on `command`, charged to the budget: the
    heredoc strip, the quote mask, and every nested body down to MAX_SHELL_DEPTH."""
    mask_quoted(strip_heredocs(command))
    if depth < MAX_SHELL_DEPTH:
        for body in nested_command_bodies(command):
            _scan_walk(body, depth + 1)


@functools.lru_cache(maxsize=256)
def _too_complex(command: str) -> bool:
    global _SCAN
    _SCAN = [SCAN_BUDGET + SCAN_PER_CHAR * len(command)]
    try:
        _scan_walk(command, 0)
        return False
    except ScanBudgetExceeded:
        return True
    finally:
        _SCAN = None


def too_complex(command: str) -> bool:
    """True when scanning `command` takes more than SCAN_BUDGET characters of work.
    Every caller must refuse it, as it refuses an unparseable one: the gate cannot
    say what the command runs, and it cannot afford to find out.

    Asked from inside the walk itself (gate_tokens() is called by the primitives
    the walk uses) it answers False, so the budget is never reset half way."""
    return _SCAN is None and _too_complex(command)


DEPTH_EXCEEDED = (f"nested shell deeper than MAX_SHELL_DEPTH ({MAX_SHELL_DEPTH}) "
                  f"- the inner body was never scanned, so it is refused")


def unscannable_depth(command: str, _depth: int) -> bool:
    """True when the recursion budget is spent and a nested body remains.

    Every recursing gate treats this as a HIT. Exceeding the depth must not be a
    silent allow, which would make the ceiling a bypass instead of a limit:
    whatever the gate could not read, it would wave through. Refusing costs a legitimate
    4-shells-deep command a deny it can rewrite; allowing costs the gate.

    The scan budget is checked at the root visit (too_complex): the gates call
    this once per visit, and a command that would take minutes to walk is a hit
    before the first visit starts."""
    if _depth == 0 and too_complex(command):
        return True
    return _depth >= MAX_SHELL_DEPTH and bool(nested_command_bodies(command))


def redirect_write_fragments(command: str, _depth: int = 0, nested: bool = True) -> Iterator[str]:
    """Yield every file-writing redirect fragment of `command`, nested bodies
    included. The first one is redirect_write_target(); the whole sequence is
    what check_bare_nul() needs, because a bare NUL can follow a legitimate
    write (`ls > out.txt 2>NUL`). `nested=False` stops at the text itself, for a
    caller that walks the bodies on its own."""
    if _depth == 0 and too_complex(command):
        yield TOO_COMPLEX
        return
    command = strip_heredocs(command)
    for m in REDIR_RE.finditer(mask_quoted(command)):
        # Offsets index the original, so the reported fragment and the target
        # test both read the real text rather than the mask's filler.
        target = command[m.start("t"):m.end("t")].strip("'\"")
        # A `)` or backtick that closes a command substitution is glued to the
        # target class (`$(ls 2>&1)` reads `1)`), so it is dropped for the dup
        # test only. `>&x)` and `>&2-x` still name a file.
        if m.group("op").endswith("&") and DUP_TARGET_RE.fullmatch(target.rstrip(")`")):
            continue  # descriptor dup, e.g. 2>&1 - not a file write
        if target.lower() in DISCARD_TARGETS:
            continue  # discard sink - not a tree mutation
        yield command[m.start():m.end()].strip()
    if unscannable_depth(command, _depth):
        yield DEPTH_EXCEEDED
        return
    if not nested:
        return
    for body in nested_command_bodies(command):
        yield from redirect_write_fragments(body, _depth + 1)


def redirect_write_target(command: str, _depth: int = 0) -> str:
    """Return the file-writing redirect fragment, or '' if the command only dups
    descriptors (2>&1) or discards output (/dev/null). A bare NUL is a write.

    Nested `sh -c "..."` bodies are unwrapped and scanned recursively, because
    mask_quoted() blanks the quoted body and would otherwise report ''.

    KNOWN LIMITATION - this is textual, so it sees only a body written out in
    the command itself. A body built at runtime (`bash -c "$CMD"`), decoded
    (`base64 -d | sh`), fed through stdin (`echo ... | sh`), or held in a script
    file invoked by path stays invisible here. Nesting deeper than
    MAX_SHELL_DEPTH shells is equally invisible: the unwrapping stops there, so a
    redirect at depth 4 or below is not seen. The ceiling stays on purpose -
    building that command is harder than the runtime-body bypass above, which
    this can never catch anyway - but do not read a pass as proof of no
    redirect. Those need the profile's other layers, not a bigger regex."""
    return next(redirect_write_fragments(command, _depth), "")


# The NUL-only twin of DEV_NULL_REDIR_RE, kept as a second net behind REDIR_RE
# (which sees a glued `ls>NUL` too). The operator list is wider
# than DEV_NULL_REDIR_RE's `[<>&]{0,2}[<>]`, which cannot match `>&NUL` or
# `>|NUL` at all. A bare `<` only reads, so it is not listed. A path-qualified
# glued NUL (`ls>./NUL`) is NOT matched here: redirect_write_fragments() yields
# it and check_bare_nul() compares its last path component.
#
# This net is not redundant: `ls>NUL:` is the one spelling ONLY it
# catches. REDIR_RE reports the target `NUL:`, whose last path component is not
# `nul`, so the loop lets it through. Whether the colon survives on disk is
# unknown; denying it is the cautious side. test_nul_entry pins it.
# The lookbehind skips only the second character of `>>` / `<>`; an arrow
# (`ls ->NUL`) is a real redirect in the shell and is not skipped.
NUL_REDIR_RE = re.compile(
    r"(?<![<>])(?:(?<!\d)\d+)?(?:&>>?|<>|>[>&|]?)\s*['\"]?nul['\"]?(?![\w./-])", re.IGNORECASE)


def redirects_to_bare_nul(command: str, _depth: int = 0) -> bool:
    """True when `command` redirects to a bare NUL through an operator outside
    quotes, heredoc bodies and nested bodies included. Same layering as
    redirects_to_dev_null(): a quoted sentence about `2>NUL` is not a redirect,
    a quoted TARGET (`ls>"NUL"`) still is, and a nested body too deep to scan
    counts as a hit."""
    text = strip_heredocs(command)
    masked = mask_quoted(text)
    if any(masked[m.start()] == text[m.start()] for m in NUL_REDIR_RE.finditer(text)):
        return True
    if unscannable_depth(command, _depth):
        return True
    return any(redirects_to_bare_nul(body, _depth + 1)
               for body in nested_command_bodies(command))


def check_nul_redirect(command: str) -> int:
    """Deny a redirect to NUL that NUL_REDIR_RE reads, glued or spaced, outside
    quotes and heredoc bodies. readonly and docs call this on top of
    bash_mutates(), which denies every file write in either
    spelling, so here it adds the NUL explanation and the one spelling the
    fragment loop of check_bare_nul() cannot see (`ls>NUL:`); check_bare_nul()
    calls it for the dev profile and the main thread."""
    if redirects_to_bare_nul(command):
        return deny(f"A redirect to NUL is denied in every profile. {BARE_NUL_NOTE}")
    return allow()


def check_bare_nul(command: str) -> int:
    """Deny a redirect to a NUL entry in EVERY profile. The readonly,
    docs and orchestrator gates already deny any file write; the dev profile
    allows ordinary ones, so it needs this on top. It checks every fragment, not
    just the first, so `ls > out.txt 2>NUL` is caught too, and compares the last
    path component, so `> ./NUL` and `> /tmp/NUL` create the same undeletable
    entry and are denied with it. `nul.txt` stays allowed: under
    git-bash it is a regular file Python can delete. A glued operator
    (`ls>NUL`, `ls>./NUL`) is a fragment like a spaced one, so the
    loop catches it; check_nul_redirect() is the net behind it for `ls>NUL:`."""
    for frag in redirect_write_fragments(command):
        target = redirect_target(frag).strip("'\"`)")
        if re.split(r"[\\/]", target)[-1].lower() == "nul":
            return deny(f"Redirect to NUL ('{frag}') is denied in every profile. "
                        f"{BARE_NUL_NOTE}")
    return check_nul_redirect(command)


# --- Orchestrator gate (config: pipeline.json "orchestrator_gate") ---
# The main thread coordinates; it never authors code. Writes are allowed only
# under the bookkeeping allowlist. Subagent tool calls skip this (they carry an
# agent identity in the hook payload and are governed by agent_gate.py).
#
# The allowlisted directory trees, in ONE place: orch_allowed_path() iterates
# this tuple and the deny message formats it, so a tree can never be accepted
# without being named to the orchestrator it was denied to.
# Lowercase, trailing slash, plain prefixes only - README*, the root CLAUDE.md,
# ~/.claude/plans/ and extra_allow globs are special cases handled below.
ORCH_ALLOW_PREFIXES = (".claude/", ".agentry/", "docs/")
# A README file and nothing else: the basename is `readme` or `readme.md|rst|txt`.
# A prefix match would let `readme_gen.py` through.
# agent_gate imports this same object - one pattern, two gates.
README_RE = re.compile(r"(^|[\\/])readme(\.(md|rst|txt))?$", re.IGNORECASE)
ORCH_SED_RE = re.compile(r"\bsed\s+(-\w*\s+)*-i", re.IGNORECASE)
ORCH_TEE_RE = re.compile(r"\btee\s+(?:-\w+\s+)*(?P<t>[^\s;|&]+)", re.IGNORECASE)
ORCH_PATCH_RE = re.compile(r"(^|[\s;|&])(patch\b|git\s+apply\b|git\s+am\b)", re.IGNORECASE)


def normalize(path: str) -> str:
    """Lowercase posix spelling with `..` resolved, so `docs/../src/a.py` is judged
    as the `src/a.py` it names and not as the `docs/` prefix it starts with. The
    single definition: orch_allowed_path(), is_bookkeeping() and agent_gate all
    judge the path this returns."""
    return posixpath.normpath(path.replace("\\", "/").lower())


def is_root_claude_md(path: str) -> bool:
    """The repository-root CLAUDE.md, resolved against the project root. Root only:
    a CLAUDE.md inside an application tree is not the document the technical-writer
    owns."""
    if is_unc(path):
        return False
    p = Path(path)
    if not p.is_absolute():
        p = state.ROOT / p
    try:
        return p.resolve().relative_to(state.ROOT.resolve()).as_posix().lower() == "claude.md"
    except (OSError, ValueError):
        return False


def strip_streams(path: str) -> str:
    """`path` without NTFS alternate-data-stream suffixes: `pipeline.json::$DATA`
    and `pipeline.json:x` name the same file as `pipeline.json` (on
    Windows), and `state::$INDEX_ALLOCATION/x` names the directory. A colon after
    the drive letter is kept."""
    p = path.replace("\\", "/")
    drive = ""
    if re.match(r"^[A-Za-z]:", p):
        drive, p = p[:2], p[2:]
    return drive + "/".join(part.split(":", 1)[0] for part in p.split("/"))


MSYS_DRIVE_RE = re.compile(r"^/([A-Za-z])(?=/|$)")


def msys_to_win(path: str) -> str:
    """`/e/dir/file` is how a POSIX-style shell on Windows spells `E:/dir/file`.
    Native Windows resolves the first as a path on the current drive, so a gate that
    only realpath()s it never sees the tree the shell will open."""
    return MSYS_DRIVE_RE.sub(lambda m: m.group(1).upper() + ":", path)


# A UNC path (`\\server\share`, `//server/share`, `\\?\UNC\server\share`) is a network
# location: realpath() on it opens a connection to a host the agent named, which can
# stall a hook past its timeout (and a timeout is an allow) and leaks credentials to
# that host. The gates never resolve one; a caller that must judge it denies.
UNC_RE = re.compile(r"^[\\/]{2,}[^\\/]")


def is_unc(path: str) -> bool:
    """True for a path that starts with two or more separators (either slash), which
    on Windows is a UNC share, an extended-length path or a device path. Three or
    more still count: `///host/share` resolves to the share on Windows."""
    return bool(UNC_RE.match(str(path).strip().strip("'\"")))


def safe_realpath(path: str) -> str:
    """os.path.realpath, except that a UNC path is only normalised lexically, so
    no network host is contacted."""
    return os.path.normpath(path) if is_unc(path) else os.path.realpath(path)


def path_forms(path: str, cwd: str = "") -> list:
    """Every spelling of `path` a gate has to judge: as written (stream suffixes
    removed) and its real location. realpath folds `..`, case, 8.3 short names,
    junctions and symlinks, so `evil/approvals` through a junction onto
    `.agentry/state` is judged as the state file it is. A relative path resolves
    against the payload `cwd` when that is absolute, else the project root."""
    raw = strip_streams(path.strip().strip("'\""))
    if not raw:
        return []
    forms = [raw]
    if is_unc(raw) or is_unc(msys_to_win(raw)):
        return forms  # never resolved; see UNC_RE
    base = cwd if cwd and os.path.isabs(cwd) else str(state.ROOT)
    for spelling in dict.fromkeys([raw, msys_to_win(raw)]):
        joined = os.path.join(base, spelling)
        if is_unc(joined):
            continue  # a UNC cwd makes even a relative path a network path
        try:
            forms.append(os.path.realpath(joined))
        except (OSError, ValueError):
            pass
    return forms


# The LIVE harness: the gate code and hook wiring that run in every session (the
# plugin root this code runs from, see is_live_harness), the agent definitions that
# name the gate profile, and the rules, skills and commands every agent loads as
# instructions. A dev or docs agent that can write them can switch the gates off for
# the next call (hook edits are live) or rewrite what the next agent is told. Only
# the copy that is LIVE counts: the project ROOT's `.claude/` and the plugin
# root the running scripts sit in. A checkout of the harness source elsewhere
# (src/plugin) is ordinary code the User reads at the commit checkpoint.
# `tools` stays in the pattern while a live config can still execute
# <root>/.claude/tools/... (artifact_gate.py and ui_evidence.py under {root}, the
# statusLine status_line.py); the plugin root is covered separately by
# is_live_harness.
LIVE_HARNESS_RE = re.compile(
    r"\.claude/(?:(?:tools|rules|skills|commands)(?:/.*)?|agents|agents/[^/]+\.md|settings[^/]*\.json)")
# Anything inside a `.git` directory, of ANY repo (hooks, config, info/attributes): a
# hook or an `include.path` runs code at the next git call, outside every gate. NTFS
# drops trailing dots and spaces from a name, so `.git.` and `.git ` are `.git`. The
# `.git` file of a worktree counts too (its `gitdir:` line redirects the repo).
GIT_DIR_RE = re.compile(r"(?:^|/)\.git[. ]*(?:/|$)")


def is_live_harness(path: str, cwd: str = "") -> bool:
    """True when `path` resolves to <ROOT>/.claude/{rules,skills,commands}/**,
    <ROOT>/.claude/settings*.json, <ROOT>/.claude/agents/*.md, <ROOT>/.mcp.json, to
    anything inside the plugin root these scripts run from (the gate code, the hook
    registration, the skills), or to anything inside a `.git` directory of any repo."""
    if is_unc(path):
        return True  # a network path cannot be judged, so no subagent may write it
    root = normalize(os.path.realpath(state.ROOT))
    plugin = normalize(os.path.realpath(state.paths.PLUGIN_ROOT))
    for form in path_forms(path, cwd):
        p = normalize(form)
        if GIT_DIR_RE.search(p):
            return True
        if p == plugin or p.startswith(plugin + "/"):
            return True
        if p.startswith(root + "/"):
            rel = p[len(root) + 1:]
            if rel == ".mcp.json" or LIVE_HARNESS_RE.fullmatch(rel):
                return True
    return False


# Every tool that writes a file. Claude Code 2.1.295 lists them as
# Write, Edit, MultiEdit, NotebookEdit; each hook matcher must name all four.
EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")


def edit_target(tool: str, ti: dict) -> tuple[str, str]:
    """(path, new text) of one file-writing tool call, for the path and dash checks."""
    if tool == "NotebookEdit":
        return str(ti.get("notebook_path", "")), str(ti.get("new_source", ""))
    path = str(ti.get("file_path", ""))
    if tool == "MultiEdit":
        edits = ti.get("edits")
        if not isinstance(edits, list):
            return path, ""
        return path, "\n".join(str(e.get("new_string", "")) for e in edits
                               if isinstance(e, dict))
    return path, str(ti.get("new_string", "") or ti.get("content", ""))


def orch_cfg() -> dict:
    cfg = state.load_pipeline().get("orchestrator_gate", {})
    return cfg if isinstance(cfg, dict) else {}


def orch_enabled() -> bool:
    return bool(orch_cfg().get("enabled"))


def orch_allowed_path(file_path: str, directory: bool = False) -> bool:
    """Bookkeeping allowlist for the orchestrator: the .claude/, .agentry/ and docs/
    trees of the PROJECT ROOT, README*, the root CLAUDE.md, the harness plan scratch
    (~/.claude/plans/), plus configurable extra_allow globs (matched
    repo-relative).

    The trees are matched at the root only: the path is resolved against the project
    root first, so `app/docs/x.py` and `src/.claude/x.md` are application files, not
    bookkeeping, and an absolute spelling of them is judged the same way.

    .agentry/ is on the list because the work product lives there: task files,
    plans, specs and run state are exactly what the orchestrator is supposed to
    write.

    `directory` is for a DESTINATION (`cp a docs`, `mkdir -p docs`): normpath drops a
    trailing slash, so a bare tree is judged as `<tree>/x`. A bare tree is not allowed as
    anything else - `rm -rf docs` and `mv .agentry x` remove it."""
    if is_unc(file_path):
        return False
    if README_RE.search(normalize(file_path)):
        return True
    p = Path(file_path)
    if not p.is_absolute():
        p = state.ROOT / p
    try:
        root = state.ROOT.resolve()
    except (OSError, ValueError):
        return True  # fail-open: the project root itself cannot be resolved
    # A path the OS cannot resolve (an embedded NUL) is judged as written, against the root as
    # written: it must not slip through as an error.
    try:
        real = p.resolve()
    except (OSError, ValueError):
        real, root = Path(os.path.normpath(p)), Path(os.path.normpath(state.ROOT))
    try:
        rel = real.relative_to(root).as_posix()
    except ValueError:
        # outside the project root: only the harness plan area is legal
        # (under_home_claude() already handled the rest of ~/.claude/)
        home_plans = (Path.home() / ".claude" / "plans").resolve()
        return real == home_plans or home_plans in real.parents
    tree = rel.lower() + "/" if directory else rel.lower()
    if any(tree.startswith(prefix) for prefix in ORCH_ALLOW_PREFIXES):
        return True
    if rel.lower() == "claude.md":
        return True
    import fnmatch
    for pattern in orch_cfg().get("extra_allow", []):
        if fnmatch.fnmatch(rel, str(pattern)) or fnmatch.fnmatch(rel.lower(), str(pattern).lower()):
            return True
    return False


def orch_check_edit(file_path: str, cwd: str = "") -> int:
    """Verdict on an Edit/Write of the main thread. A relative path lands where the payload
    cwd puts it (the session's directory moves with a `cd`), so it is joined onto an absolute
    cwd the way path_forms() does and judged there; with no usable cwd it is judged against the
    project root."""
    if not orch_enabled():
        return allow()
    judged = file_path
    if re.match(r"~(?:[\\/]|$)", file_path):
        # The file tools expand a leading `~` to the home directory; it is no relative name.
        judged = os.path.expanduser(file_path)
    if cwd and os.path.isabs(cwd) and not Path(judged).is_absolute():
        judged = os.path.join(cwd, file_path)
    if orch_allowed_path(judged):
        return allow()
    trees = ", ".join(ORCH_ALLOW_PREFIXES)
    return deny(f"Orchestrator never writes code: '{file_path}' is outside the bookkeeping "
                f"allowlist ({trees} of the project root, README*, root CLAUDE.md). Dispatch "
                f"the owning agent via the Agent tool instead. (orchestrator_gate - see "
                f".claude/rules/orchestration.md)")


# What the shell rewrites before a command runs, so the word as written does not say
# where the write lands: a variable or substitution, a leading `~`, a brace expansion.
ORCH_EXPANSION_RE = re.compile(r"[$`]|^~|\{[^{}]*(?:,|\.\.)[^{}]*\}")
# Returned by orch_unplaced_write for a command text the tokeniser cannot read.
ORCH_UNTOKENISED = "<untokenisable command>"
ORCH_GIT_LOCK_RE = re.compile(r"(?:^|/)\.git/index\.lock$", re.IGNORECASE)


def orch_housekeeping(name: str, tok: str) -> bool:
    """`rm` of a stray NUL entry (any directory) or of a git `index.lock`: the session
    cleanup the quality standard documents, allowed wherever it points."""
    path = tok.replace("\\", "/")
    return name == "rm" and (path.rsplit("/", 1)[-1].lower() == "nul"
                             or bool(ORCH_GIT_LOCK_RE.search(path)))


def orch_unplaced(command: str, cwd: str = "") -> tuple:
    """(path, kind) of the first thing `command` writes that lies outside the orchestrator
    allowlist or cannot be placed, else ('', ''). The operands are agent_gate's
    (orch_write_operands: redirects, every shell writer, the git calls that rewrite the
    working tree), each judged where it resolves: against the directory its own command
    runs in, after any `cd` before it. The kinds: "untokenised" (a command text the
    tokeniser cannot read that holds a writer, ORCH_UNTOKENISED), "expansion" (an operand
    the shell expands, ORCH_EXPANSION_RE), "unplaced" (a write no text places: a directory
    a `cd` lost, an operand list built at run time), "redirect" and "writer". `rm` of a NUL
    entry or of `.git/index.lock` is the documented cleanup (orch_housekeeping). May raise:
    orch_check_bash is where the main thread fails open. The import is lazy because
    agent_gate imports this module."""
    import agent_gate

    for text in orch_scan_texts(command):
        if agent_gate.walk_segments(text, cwd) is None and (
                agent_gate.bash_mutates(text)
                or agent_gate.raw_pattern_hit(text, agent_gate.UNTOKENISED_WRITER_BASH)):
            return ORCH_UNTOKENISED, "untokenised"
    for tok, dirs, writer, destination in agent_gate.orch_write_operands(command, cwd):
        tok = tok.strip().strip("'\"")
        if not tok or orch_housekeeping(writer, tok):
            continue
        if ORCH_EXPANSION_RE.search(tok):
            return tok, "expansion"
        if dirs is None:
            return tok, "unplaced"
        joined = msys_to_win(strip_streams(tok))
        for base in dirs:
            if base is None and not os.path.isabs(joined):
                return tok, "unplaced"
            if not orch_allowed_path(joined if base is None else os.path.join(base, joined),
                                     directory=destination):
                return tok, "redirect" if writer == "redirect" else "writer"
    return "", ""


def orch_unplaced_write(command: str, cwd: str = "") -> str:
    """The path of orch_unplaced(), else ''."""
    return orch_unplaced(command, cwd)[0]


def orch_allow_note() -> str:
    """What the orchestrator may write, for a deny: the trees, and the project's own
    `extra_allow` patterns when it has any."""
    extra = orch_cfg().get("extra_allow", [])
    extra = [str(p) for p in extra] if isinstance(extra, list) else []
    note = f"{', '.join(ORCH_ALLOW_PREFIXES)} of the project root, README*, root CLAUDE.md"
    return note + (f", and by this project's extra_allow: {', '.join(extra)}" if extra else "")


def orch_check_bash(command: str, cwd: str = "") -> int:
    """Deny shell-based file authoring by the orchestrator: redirects and tee
    into non-allowlisted paths, writers (cp, mv, rm, ...) naming one, in-place
    editors, patch application. Pipeline tooling, read-only git and the
    approval-gated commit/push flow stay intact."""
    if not orch_enabled():
        return allow()
    # The two scans below are plain-text regexes, so words that DESCRIBE a forbidden
    # edit read as the edit: a heredoc body (a task file that mentions `sed -i`)
    # and a quoted argument (`printf '- sed -i x' >> task.md`). They run
    # on each command text with heredoc bodies removed and quoted spans blanked, as
    # redirect_write_fragments() already does; a nested shell, eval or substitution
    # body is a text of its own, so `bash -c "sed -i ..."` is still seen.
    for text in orch_scan_texts(command):
        masked = mask_quoted(strip_heredocs(text))
        if ORCH_SED_RE.search(masked):
            return deny("Orchestrator never edits files in place (sed -i). Use Edit for "
                        "bookkeeping files or dispatch the owning agent. (orchestrator_gate)")
        if ORCH_PATCH_RE.search(masked):
            return deny("Orchestrator never applies patches (patch / git apply). Dispatch "
                        "the owning agent instead. (orchestrator_gate)")
    # The main thread fails open on a reader error, as trunk_bash_write does.
    try:
        target, kind = orch_unplaced(command, cwd)
    except Exception:
        return allow()
    if not target:
        return allow()
    instruction = "Write inside the allowlist, or dispatch the owning agent. (orchestrator_gate)"
    if kind == "redirect":
        why = (f"the redirect '> {target}' lies outside the bookkeeping allowlist "
               f"({orch_allow_note()})")
    elif kind == "untokenised":
        why = ("the command cannot be tokenised (an unbalanced quote?) and holds a writer, so "
               "where it writes cannot be judged. Quote it plainly")
    elif kind == "expansion":
        why = (f"'{target}' comes from a shell expansion the gate cannot place. Write the "
               f"path literally")
    elif kind == "unplaced":
        why = (f"'{target}' cannot be placed: it follows a directory change the gate does not "
               f"track (popd, cd -, a bare cd, cd ~), or its operands arrive at run time (xargs, "
               f"a variable as the command), or it is a writer the gate cannot read. Name the "
               f"paths literally after a plain cd")
    else:
        why = (f"'{target}' is named by a shell writer (cp, mv, rm, mkdir, ...) and lies "
               f"outside the bookkeeping allowlist ({orch_allow_note()})")
    return deny(f"Orchestrator never writes files outside the allowlist: {why}. {instruction}"
                f"{bare_nul_note('> ' + target)}")


def orch_scan_texts(command: str, _depth: int = 0) -> list:
    """`command` plus every command text nested inside it (a shell `-c` body, an
    eval operand, a substitution), down to MAX_SHELL_DEPTH."""
    texts = [command]
    if _depth < MAX_SHELL_DEPTH:
        for body in nested_command_bodies(command):
            texts.extend(orch_scan_texts(body, _depth + 1))
    return texts

# Multi-repo workspaces: the workspace root is often NOT a git repo (the repos
# are subdirectories like backend/ and frontend/). The branch must be read from
# the repo the command actually targets, in priority order:
#   git -C <dir>  >  last `cd <dir>` in the command  >  session cwd  >  ROOT.
GIT_C_RE = re.compile(r"git\s+-C\s+(\"[^\"]+\"|'[^']+'|[^\s;&|]+)")
CD_RE = re.compile(r"(?:^|&&|\|\||;)\s*cd\s+(\"[^\"]+\"|'[^']+'|[^\s;&|]+)")


# What the User owes the run, for the denies that wait on the User.
# `reason` on stderr is for the MODEL ("do X next"); a deny that asks the human
# carries one more sentence, printed by emit_human() as the hook's stdout JSON
# {"systemMessage": ...}. With exit code 2 the tool call is blocked on stderr
# alone, and the stdout document reaches the person as a "PreToolUse:Bash says:
# <message>" notice in the main thread (a subagent's stream shows no notice).
# Not in this table: the policy denies, which ask nobody for anything.
# Words that belong to the model (approve.py, advance.py, --reject) stay out.
HUMAN_NOTICES = {
    "commit": "{task} is ready to commit and is waiting for you. Read the diff (/diff), "
              "then approve the commit or send the task back.",
    "push": "{task} is ready to push and is waiting for you. Approve the push, or leave "
            "the branch where it is.",
    "merge": "{task} cannot be merged into {trunk}: you have not approved its commit. "
             "Read the diff (/diff) and approve it first.",
    "plan": "{task} tried to change code before you approved its plan, so nothing outside "
            ".agentry/ can be written yet. Once the plan is written, read it and approve "
            "or reject it.",
}

# The sentence of the first deny of this run, awaiting emit_human(); "" when that
# deny asks nobody. Module state rather than a print in deny(): handle_bash()
# evaluates its checks eagerly, so two denies can be computed for one call and the
# person must hear only the one whose reason is returned, which is the first.
PENDING_HUMAN: list = []


def human_notice(kind: str, **fields) -> str:
    """The sentence for the User, or "" when it cannot be built.

    NEVER raises. A message that fails to build is dropped and the deny it rides
    on stands: a formatting error must not turn a commit, push or plan deny into
    an allow."""
    try:
        return str(HUMAN_NOTICES[kind]).format(**fields)
    except Exception:
        return ""


def deny(reason: str, human: str = "") -> int:
    sys.stderr.write(reason + "\n")
    try:
        if not PENDING_HUMAN:
            PENDING_HUMAN.append(str(human or ""))
    except Exception:
        pass
    return 2


def emit_human() -> None:
    """Print the pending sentence as the hook's stdout JSON, once, then forget it.
    Called only on the way out with exit code 2. Every failure is swallowed: the
    deny has already been written to stderr and is not conditional on this."""
    try:
        if PENDING_HUMAN and PENDING_HUMAN[0]:
            sys.stdout.write(json.dumps({"systemMessage": PENDING_HUMAN[0]}) + "\n")
            sys.stdout.flush()
    except Exception:
        pass
    finally:
        del PENDING_HUMAN[:]


def allow() -> int:
    return 0


def _unquote(s: str) -> str:
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        return s[1:-1]
    return s


# --- Git argv resolution: the single source of truth for "which subcommand?" ---
# Substring matching (`"git commit" in command`) is defeated by ANY global option
# sitting between `git` and its subcommand - `git -C dir push origin main`,
# `git -c user.name=x commit -m y`, `git --no-pager commit`. Every gate that
# identified a subcommand that way could be bypassed with one extra flag, so
# subcommand resolution now happens here, once, by walking argv.
GIT_UNKNOWN = "?"  # git text that could not be parsed - callers MUST gate it

# Global options that consume the NEXT argv entry. The `--opt=value` spelling
# needs no entry: it is a single token and falls through the generic flag skip.
GIT_OPTS_WITH_ARG = frozenset({
    "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path",
    "--super-prefix", "--config-env", "--attr-source",
})
GIT_TOKEN_RE = re.compile(r"^(?:.*[\\/])?git(?:\.exe)?$", re.IGNORECASE)
MENTIONS_GIT_RE = re.compile(r"(?<![\w.-])git(?:\.exe)?(?![\w.-])", re.IGNORECASE)
# A token that ends the current command: shell separator or redirect.
SEGMENT_BREAK_RE = re.compile(r"^(?:&&|\|\||;|\||&|\d*[<>])")

# Separators a shell splits on even with no surrounding whitespace. shlex does
# NOT split on them, so `git status&&git add -A` tokenises as one glued token
# ('status&&git'), the second `git` is never seen, and every argv-based gate goes
# blind. Longest first so `&&` / `||` win over `&` / `|`.
SHELL_SEPARATORS = ("&&", "||", "|&", ";", "|", "&")


# Every control character but TAB and LF. shlex splits a word on CR; bash does not
# (CR is a word character), and the group closer marker is one of these. Mapping each
# to a non-whitespace placeholder keeps the word whole, which is what bash sees.
CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
# A CR that ends a word or a line is a line ending (CRLF) and belongs to no word: it
# is dropped, so a CRLF script is read as written. The second alternative is the CR
# at the end of a line whatever stands in front of it: `cat <<EOF<CR>` loses its
# operator to the heredoc strip and leaves `cat <CR>`, where the CR followed a blank
# and read as a word of its own (a stray `?` argument).
LINE_END_CR_RE = re.compile(r"(?<=\S)\r+(?=\s|\Z)|\r+(?=\n|\Z)")


def normalise_controls(command: str) -> str:
    """`command` with its control characters made harmless to the tokeniser: a CR
    that ends a word is dropped, every other control character becomes `?`.

    Blanking a character to whitespace SPLITS the word it sat in, which is how
    `git -c user.name=a<US>b commit` lost its `commit`; a placeholder keeps the
    word whole. It applies inside quotes too: a quoted marker character forges the
    group closer just as well once shlex has stripped the quotes."""
    return CONTROL_RE.sub("?", LINE_END_CR_RE.sub("", command))


def escaped(command: str, i: int) -> bool:
    """True when the character at `i` follows an ODD run of backslashes: an odd run
    escapes it, an even one cancels out."""
    backslashes = 0
    while backslashes < i and command[i - 1 - backslashes] == "\\":
        backslashes += 1
    return backslashes % 2 == 1


def ends_substitution(command: str, i: int) -> bool:
    """False when the closer at `i` is glued to a path that carries on behind it
    (`$(pwd)/x`, `$(pwd).py`): padding it would cut the word the interpreter is
    handed as its script."""
    return command[i + 1:i + 2] not in ("/", "\\", ".")


def pushes_inside(command: str, start: int, end: int) -> bool:
    """True when `command[start:end]`, the body of a substitution, mentions a push.
    Only such a closer can end a push ref, so only such a closer is marked."""
    return "push" in command[start:end].lower()


def pad_separators(command: str) -> str:
    """Insert whitespace around glued shell separators, outside quotes.

    `git status&&git add -A` -> `git status && git add -A`, so shlex yields the
    second `git` as its own token. Quoted regions are copied verbatim: padding
    inside them would rewrite a commit message or a branch name.

    An unquoted NEWLINE terminates a command too, and shlex swallows it as
    ordinary whitespace - so `echo hi\\nrm -rf src` came back as one simple
    command whose argv0 is `echo`, and the second line read as an argument.
    It is emitted as `;` for that reason.

    A parenthesis that GROUPS commands is padded as well: `(git commit -m x)`
    tokenised as `(git` ... `x)`, so no `git` token existed and the commit gate never
    fired, and `(git push origin main)` resolved the target `main)`. Only a group
    is padded. A `(` after `$`, `<`, `>` or `=` opens a substitution, a process
    substitution or an array, and a backslash-escaped paren is an argument
    (`find \\( ... \\)`): those stay one word, and so does everything inside a
    substitution, which the nested-body scan unwraps on its own.

    A group's `)` is emitted as GROUP_CLOSE, not as a plain `)`, so that a quoted
    `")"` (a git option's operand, a commit message) stays a different token: `ungroup`
    drops only the marker. Control characters are normalised first (normalise_controls),
    so a marker character in the text cannot be forged.

    The `)` that closes a substitution is padded too, as SUBST_CLOSE (a group's own
    closer ends a group, this one does not), but only when the substitution held a
    separator and only when it ends a word. Behind a separator the last command is a
    command of its own that the top-level scan reads, and unpadded its last argument
    keeps the closer (`$(echo x; git push origin main)` read the target `main)`). A
    closer followed by a path character (`$(pwd)/x/approve.py`, `$(pwd).py`) stays in
    its word, because that word is the script an interpreter is handed; when such a
    word is a git push's ref, cut_closer() takes the closer and the path off it. A
    closing backtick is padded alike. The `)` of a case pattern, with nothing open in
    front of it, is padded as PATTERN_CLOSE.

    Every other unquoted closer that ends a substitution mentioning a push stays glued
    to its word but carries GLUED_CLOSE in front of it, whether or not the substitution
    held a separator: a push whose ref is the last word of
    `$( git push origin feature/task-1)` must read `feature/task-1`, while a quoted
    `x)y` (no marker) stays a closer-in-the-ref that is refused. A
    substitution that pushes nothing is left as it was, so `$(date)`, `$((1+2))`,
    `<(git status)` and `a=(x y)` are not rewritten.

    A newline behind a pipe, `&&` or `||` continues the command and is not padded as
    a `;`; any other unquoted newline ends it."""
    command = normalise_controls(command)
    out = []
    quote = ""
    frames = []  # one entry per open `(` outside quotes: True when it groups commands
    backtick = False
    n_seps = 0  # separators emitted so far; a frame compares it with its value at the opener
    opened_at = []  # n_seps at each open `(`, parallel to `frames`
    opened_pos = []  # index of each open `(` in `command`, parallel to `frames`
    backtick_at = 0
    backtick_pos = 0
    after_pipe = False  # the last thing emitted was `|`, `|&`, `&&` or `||`
    i = 0
    while i < len(command):
        ch = command[i]
        if not quote and not ch.isspace():
            after_pipe = False
        if quote == '"' and ch == "$" and command.startswith("${", i):
            # quotes inside a parameter expansion pair among themselves, so one of them
            # does not close the double quote around it
            j = _pair_end(command, i + 2, "}")
            if j > 0:
                out.append(command[i:j])
                i = j
                continue
        if quote:
            out.append(ch)
            if ch == quote:
                quote = ""
            elif ch == "\\" and quote == '"' and i + 1 < len(command):
                out.append(command[i + 1])
                i += 1
            i += 1
            continue
        if ch == "\\" and command[i + 1:i + 2] not in ("", "\n"):
            # An escaped character is literal: `\'` opens no quote and `\;` ends no command.
            out.append(command[i:i + 2])
            i += 2
            continue
        if ch == "$" and _skip_dollar_pair(command, i) != i:
            out.append("$$")
            i += 2
            continue
        if ch == "$":
            # ANSI-C quoting: shlex does not read it, so it is handed over as the plain
            # single-quoted word it stands for, escapes decoded (`$'\\x70ush'` is `push`). A
            # control character the escapes make is rewritten as in normalise_controls.
            j = _ansi_end(command, i)
            if j > 0:
                value = CONTROL_RE.sub("?", ansi_c_value(command[i + 2:j - 1]))
                out.append("'" + value.replace("'", "'\\''") + "'")
                i = j
                continue
        if ch in "\"'":
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "\n":
            if after_pipe:
                # The shell reads on past a newline behind a pipe or && / ||: the
                # next line is the same pipeline. `;` here broke the chain, and
                # `cat x/approve.py |<newline>python -` fed nothing to the python.
                out.append(" ")
            else:
                frames.clear()  # a newline ends whatever substitution was left open
                opened_at.clear()
                opened_pos.clear()
                backtick = False
                n_seps += 1
                out.append(" ; ")
            i += 1
            continue
        if ch == "`" and not escaped(command, i):
            backtick = not backtick
            backtick_at = n_seps if backtick else backtick_at
            backtick_pos = i if backtick else backtick_pos
            closes = not backtick
            pad = closes and n_seps > backtick_at and ends_substitution(command, i)
            glued = closes and (n_seps > backtick_at or pushes_inside(command, backtick_pos, i))
            out.append(f" {SUBST_CLOSE} " if pad else GLUED_CLOSE + ch if glued else ch)
            i += 1
            continue
        if ch in "()" and not escaped(command, i):
            if ch == "(":
                frames.append(False not in frames
                              and command[i - 1:i] not in ("$", "<", ">", "="))
                opened_at.append(n_seps)
                opened_pos.append(i)
                out.append(" ( " if frames[-1] else ch)
            else:
                matched = bool(frames)
                group = frames.pop() if frames else False
                # counted from the OUTERMOST open paren: `$(echo x; (git push main))`
                # holds its separator outside the inner group, and the inner `)` still
                # glues onto `main`
                outer = opened_at[0] if opened_at else n_seps
                if opened_at:
                    opened_at.pop()
                opener = opened_pos.pop() if opened_pos else i
                if group:
                    marker = GROUP_CLOSE
                elif not matched:  # nothing is open, so this `)` ends a case pattern
                    marker = PATTERN_CLOSE
                elif n_seps > outer and ends_substitution(command, i):
                    marker = SUBST_CLOSE
                else:
                    marker = ""
                glued = (matched and not group and not marker
                         and (n_seps > outer or pushes_inside(command, opener, i)))
                out.append(f" {marker} " if marker else GLUED_CLOSE + ch if glued else ch)
            i += 1
            continue
        # An `&` that is part of a redirect operator (`2>&1`, `>&f`, `&>f`) is not a
        # separator: splitting there moved everything behind it into a new command,
        # so `python 2>&1 approve.py` showed the interpreter no script. `&<` is no
        # operator, so there the `&` still ends the command.
        if ch == "&" and (command[i - 1:i] in (">", "<") or command.startswith("&>", i)):
            out.append(ch)
            i += 1
            continue
        sep = next((s for s in SHELL_SEPARATORS if command.startswith(s, i)), "")
        if sep:
            n_seps += 1
            out.append(" " + sep + " ")
            after_pipe = sep in ("|", "|&", "&&", "||")
            i += len(sep)
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def git_invocations(command: str) -> list:
    """[(subcommand, args), ...] - one entry per `git` call in `command`.

    Global options are skipped, and the ones taking a separate argument consume
    it, so `git -C dir push origin main` resolves to ('push', ['origin', 'main']).
    `args` stops at the first shell separator, redirect, or next `git` token, so
    `&&` / `;` chains yield one entry per link.

    Glued separators are normalised first (pad_separators), so
    `git status&&git add -A` resolves to [('status', []), ('add', ['-A'])]
    instead of hiding the second call inside one token. The walk is per simple
    command (command_segments), the same split every script gate reads, so a
    group (`(git push origin main)`, `{ git commit -m x; }`) and a control word
    (`then`, `do`) are stripped there rather than patched in here.

    The failure mode is deliberately fail-CLOSED: when the text mentions git but
    shlex cannot tokenise it, the subcommand is GIT_UNKNOWN and callers must
    treat it as needing the gate. For these checks, failing open reopens the
    bypass. A git call carrying no subcommand at all (`git --version`) yields
    no entry - that is resolved, not unknown.
    """
    if not MENTIONS_GIT_RE.search(command):
        return []
    segments = command_segments(command)
    if segments is None:
        return [(GIT_UNKNOWN, [])]
    return [(sub, args) for tokens in segments for sub, args, _ in git_calls_in(tokens)]


def git_calls_in(tokens: list) -> list:
    """[(subcommand, args, global options)] for the git calls of ONE simple command.
    The global options are the tokens between `git` and the subcommand, a separate
    option value included (`-C`, `dir`)."""
    found = []
    i = 0
    while i < len(tokens):
        if not GIT_TOKEN_RE.match(tokens[i]):
            i += 1
            continue
        j, sub, opts = i + 1, "", []
        while j < len(tokens):
            tok = tokens[j]
            if SEGMENT_BREAK_RE.match(tok):
                break
            if tok.startswith("-"):
                step = 2 if tok in GIT_OPTS_WITH_ARG else 1
                opts.extend(tokens[j:j + step])
                j += step
                continue
            sub = tok.lower()
            j += 1
            break
        if sub:
            args = []
            while (j < len(tokens) and not SEGMENT_BREAK_RE.match(tokens[j])
                   and not GIT_TOKEN_RE.match(tokens[j])):
                args.append(tokens[j])
                j += 1
            found.append((sub, args, opts))
        i = max(j, i + 1)
    return found


UNPARSEABLE_GIT_MSG = (
    "This command mentions git but cannot be tokenised (unbalanced quote - often an "
    "apostrophe in a message or heredoc body). The gate cannot tell which git "
    "subcommand would run, so it refuses rather than guessing. Rewrite the command "
    "with balanced quotes (or write the text with Write/Edit instead of a heredoc).")


def git_unparseable(command: str) -> bool:
    """True when the text mentions git but shlex could not tokenise it."""
    return any(sub == GIT_UNKNOWN for sub, _ in git_invocations(command))


def git_invokes(command: str, *subcommands: str, _depth: int = 0) -> bool:
    """True when `command` runs one of `subcommands` ('commit', 'push', ...).

    Unparseable git text counts as a match (fail-closed). The second layer is
    the nested `sh -c` body, which argv walking is structurally blind to
    (`bash -c "git push origin main"` is one shlex token).

    That second layer is not `f"git {sub}" in command.lower()`: a substring net
    cannot tell an invocation from a mention, so a memory row whose `--fix` prose named a git verb, and a task
    file whose markdown described a push, were both gated as git commands.
    Unwrapping the nested body keeps the case the net existed for and drops
    every prose match with it."""
    for sub, _ in git_invocations(command):
        if sub == GIT_UNKNOWN or sub in subcommands:
            return True
    if unscannable_depth(command, _depth):
        return True
    return any(git_invokes(body, *subcommands, _depth=_depth + 1)
               for body in nested_command_bodies(command))


def repo_dir_operands(command: str) -> list:
    """The directories a command names for its git call, as written: the `git -C`
    target and the last `cd` before the git call."""
    dirs = []
    m = GIT_C_RE.search(command)
    if m:
        dirs.append(_unquote(m.group(1)))
    git_at = command.find("git ")
    cds = CD_RE.findall(command if git_at < 0 else command[:git_at])
    if cds:
        dirs.append(_unquote(cds[-1]))
    return dirs


def repo_candidates(command: str, cwd: str) -> list:
    """Directories to try for the branch check, most specific first. A UNC
    directory is never a candidate: every caller stats its candidates, and a stat
    of a network host the agent named can stall the hook past its timeout, which
    is an allow (handle_bash refuses such a command before it gets here)."""
    base = Path(cwd) if cwd and not is_unc(cwd) else state.ROOT
    resolved = []
    for d in repo_dir_operands(command):
        if is_unc(d):
            continue
        try:
            p = Path(d)
            joined = p if p.is_absolute() else base / p
            if not is_unc(str(joined)):
                resolved.append(joined)
        except (OSError, ValueError):
            pass
    resolved.append(base)
    if state.ROOT not in resolved:
        resolved.append(state.ROOT)
    return resolved


# A UNC path as the operand of an option that names a directory or a file: `-C`,
# `-F`/`--file` (a cluster such as `-aF` counts), `--git-dir`, `--work-tree`.
UNC_OPTION_RE = re.compile(
    r"""(?<![\w-])(?:-[A-Za-z]*[CF]|--file|--git-dir|--work-tree)"""
    r"""(?:=|\s+|(?=[\\/]))["']?[\\/]{2,}[^\\/\s"']""")
UNC_CHECKED_GIT = ("commit", "push", "merge", "pull")


def unc_operand(command: str, cwd: str) -> str | None:
    """A UNC path a git commit / push / merge / pull command would stat, open or run
    in, as written, or None. Such a command is refused outright: the gate never
    touches a network host the agent named, and git itself would. Commit message
    values (-m / --message) are skipped, so a message that starts with `//` is
    not mistaken for a path."""
    if cwd and is_unc(cwd):
        return cwd
    for operand in repo_dir_operands(command):
        if is_unc(operand):
            return operand
    found = UNC_OPTION_RE.search(command)
    if found:
        return found.group(0).strip()
    for sub, args in git_invocations(command):
        if sub not in UNC_CHECKED_GIT:
            continue
        i = 0
        while i < len(args):
            tok = args[i]
            i += 1
            letters = re.match(r"-[A-Za-z]*m", tok) if not tok.startswith("--") else None
            if tok in ("--message", "-m") or (letters and len(tok) == letters.end()):
                i += 1  # the message is the next token
                continue
            if tok.startswith("--message=") or letters:
                continue
            for spelling in (tok, tok.partition("=")[2], re.sub(r"^-[A-Za-z]*", "", tok)):
                if is_unc(spelling):
                    return spelling
    return None


# --- Placement of each git call ---------------------------------------------
# repo_candidates() places a WHOLE command once: the first `-C`, or the last `cd` in front
# of the first `git `. With several trees live that is not enough: `git -C A status && git
# -C B merge x` was judged as A's, and `cd A && echo git && cd B && git commit` as the cd
# before the first "git ". While worktrees are in play every commit / merge / pull / push is
# placed by ITS OWN `-C` values and the `cd` walk (agent_gate.walk_segments) in front of it
# and judged on its own; a call whose place the text does not give is refused.
GUARDED_GIT = ("commit", "merge", "pull", "push")
# GIT_COMMON_DIR moves the object and ref store, GIT_CONFIG_COUNT (with its KEY_n / VALUE_n
# pairs) sets any config key, core.worktree included.
GIT_REPO_ENV_RE = re.compile(
    r"^GIT_(?:DIR|WORK_TREE|INDEX_FILE|COMMON_DIR|CONFIG_COUNT)=", re.IGNORECASE)
# A program that changes directory before it runs what follows: `env -C dir git commit`,
# `env --chdir=dir ...`, `make -C dir ...`. The text names the directory but the walk of
# `cd` and `git -C` does not follow it, so such a call has no place the gate can read.
CHDIR_WRAPPER_RE = re.compile(r"^(?:.*[\\/])?(?:env|make|gmake)(?:\.exe)?$", re.IGNORECASE)
CHDIR_OPTION_RE = re.compile(r"^(?:-[A-Za-z]*C|--chdir|--directory)", re.IGNORECASE)
GIT_REPO_OPTIONS = ("--git-dir", "--work-tree")
CONFIG_WORKTREE_PREFIX = "core.worktree"


class Unplaceable(Exception):
    """The repository a git call runs in cannot be read from the command text."""


def place_of(opts: list, cur: str) -> str:
    """The directory a git call runs in: `cur` moved by each `-C` among its global
    options. A value the shell expands has no place the gate can read."""
    place, i = cur, 0
    while i < len(opts):
        if opts[i] == "-C" and i + 1 < len(opts):
            value = opts[i + 1]
            if "$" in value or "`" in value or value.startswith("~"):
                raise Unplaceable(f"git -C {value}")
            place = os.path.normpath(os.path.join(place, msys_to_win(value)))
            i += 2
        else:
            i += 1
    return place


def cd_hazard(seg: list) -> str:
    """The `cd` / `pushd` / `popd` of one simple command that names no directory the text
    gives (a variable, `~`, `-`, nothing), else ''."""
    i = argv0_index(seg)
    if i is None:
        return ""
    name = re.split(r"[\\/]", seg[i])[-1].lower()
    if name == "popd":
        return "popd"
    if name in ("cd", "pushd"):
        target = next((t for t in seg[i + 1:] if not t.startswith("-")), "")
        if not target or "$" in target or "`" in target or target.startswith("~"):
            return f"{name} {target}".strip()
    return ""


def chdir_wrapper(seg: list) -> str:
    """`env -C` / `make -C` (and their long spellings) in front of the git call of one
    simple command, else ''."""
    git_at = next((n for n, tok in enumerate(seg) if GIT_TOKEN_RE.match(tok)), len(seg))
    for n, tok in enumerate(seg[:git_at]):
        if CHDIR_WRAPPER_RE.match(tok):
            option = next((t for t in seg[n + 1:git_at] if CHDIR_OPTION_RE.match(t)), "")
            if option:
                return f"{tok} {option}"
    return ""


def is_dir_change(seg: list) -> bool:
    i = argv0_index(seg)
    return i is not None and re.split(r"[\\/]", seg[i])[-1].lower() in ("cd", "pushd", "popd")


def placed_git_calls(command: str, cwd: str, subs, _depth: int = 0) -> list | None:
    """[(subcommand, args, global options, directory)] for every git call in `command`
    whose subcommand is in `subs`, the directory being where THAT call runs. A nested body
    (a shell's -c argument, an eval operand, a substitution) is walked from every directory
    the outer command visits, the last one first: it is judged wherever it could run. None
    when the text cannot be walked, and the caller keeps the whole-command judgement. Raises Unplaceable for a
    call placed by a `cd` the text does not give, or by a `cd` inside parentheses (a
    subshell's `cd` does not reach the commands behind it), where the walk would guess."""
    import agent_gate

    walked = agent_gate.walk_segments(command, cwd)
    if walked is None or unscannable_depth(command, _depth):
        return None
    out, dirs, hazard, moves = [], [agent_gate.base_dir(cwd)], "", False
    for seg, cur in walked:
        dirs.append(cur)
        hazard = hazard or cd_hazard(seg)
        moves = moves or is_dir_change(seg)
        here = [(sub, args, opts, place_of(opts, cur))
                for sub, args, opts in git_calls_in(seg) if sub in subs]
        if here:
            hazard = hazard or chdir_wrapper(seg)
        out.extend(here)
    for body in nested_command_bodies(command):
        if not git_invokes(body, *subs):
            continue
        for directory in reversed(list(dict.fromkeys(dirs))):
            inner = placed_git_calls(body, directory, subs, _depth + 1)
            if inner is None:
                return None
            out.extend(inner)
    if out and (hazard or (moves and "(" in (gate_tokens(command) or ()))):
        raise Unplaceable(hazard or "a cd inside parentheses")
    return out


def redirecting_option(opts: list) -> str:
    """The global git option among `opts` that moves the repository or its work tree:
    --git-dir, --work-tree, -c core.worktree=..., --config-env=core.worktree=..., else ''."""
    for n, tok in enumerate(opts):
        name, _, value = tok.partition("=")
        if name in GIT_REPO_OPTIONS:
            return name
        if tok == "-c" and n + 1 < len(opts) and opts[n + 1].lower().startswith(CONFIG_WORKTREE_PREFIX):
            return "-c core.worktree"
        if name == "--config-env":
            value = value or (opts[n + 1] if n + 1 < len(opts) else "")
            if value.lower().startswith(CONFIG_WORKTREE_PREFIX):
                return "--config-env core.worktree"
    return ""


def repo_redirect(command: str, _depth: int = 0) -> str:
    """What in `command` moves the repository a commit, merge, pull or push runs in:
    a GIT_DIR / GIT_WORK_TREE / GIT_INDEX_FILE assignment anywhere, or a redirecting
    global option on one of those calls; nested bodies included. '' when nothing does."""
    for seg in command_segments(command) or []:
        for tok in seg:
            if GIT_REPO_ENV_RE.match(tok):
                return tok.partition("=")[0]
        for sub, _, opts in git_calls_in(seg):
            hit = redirecting_option(opts) if sub in GUARDED_GIT else ""
            if hit:
                return hit
    if unscannable_depth(command, _depth):
        return DEPTH_EXCEEDED
    for body in nested_command_bodies(command):
        hit = repo_redirect(body, _depth + 1)
        if hit:
            return hit
    return ""


PLACEMENT_MSG = (
    "{what} While worktrees are in play every commit, merge, pull and push is judged in the "
    "repository it runs in, which the gate reads from that call's own `git -C <path>` and "
    "from the `cd <path>` in front of it. Name the tree with a literal path, one call per "
    "command if need be (`cd <tree> && git commit ...`).")


def placement_deny(what: str) -> int:
    return deny(PLACEMENT_MSG.format(what=what))


def git_call_text(sub: str, args: list) -> str:
    """One git call as a command of its own, for the checks that read a command text. A
    control character in it is a marker the tokeniser added, which cannot be read back."""
    text = shlex.join(["git", sub, *args])
    if CONTROL_RE.search(text):
        raise Unplaceable(f"git {sub} with an argument the gate cannot re-read")
    return text


def judge_git_per_call(command: str, cwd: str, orch: bool) -> int | None:
    """Verdict on the commit / merge / pull / push calls of `command`, each in its own
    place; None when the text cannot be split into calls and the whole-command judgement
    applies."""
    try:
        hit = repo_redirect(command)
        if hit:
            return placement_deny(f"{hit} moves the repository this call runs in, so the gate "
                                  f"cannot tell whose tree it is.")
        calls = placed_git_calls(command, cwd, GUARDED_GIT)
        if not calls:
            return None
        for sub, args, _, place in calls:
            verdict = judge_git(git_call_text(sub, args), place, orch, placed=True)
            if verdict != 0:
                return verdict
    except Unplaceable as exc:
        return placement_deny(f"This command runs git where the text does not say ({exc}).")
    return allow()


# One time budget for the whole push path (branch, branch list, repo, remote config,
# and the leak guard per pushed ref). A hook that outlasts its timeout is an allow,
# and the sum of the per-call git timeouts would exceed it, so the push path
# shares ONE deadline and running out of it DENIES the push.
PUSH_BUDGET = 12.0
GIT_CALL_TIMEOUT = 10
_push_deadline: float | None = None


class PushBudgetExpired(Exception):
    """The push path's shared time budget ran out. Deliberately not a
    SubprocessError: the git helpers swallow those and move on to the next
    candidate, and an exhausted budget must reach handle_bash and deny."""


def start_push_budget(budget: float | None = None) -> None:
    global _push_deadline
    _push_deadline = time.monotonic() + (PUSH_BUDGET if budget is None else budget)


def end_push_budget() -> None:
    global _push_deadline
    _push_deadline = None


def git_run(argv: list, repo, env: dict | None = None) -> subprocess.CompletedProcess:
    """subprocess.run for one git call, capped at GIT_CALL_TIMEOUT and, while a push
    budget is running, at what is left of it. Raises PushBudgetExpired when none is
    left or the call timed out inside the budget. `env` replaces the environment."""
    timeout = GIT_CALL_TIMEOUT
    if _push_deadline is not None:
        timeout = min(timeout, _push_deadline - time.monotonic())
        if timeout <= 0:
            raise PushBudgetExpired()
    try:
        return subprocess.run(argv, cwd=str(repo), capture_output=True, text=True, timeout=timeout,
                              env=env)
    except subprocess.TimeoutExpired:
        if _push_deadline is not None:
            raise PushBudgetExpired() from None
        raise


def current_branch(command: str = "", cwd: str = "") -> str:
    for repo in repo_candidates(command, cwd):
        try:
            if not Path(repo).is_dir():
                continue
            proc = git_run(["git", "rev-parse", "--abbrev-ref", "HEAD"], repo)
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
    return ""


def task_from_branch(branch: str) -> str:
    # feature/task-NNNN -> task-NNNN
    for part in branch.replace("\\", "/").split("/"):
        if part.startswith(TASK_PREFIX):
            return part
    if TASK_PREFIX in branch:
        idx = branch.index(TASK_PREFIX)
        return branch[idx:].split("/")[0]
    return ""


# A commit's task tag: `[task-NNNN]` leading a line of the message, the form
# git-workflow.md asks for. Line-anchored so a body sentence that merely cites
# another task ("depends on [task-NNNN]") cannot re-point the commit.
COMMIT_TAG_RE = re.compile(r"^[ \t]*\[(task-[a-z0-9]+)\]", re.MULTILINE | re.IGNORECASE)
MESSAGE_FILE_MAX_BYTES = 65536


def read_message_file(path: str, cwd: str) -> str:
    """Text of a `git commit -F <path>` message file, '' when it cannot be read
    (stdin, a missing file, a directory). Unreadable means untagged, which falls
    back to the branch's task - the stricter reading, never a looser one."""
    if not path or path == "-" or is_unc(path):
        return ""  # a UNC file is never opened: that contacts a host the agent named
    candidate = Path(path)
    if candidate.is_absolute():
        bases = [candidate]
    else:
        bases = ([Path(cwd) / path] if cwd and not is_unc(cwd) else []) + [state.ROOT / path]
    for base in bases:
        try:
            if base.is_file():
                with base.open("rb") as handle:
                    return handle.read(MESSAGE_FILE_MAX_BYTES).decode("utf-8", errors="replace")
        except OSError:
            continue
    return ""


def commit_message_texts(args: list, cwd: str) -> list:
    """Every message the arguments of ONE `git commit` supply: -m / --message
    (separate, glued or =), and -F / --file read from disk. Clusters such as -am
    are walked char by char, because the message belongs to the `m` inside."""
    texts = []
    i = 0
    while i < len(args):
        tok = args[i]
        i += 1
        if tok == "--":
            break
        if tok.startswith("--"):
            name, eq, value = tok.partition("=")
            if name in ("--message", "--file"):
                if not eq and i < len(args):
                    value = args[i]
                    i += 1
                texts.append(value if name == "--message" else read_message_file(value, cwd))
            continue
        if tok.startswith("-") and len(tok) > 1:
            for pos, ch in enumerate(tok[1:], start=1):
                if ch in "mFcCt":
                    value = tok[pos + 1:]
                    if not value and i < len(args):
                        value = args[i]
                        i += 1
                    if ch == "m":
                        texts.append(value)
                    elif ch == "F":
                        texts.append(read_message_file(value, cwd))
                    break
    return texts


def _commit_task_entries(command: str, fallback: str, cwd: str, _depth: int = 0) -> list:
    """One entry per `git commit` in `command`, nested `sh -c` / `bash -c` / eval
    bodies and substitutions included: argv walking sees a nested body as one
    token, so a commit hidden there was never counted, and the commit was judged
    as the branch's task while its message tagged another. Past the depth ceiling
    the body is unread and the commit falls back to the branch (the stricter
    outcome, as for a heredoc message)."""
    judged = []
    for sub, args in git_invocations(command):
        if sub != "commit":
            continue
        tag = ""
        for text in commit_message_texts(args, cwd):
            found = COMMIT_TAG_RE.search(text)
            if found:
                tag = found.group(1).lower()
                break
        judged.append(tag or fallback)
    if unscannable_depth(command, _depth):
        return [*judged, fallback]
    for body in nested_command_bodies(command):
        judged.extend(_commit_task_entries(body, fallback, cwd, _depth + 1))
    return judged


def commit_tasks(command: str, branch: str, cwd: str = "") -> list:
    """The task each `git commit` in `command` is judged as, one entry per commit.

    The `[task-NNNN]` tag of its message when it has one, else the checked-out
    branch's task. The branch alone would answer about the wrong task when two
    tasks are worked on one branch (what a preemption creates): an approved task
    could not commit because an unfinished sibling shared its branch. A heredoc
    fed to `-F -` is not read, so that commit falls back to the branch, the
    stricter outcome. A commit inside a nested shell body is counted
    like any other (_commit_task_entries)."""
    fallback = task_from_branch(branch)
    return _commit_task_entries(command, fallback, cwd) or [fallback]


def valid_work_branch(name: str) -> bool:
    """A work branch must be <type>/...task-<id>... ; protected branches pass
    (checkout/switch to them is not new work)."""
    name = name.replace("\\", "/").strip()
    if name in PROTECTED_BRANCHES:
        return True
    if "/" not in name:
        return False
    prefix = name.split("/", 1)[0]
    if prefix not in BRANCH_TYPES:
        return False
    return bool(re.search(r"task-[a-z0-9]", name, re.IGNORECASE))


BRANCH_CREATE_FLAGS = {"checkout": "bB", "switch": "cC"}


def cluster_value(args: list, n: int, letters: str) -> tuple | None:
    """(value, words used) of the first of `letters` in the short-option cluster args[n],
    else None: `-b NAME`, `-bNAME`, `-fb NAME` and `-qbNAME` all name NAME (git reads the
    letters of a cluster in turn, and an option that takes a value ends it)."""
    tok = args[n]
    if not tok.startswith("-") or tok.startswith("--") or len(tok) < 2:
        return None
    for pos, ch in enumerate(tok[1:], start=1):
        if not ch.isalpha():
            return None
        if ch in letters:
            glued = tok[pos + 1:]
            if glued:
                return glued, 1
            return (args[n + 1], 2) if n + 1 < len(args) else ("", 1)
    return None


def worktree_add_branch(args: list) -> tuple:
    """(name, start-point args) of `git worktree add -b|-B NAME PATH [commit-ish]`, else
    ('', []). The options may sit anywhere among the operands; `--reason` takes a value;
    a cluster (`-fb NAME`) names the branch as well; the first operand is the PATH, so
    what follows it is the start-point. Without -b/-B the command checks an existing
    branch out and creates none."""
    if not args or args[0].lower() != "add":
        return "", []
    name, operands, i = "", [], 1
    while i < len(args):
        tok = args[i]
        if tok == "--":
            operands.extend(args[i + 1:])
            break
        if tok == "--reason":
            i += 2
            continue
        found = cluster_value(args, i, "bB")
        if found:
            name = found[0]
            i += found[1]
            continue
        i += 1
        if not tok.startswith("-"):
            operands.append(tok)
    return (name, operands[1:]) if name else ("", [])


def new_branch_name(command: str) -> tuple:
    """(name, trailing_args) for a branch-CREATION command, else ('', []).

    Forms: `git checkout -b NAME [start-point]`, `git switch -c NAME [start-point]`,
    `git branch NAME [start-point]`, `git worktree add -b NAME PATH [start-point]`.
    Resolved through git_invocations(), so a global option does not hide the
    subcommand (`git -C dir checkout -b x`).

    Unparseable git text returns (GIT_UNKNOWN, []), not ('', []), which a caller
    would read as "not a git command" and ALLOW. The caller must gate it (see check_branch_creation)."""
    for sub, args in git_invocations(command):
        if sub == GIT_UNKNOWN:
            return GIT_UNKNOWN, []
        if sub == "branch":
            if args and not args[0].startswith("-"):
                return args[0], args[1:]
        elif sub == "worktree":
            name, rest = worktree_add_branch(args)
            if name:
                return name, rest
        elif sub in BRANCH_CREATE_FLAGS:
            for n, tok in enumerate(args):
                if tok == "--":
                    break
                found = cluster_value(args, n, BRANCH_CREATE_FLAGS[sub])
                if found:
                    if found[0] and not found[0].startswith("-"):
                        return found[0], args[n + found[1]:]
                    break
    return "", []


def check_branch_creation(command: str, cwd: str = "") -> int:
    """Deny creation of a work branch that breaks the <type>/task-XXXX naming
    rule [gate 4] or is cut from a base other than main [gate C]. Only fires on
    branch-creation forms; fail-open otherwise. Unparseable git text gates
    (GIT_UNKNOWN): the branch name cannot be read, so neither rule can be
    checked."""
    name, rest = new_branch_name(command)
    if name == GIT_UNKNOWN:
        return deny(UNPARSEABLE_GIT_MSG)
    if not name:
        return allow()
    if name.replace("\\", "/") in PROTECTED_BRANCHES:
        return allow()
    if not valid_work_branch(name):
        return deny(
            f"Branch '{name}' breaks the naming rule. Use <type>/task-<id> "
            f"(types: {', '.join(BRANCH_TYPES)}), e.g. 'feature/task-NNNN' or "
            f"'bugfix/task-rbac-0012'. The task number is mandatory - see "
            f".claude/rules/git-workflow.md.")
    pipeline = state.load_pipeline()
    main_branch = str(pipeline.get("main_branch", "main"))
    if main_branch.startswith("{{"):
        main_branch = "main"
    return check_branch_base(command, cwd, name, rest, main_branch)


def check_branch_base(command: str, cwd: str, name: str, rest: list, main_branch: str) -> int:
    """C: a work branch must be cut from up-to-date main. Verify the base is
    main (explicit start-point after the branch name, else the current branch).
    `rest` already stops at the first shell separator - anything past it is a
    new command (e.g. `&& echo ...`), not the branch's start-point.
    Fail-open when git is unavailable."""
    start_point = next((tok for tok in rest if tok and not tok.startswith("-")), None)
    if start_point is not None:
        ok = start_point == main_branch or start_point.split("/")[-1] == main_branch
    else:
        cur = current_branch(command, cwd)
        ok = (cur == main_branch) or (cur == "")  # unknown branch -> fail-open
    if ok:
        return allow()
    return deny(
        f"Branch '{name}' must be cut from up-to-date '{main_branch}', not from the "
        f"current branch. Run: git checkout {main_branch} && git pull, then create the "
        f"branch.")


# --- Workflow mode (config: pipeline.json "workflow") -----------------------
# Two shapes of project, named rather than flagged, because a name says what
# kind of repository this is while a flag only says what it does:
#   pr   - collaborative. Nothing commits on the trunk; the branch is pushed and
#          a human opens the pull request. The DEFAULT, so an adopter inherits
#          the safe shape and opts into the looser one deliberately.
#   solo - single-author. There is no second party to review or to merge, so a
#          LOCAL merge of an approved task branch into the trunk is allowed.
# Pushing to a protected branch is refused in BOTH modes - that is the one
# protection the mode must not touch. push_needs_approval is likewise
# independent of the mode: "I work alone" says nothing about whether the
# remote may be written without a human saying so.
WORKFLOW_PR = "pr"
WORKFLOW_SOLO = "solo"

# `git merge` options that consume the NEXT argv entry, so their argument is
# never mistaken for the source branch (`git merge -m "msg" feature/task-1`).
MERGE_OPTS_WITH_ARG = frozenset({"-m", "-s", "--strategy", "-X",
                                 "--strategy-option", "-F", "--file"})


def workflow_cfg() -> dict:
    cfg = state.load_pipeline().get("workflow", {})
    return cfg if isinstance(cfg, dict) else {}


def workflow_mode() -> str:
    """`solo` only when configured so; anything else (missing, unknown value,
    unreadable config) is the collaborative default."""
    mode = str(workflow_cfg().get("mode") or WORKFLOW_PR).strip().lower()
    return WORKFLOW_SOLO if mode == WORKFLOW_SOLO else WORKFLOW_PR


def push_needs_approval() -> bool:
    """Default true, and only an explicit `false` turns it off - a typo or a
    junk value must not silently open the remote."""
    return workflow_cfg().get("push_needs_approval", True) is not False


def merge_sources(args: list) -> list:
    """Commit-ish positional arguments of a `git merge` argv."""
    sources = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            sources.extend(a for a in args[i + 1:] if a)
            break
        if tok.startswith("-"):
            i += 2 if tok in MERGE_OPTS_WITH_ARG else 1
            continue
        sources.append(tok)
        i += 1
    return sources


def merge_invocations(command: str) -> list:
    """Argv of every `git merge` call in `command`.

    Resolved through git_invocations() rather than matched textually: that is
    what sees `git -C dir merge x` and `git status&&git merge x`, both of which
    a hand-rolled check misses. It also distinguishes the `merge-base`
    subcommand token from `merge`, so read-only base checks are untouched."""
    return [args for sub, args in git_invocations(command) if sub == "merge"]


def pull_invocations(command: str) -> list:
    """Argv of every `git pull` call in `command`.

    A pull IS a merge - `git pull . bugfix/task-NNNN` merges that branch into
    HEAD with no `merge` token anywhere in the argv, so a gate that resolves
    only `sub == "merge"` lets an unreviewed branch onto the trunk."""
    return [args for sub, args in git_invocations(command) if sub == "pull"]


def pull_sources(args: list) -> list:
    """Commit-ish positional arguments of a `git pull` argv.

    Same shape as a merge argv with ONE extra leading positional: the
    repository (`.`, a remote name, a URL). Dropping it is what keeps the
    refusal naming the branch the caller asked for rather than the repo."""
    return merge_sources(args)[1:]


def merge_staleness(command: str, cwd: str, source: str, trunk: str) -> str:
    """'' when `trunk` is an ancestor of `source`, else why the merge is not fresh. One
    git call (rev-list --count source..trunk) through git_run, so the push budget bounds
    it; the first candidate repository that can answer it answers. A count that cannot
    be read is not fresh: the freshness condition fails closed like the other three."""
    count = None
    for repo in repo_candidates(command, cwd):
        try:
            if not Path(repo).is_dir():
                continue
            proc = git_run(["git", "rev-list", "--count", f"{source}..{trunk}"], repo)
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
        if proc.returncode == 0 and proc.stdout.strip().isdigit():
            count = int(proc.stdout.strip())
            break
    wt = worktree_mod()
    if count is None or wt is None:
        return (f"whether '{trunk}' is an ancestor of '{source}' could not be read, so the "
                f"merge is refused rather than guessed. Run `git merge {trunk}` in the "
                f"task's worktree and retry.")
    return wt.stale_message(count) if count else ""


# --- Change-set binding of the commit approval ---------------------------------
# A task in its own worktree stays writable after the User read its diff (the review freeze
# ends at review and a parked task holds no queue), so the approval is bound to what was
# read: the SHA-256 of the task's change set against its merge-base with the trunk, the
# sorted `<new mode> <new blob> <path>` of every file the task adds, changes or deletes.
# The change set and not the literal tree hash, because a sync merge of the trunk into the
# branch (the stale send-back keeps the approval) changes the tree hash and leaves the
# task's own change set byte-identical; any edit, add, delete or mode change, and a sync
# that overlaps the task's files, changes it. Recorded at the commit park (advance.py),
# verified when approve.py records the approval and at the auto-level grant, and checked at
# the commit (judge_git) and at merge condition 3 (check_merge_source). A run with no
# worktree of its own is edit-serialized already and is not bound.
# The binding of a tree that holds no change against its merge-base (SHA-256 of nothing).
EMPTY_BINDING = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


class TreeBindingError(Exception):
    """The change set of a tree cannot be read, so an approval can be neither bound to it
    nor checked against it. Every caller takes the fail-closed side."""


def binding_git(args: list, repo, env: dict | None = None) -> str:
    """Stdout of one git call through git_run (the push budget bounds it); raises
    TreeBindingError for a failure to run, a timeout outside a budget or a non-zero exit.
    PushBudgetExpired is not caught: it must reach handle_bash and deny."""
    argv = ["git", *args]
    try:
        proc = git_run(argv, repo) if env is None else git_run(argv, repo, env=env)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise TreeBindingError(f"git {args[0]}: {type(exc).__name__}") from exc
    if proc.returncode != 0:
        raise TreeBindingError(f"git {args[0]} exited {proc.returncode}: "
                               f"{(proc.stderr or '').strip()[:200]}")
    return proc.stdout.strip()


# `:<old mode> <new mode> <old blob> <new blob> <status>TAB<path>`; quotepath on keeps the
# listing pure ASCII whatever the file names hold.
DIFF_TREE_ARGS = ["-c", "core.quotepath=true", "diff-tree", "-r", "--raw", "--no-renames",
                  "--no-abbrev"]


def binding_entry(line: str) -> str:
    meta, _, path = line.partition("\t")
    fields = meta.split()
    if len(fields) != 5 or not path:
        raise TreeBindingError(f"unreadable diff-tree line {line[:80]!r}")
    return f"{fields[1]} {fields[3]} {path}"


def snapshot_listing(repo, base: str) -> str:
    """diff-tree of `base` against what a `git add -A` would stage in the work tree `repo`
    sits in: a throwaway copy of the real index is staged and written as a tree, so the
    real index and every ref are left exactly as they were."""
    import shutil
    import tempfile

    index = binding_git(["rev-parse", "--path-format=absolute", "--git-path", "index"], repo)
    scratch = ""
    try:
        fd, scratch = tempfile.mkstemp(prefix="binding-index-")
        os.close(fd)
        shutil.copy2(index, scratch)  # the mtime too: git decides what is racily clean by it
        env = {**os.environ, "GIT_INDEX_FILE": scratch}
        binding_git(["add", "-A"], repo, env)
        tree = binding_git(["write-tree"], repo, env)
        return binding_git([*DIFF_TREE_ARGS, base, tree], repo)
    except OSError as exc:
        raise TreeBindingError(f"snapshot: {type(exc).__name__}") from exc
    finally:
        try:
            if scratch:
                os.unlink(scratch)
        except OSError:
            pass


def tree_binding(repo, tip: str = "HEAD", snapshot: bool = False) -> str:
    """The change-set binding of `tip` in `repo` (hex SHA-256). With `snapshot` the
    work tree `repo` sits in is what is bound, uncommitted and untracked files included
    (not ignored ones); without it the committed tree of `tip`. Raises TreeBindingError
    on any git failure, so "cannot tell" is never a value that could match."""
    import hashlib

    import git_state

    repo = Path(repo)
    base = binding_git(["merge-base", git_state.trunk(repo), tip], repo)
    listing = (snapshot_listing(repo, base) if snapshot
               else binding_git([*DIFF_TREE_ARGS, base, f"{tip}^{{tree}}"], repo))
    entries = sorted(binding_entry(line) for line in listing.splitlines() if line.startswith(":"))
    return hashlib.sha256("\n".join(entries).encode("utf-8", "replace")).hexdigest()


def task_binding(task: str) -> str:
    """The snapshot binding of the task's recorded worktree. Raises TreeBindingError when
    the tree is not usable (a MISSING or INVALID tree never falls back to another one)."""
    wt = worktree_mod()
    tree = wt.work_dir(task) if wt is not None else None
    if tree is None:
        raise TreeBindingError(f"the worktree of {task} is not usable")
    return tree_binding(tree, snapshot=True)


def binding_deny(reason: str) -> int:
    return deny(reason)


REAPPROVE = ("surface the diff again (python \"$AGENTRY_ROOT/tools/pipeline/advance.py\" --task {task}) "
             "and wait for a new approval")


def check_commit_binding(task: str, run: dict, command: str, cwd: str, placed: bool) -> int:
    """0, or a deny, for a commit of a task that works in a worktree: it must run in THAT
    tree (a commit tagged for this task from another tree would spend its approval) and
    the tree's change set must be the one the User approved. `placed` says `cwd` is the
    directory this one call runs in; otherwise the command's own placement is read."""
    try:
        where = (cwd or str(state.ROOT)) if placed else str(repo_candidates(command, cwd)[0])
        owner = worktree_mod().owner_of(where, cwd)
    except Exception as exc:
        return binding_deny(f"Commit for {task} refused: which worktree it runs in cannot be "
                            f"told ({exc}). Name the tree with a literal path: "
                            f"`cd <tree> && git commit ...`.")
    if owner != task:
        elsewhere = f"the worktree of {owner}" if owner else "a checkout that is not its worktree"
        return binding_deny(f"Commit for {task} refused: it runs in {elsewhere}, and {task} "
                            f"commits only in its own worktree, so another tree's approval "
                            f"cannot be spent from there.")
    stored = str(run.get("approved_tree") or "")
    if not stored:
        return binding_deny(f"Commit for {task} refused: its approval carries no tree binding "
                            f"(it was recorded without the diff being surfaced). "
                            f"{REAPPROVE.format(task=task).capitalize()}.")
    try:
        current = task_binding(task)
    except PushBudgetExpired:
        raise
    except Exception as exc:
        return binding_deny(f"Commit for {task} refused: the change set of its worktree "
                            f"cannot be read ({exc}), so it cannot be shown to be the one "
                            f"the User approved.")
    if current != stored:
        return binding_deny(f"Commit for {task} refused: the tree changed after the User "
                            f"approved it (approved change set {stored[:12]}, now "
                            f"{current[:12]}). Anything that changes a byte after the diff "
                            f"was surfaced (a formatter, a late edit) needs a new approval: "
                            f"{REAPPROVE.format(task=task)}.")
    return 0


def check_merge_binding(task: str, run: dict, source: str, trunk: str, command: str,
                        cwd: str) -> int:
    """0, or a deny, for the merge of a task that works in a worktree: the change set the
    branch holds must be the one the User approved (merge condition 3)."""
    head = f"Merge into protected branch '{trunk}' refused - condition 3 of 3 failed "
    stored = str(run.get("approved_tree") or "")
    if not stored:
        return binding_deny(f"{head}(commit approval): the approval of {task} carries no tree "
                            f"binding, so the branch cannot be shown to hold the approved "
                            f"change set. {REAPPROVE.format(task=task).capitalize()}.")
    current = None
    for repo in repo_candidates(command, cwd):
        try:
            if Path(repo).is_dir():
                current = tree_binding(repo, tip=source)
                break
        except PushBudgetExpired:
            raise
        except Exception:
            continue
    if current is None:
        return binding_deny(f"{head}(commit approval): the change set of '{source}' could not "
                            f"be read, so the merge is refused rather than guessed.")
    if current != stored:
        return binding_deny(f"{head}(commit approval): '{source}' holds a change set the User "
                            f"did not approve (approved {stored[:12]}, branch {current[:12]}). "
                            f"Take the unapproved changes off the branch, or "
                            f"{REAPPROVE.format(task=task)}.")
    return 0


def check_merge_source(source: str, trunk: str, command: str = "", cwd: str = "") -> int:
    """The conditions a source branch must meet to reach the trunk: three for every task,
    plus a fourth (freshness) for a task that works in a worktree. Each failure names
    WHICH condition failed: repeating the generic branch-name message would send the
    reader hunting the wrong thing at three in the morning."""
    task = task_from_branch(source)
    if not task or not valid_work_branch(source):
        return deny(
            f"Merge into protected branch '{trunk}' refused - condition 1 of 3 failed "
            f"(source branch): '{source}' is not a task branch <type>/task-<id> "
            f"(types: {', '.join(BRANCH_TYPES)}). Only an approved task branch may "
            f"reach the trunk, even in solo workflow mode.")
    try:
        conn = state.connect()
        try:
            run = state.get_run(conn, task)
        finally:
            conn.close()
    except Exception:
        return deny(
            f"Merge into protected branch '{trunk}' refused - the pipeline run state "
            f"(.agentry/state/run.db) could not be read, so the commit approval for "
            f"{task} cannot be verified. This path fails closed on purpose: only an "
            f"approved task reaches the trunk.")
    if run is None:
        return deny(
            f"Merge into protected branch '{trunk}' refused - condition 2 of 3 failed "
            f"(pipeline run): {task} has no row in run.db, so it never went through "
            f"the pipeline. Register it first: python \"$AGENTRY_ROOT/tools/pipeline/advance.py\" "
            f"--task {task} --type <type>.")
    if not run["commit_approved"]:
        return deny(
            f"Merge into protected branch '{trunk}' refused - condition 3 of 3 failed "
            f"(commit approval): the commit checkpoint for {task} was never approved. "
            f"After the User approves: python \"$AGENTRY_ROOT/tools/pipeline/approve.py\" --task "
            f"{task} --gate commit.",
            human=human_notice("merge", task=task, trunk=trunk))
    if run.get("worktree"):
        bound = check_merge_binding(task, run, source, trunk, command, cwd)
        if bound != 0:
            return bound
        stale = merge_staleness(command, cwd, source, trunk)
        if stale:
            return deny(
                f"Merge into protected branch '{trunk}' refused - condition 4 failed "
                f"(freshness): {stale}")
    return allow()


def check_trunk_merge(command: str, trunk: str, cwd: str = "") -> int:
    """Deny `git merge` while HEAD sits on a protected branch, except the one
    case solo mode exists for: merging an already-approved task branch locally.

    In `pr` mode every such merge is refused - the human opens the pull request.
    In `solo` mode the three conditions in check_merge_source() still gate it;
    they guard against merging UNREVIEWED work, which is not a collaboration
    question and therefore holds in both modes."""
    if workflow_mode() != WORKFLOW_SOLO:
        return deny(
            f"Merge into protected branch '{trunk}' is forbidden in '{WORKFLOW_PR}' "
            f"workflow mode: push the task branch and let the human open the pull "
            f"request. A single-author project can set workflow.mode to "
            f"'{WORKFLOW_SOLO}' in .agentry/pipeline.json to merge locally instead. "
            f"See .claude/rules/git-workflow.md.")
    sources = [src for args in merge_invocations(command) for src in merge_sources(args)]
    sources += [src for args in pull_invocations(command) for src in pull_sources(args)]
    if not sources:
        return deny(
            f"Merge into protected branch '{trunk}' refused - condition 1 of 3 failed "
            f"(source branch): this command names no source branch the gate can read "
            f"(a bare `git merge` takes FETCH_HEAD). Name the branch: git merge "
            f"<type>/task-<id>.")
    for source in sources:
        verdict = check_merge_source(source, trunk, command, cwd)
        if verdict != 0:
            return verdict
    return allow()


def push_trunk_names() -> set:
    """The trunk: main + master always, plus the configured main_branch (read by
    leak_guard.trunk_name(), the one reader of that key; an unresolved `{{PLACEHOLDER}}`
    value reads as the default)."""
    try:
        import leak_guard

        trunk = leak_guard.trunk_name()
    except Exception:
        # A broken leak_guard must not raise out of the push path (an uncaught
        # exception in the hook reads as allow): read the key directly so the
        # protected set stays complete, and push_leak_reason() denies the push.
        value = state.load_pipeline().get("main_branch")
        trunk = value.strip() if isinstance(value, str) and not value.startswith("{{") else ""
    return set(PUSH_PROTECTED_ALWAYS) | ({trunk} if trunk else set())


def push_protected_branches() -> set:
    """Every branch a push may never target: the trunk plus pipeline.json
    "protected_branches" (default staging / production)."""
    pipeline = state.load_pipeline()
    names = push_trunk_names()
    extra = pipeline.get("protected_branches")
    if not isinstance(extra, (list, tuple)):
        extra = PUSH_PROTECTED_DEFAULT
    for name in extra:
        name = str(name).strip()
        if name and not name.startswith("{{"):
            names.add(name)
    return names


def push_refspec_pairs(args: list) -> list:
    """(source, destination) branch names of each refspec in a `git push` argv.

    The first non-flag token is the remote; each remaining one is a refspec.
    `main` is main:main; `:main` has an empty source (a deletion); a leading `+`
    and `refs/heads/` or `heads/` are stripped, so `main`, `+main`, `HEAD:main`,
    `HEAD:heads/main` and `refs/heads/main` all have the destination 'main'. `HEAD` and `@` are left as
    written - only the caller knows the checked-out branch. An empty result means
    the command named no refspec, so the caller falls back to the checked-out
    branch."""
    pairs = []
    for spec in push_positionals(args)[1:]:  # positional[0] is the remote
        src, sep, dst = spec.lstrip("+").rpartition(":")
        if not sep:
            src = dst
        if dst:
            pairs.append((HEADS_PREFIX_RE.sub("", src), HEADS_PREFIX_RE.sub("", dst)))
    return pairs


def wildcard_branch_spec(spec: str) -> bool:
    """True for a refspec like `refs/heads/*:refs/heads/*` that lands on branches."""
    dst = spec.lstrip("+").rpartition(":")[2]
    return "*" in spec and (dst.startswith("refs/heads/") or not dst.startswith("refs/"))


def push_fans_out(args: list) -> bool:
    """True when this `git push` argv pushes every local branch: `--all`,
    `--branches`, `--mirror` (or an abbreviation of one), a bare `:` (the matching
    refspec), or a wildcard refspec over branches."""
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            break
        if push_option_in(tok, PUSH_FANOUT_LONG):
            return True
        i += 2 if tok in PUSH_OPTS_WITH_ARG else 1
    return any(wildcard_branch_spec(spec) or spec.lstrip("+") == ":"
               for spec in push_positionals(args)[1:])


def cut_closer(tok: str) -> str:
    """`tok` up to a `)` or backtick that closes a substitution glued to it.

    `echo $(echo x; git push origin main)/foo` keeps `main)/foo` as one word: the
    closer stays in its word when a path follows (see ends_substitution), because
    `python $(pwd)/x/approve.py` must keep its script. For a push that word is the
    ref, and `main)/foo` is no protected branch - so the push to `main` read as a
    push to something else and was allowed. The text behind the closer
    belongs to the outer command, so it goes.

    This cuts wherever a closer stands, so it is only safe on a token whose closer
    is known to be a substitution's: push_ref_with_closer() refuses every other
    `)` or backtick first (a quoted ref `x)y:main` would be cut to `x`).
    The marker pad_separators puts in front of a real glued closer is cut with it."""
    return re.split(r"[)`" + GROUP_CLOSE_MARK + "]", tok, maxsplit=1)[0]


def push_raw_positionals(args: list) -> list:
    """The non-flag tokens of a `git push` argv exactly as shlex left them."""
    positional = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            positional.extend(args[i + 1:])
            break
        if tok.startswith("-"):
            i += 2 if tok in PUSH_OPTS_WITH_ARG else 1
            continue
        positional.append(tok)
        i += 1
    return positional


def push_positionals(args: list) -> list:
    """The non-flag tokens of a `git push` argv: the remote, then the refspecs."""
    return [tok for tok in map(cut_closer, push_raw_positionals(args)) if tok]


SHELL_CLOSER_RE = re.compile(r"[)`]|\$\(")


def push_ref_with_closer(args: list) -> str | None:
    """The first remote or refspec of a `git push` argv that holds a shell closer
    (`)`, a backtick, `$(`) once the quotes are gone, or None.

    Git ref names may hold `)` and a backtick, so a quoted `'x)y:main'` is a real
    ref and cutting it at the `)` would read it as `x` while git published
    `main`. The only closer that is NOT part of the ref is the one
    pad_separators marked as an unquoted substitution closer, and the text from
    that marker on is the outer command's; everything in front of it must be clean.
    A ref that cannot be told apart from a closer is refused, never cut."""
    for tok in push_raw_positionals(args):
        head = tok.split(GROUP_CLOSE_MARK, 1)[0]
        if SHELL_CLOSER_RE.search(head):
            return head
    return None


def push_destructive_reason(args: list) -> str | None:
    """Why this `git push` argv rewrites or removes a remote ref, or None.

    Resolving `--force origin main` and `origin :main` to the target 'main' is
    what lets the trunk-push approval see them at all - and both were denied
    unconditionally before that approval existed. Publishing the trunk is not
    overwriting it and not deleting it, so these keep their old refusal."""
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            break
        if tok.startswith("--"):
            name = push_option_in(tok, PUSH_DESTRUCTIVE_LONG)
            if name:
                return f"it carries {name}" + (
                    "" if tok.split("=", 1)[0] == name else f" (spelled {tok.split('=', 1)[0]})")
        elif tok.startswith("-") and len(tok) > 1:
            hit = sorted(set(tok[1:]) & PUSH_DESTRUCTIVE_SHORT)
            if hit:
                return f"it carries -{''.join(hit)}"
        if tok.startswith("-"):
            i += 2 if tok in PUSH_OPTS_WITH_ARG else 1
            continue
        i += 1
    for spec in push_positionals(args)[1:]:
        if spec.startswith("+"):
            return f"its refspec '{spec}' is forced by the leading +"
        src, sep, _ = spec.rpartition(":")
        if sep and not src and spec != ":":  # a bare `:` is the matching refspec, not a deletion
            return f"its refspec '{spec}' has an empty source side (a deletion)"
    return None


def local_branches(command: str, cwd: str) -> list | None:
    """Local branch names of the repo the command runs in, or None when unreadable."""
    for repo in repo_candidates(command, cwd):
        try:
            if not Path(repo).is_dir():
                continue
            proc = git_run(["git", "for-each-ref", "--format=%(refname:short)", "refs/heads"], repo)
            if proc.returncode == 0:
                return proc.stdout.split()
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
    return None


def push_remote(args: list) -> str | None:
    """The remote a `git push` argv names: its first positional (a remote name or
    a URL), else the `--repo` value, else None - git then falls back to the
    branch's configured remote, which the gate does not resolve."""
    positional = push_positionals(args)
    if positional:
        return positional[0]
    for i, tok in enumerate(args):
        if tok == "--":
            break
        if tok == "--repo" and i + 1 < len(args):
            return args[i + 1]
        if tok.startswith("--repo="):
            return tok.partition("=")[2] or None
    return None


def push_pairs(command: str, branch: str, local: list | None = None) -> list | None:
    """(source, destination) branch names the push moves, or None when it cannot
    be resolved. See push_remote_pairs, which also carries the remote."""
    triples = push_remote_pairs(command, branch, local)
    return None if triples is None else [(src, dst) for _, src, dst in triples]


def push_remote_pairs(command: str, branch: str, local: list | None = None) -> list | None:
    """(remote, source, destination) of every ref the push moves, or None when it
    cannot be resolved. `remote` is what that git call names (push_remote), so a
    chain pushing to two places keeps each ref with its own remote.

    Fail-CLOSED by design: None means the caller must DENY. Fail-open belongs at
    the top-level exception handler, not in the step that decides whether a push
    is gated - guessing "probably fine" there is exactly how a protected branch
    gets pushed. Returns None for a push visible only to the substring net
    (`bash -c "git push origin main"`), for a refspec-less push or a `HEAD` / `@`
    whose checked-out branch could not be read, and for a fan-out push (`--all`,
    `--mirror`, a wildcard) whose local branches (`local`) could not be listed.

    `HEAD` and `@` are the checked-out branch, not branches of that name: left as
    is, `git push origin HEAD` slipped past the protected-branch check while
    sitting on the trunk. A fan-out push counts as pushing the configured trunk
    and every local branch."""
    invocations = [args for sub, args in git_invocations(command) if sub == "push"]
    if not invocations:
        return None
    if any(push_ref_with_closer(args) is not None for args in invocations):
        return None
    pairs = []
    for args in invocations:
        remote = push_remote(args)
        fans_out = push_fans_out(args)
        specs = push_refspec_pairs(args)
        if fans_out:
            if local is None:
                return None
            trunk = str(state.load_pipeline().get("main_branch") or "main")
            pairs.extend((remote, name, name) for name in dict.fromkeys([*local, trunk])
                         if not name.startswith("{{"))
            specs = [(src, dst) for src, dst in specs if "*" not in src + dst]
        elif not specs:
            specs = [(branch, branch)]
        for spec in specs:
            names = []
            for name in spec:
                if name in ("HEAD", "@"):
                    name = branch
                    if not name:
                        return None
                names.append(name)
            if not any(names):
                return None
            pairs.append((remote, *names))
    return pairs


def push_target_branches(command: str, branch: str, local: list | None = None) -> list | None:
    """Destination branch names the push would land on, or None when it cannot
    be resolved (see push_pairs)."""
    pairs = push_pairs(command, branch, local)
    return None if pairs is None else [dst for _, dst in pairs]


def pushed_tasks(command: str, branch: str, local: list | None = None) -> list | None:
    """Task ids whose push approval this push needs, or None when it moves a ref
    that cannot be tied to any task. Judged by the refs it pushes and not by the
    checked-out branch: every pair needs the task of its SOURCE plus
    the task of its DESTINATION.

    The trunk as a source needs no task only when the destination is protected:
    that is the publication the trunk marker covers (check_push_target judges it).
    A trunk source sent to any other destination (`main:other`) falls back to the
    checked-out task like any source. Any other source is the work being shipped
    and needs its own task, whatever the destination; a source that names none
    (a sha, `HEAD~1`, `scratch`) falls back to the checked-out branch's task, and
    when that names none either and the destination is protected the push is
    unverifiable (None). The destination's own task is needed as well, so
    `HEAD:bugfix/task-NNNN` needs both."""
    trunk = push_trunk_names()
    protected = push_protected_branches()
    head_task = task_from_branch(branch)
    tasks = []
    for src, dst in push_pairs(command, branch, local) or []:
        found = []
        if src not in trunk or dst not in protected:
            src_task = task_from_branch(src) or head_task
            if not src_task and dst in protected:
                return None
            found.append(src_task)
        found.append(task_from_branch(dst))
        for task in found:
            if task and task not in tasks:
                tasks.append(task)
    return tasks


# --- Publishing the trunk in solo mode (approve.py --trunk-push) ------------
# In `solo` mode the trunk is written by the gated local merge, so the only way
# its commits reach the remote is a push OF the trunk - which this gate refused
# unconditionally, leaving a solo project's remote permanently stale. The
# refusal's stated reason ("a pull request
# reaches the trunk") does not exist in solo mode.
#
# What it needs is what every push needs: the User's explicit approval, recorded
# where the gate can read it. The marker is ONE-SHOT - the push that it allows
# deletes it - so an approval covers a push rather than a mode. In `pr` mode the
# marker means nothing: approve.py refuses to write one, and this reader refuses
# to honour one that exists anyway.
def trunk_push_marker_path() -> Path:
    """The one-shot trunk-push approval for this lane. A function, not a
    constant: the tests repoint state.STATE_DIR. Suffixed exactly as state.py
    suffixes run.db / mode / approvals - one conveyor per lane means one
    approval per lane."""
    return state.STATE_DIR / f"trunk_push{state.LANE_SUFFIX}"


TRUNK_PUSH_DEFAULT_REMOTE = "origin"


def trunk_push_remote(target: str) -> str | None:
    """The remote the User approved publishing `target` to from this lane, or None
    when no approval stands. A marker written before the remote was recorded names
    none, which reads as the default remote.

    Fail-CLOSED on every doubt: wrong mode, missing marker, unreadable or
    malformed JSON, a marker naming a different trunk, or a remote that is not a
    non-empty string all read as "not approved". `main` and `master` only - a push
    to staging or production is not what solo mode leaves unreachable."""
    if target not in PUSH_PROTECTED_ALWAYS or workflow_mode() != WORKFLOW_SOLO:
        return None
    try:
        data = json.loads(trunk_push_marker_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or str(data.get("trunk") or "") != target:
        return None
    remote = data.get("remote", TRUNK_PUSH_DEFAULT_REMOTE)
    return remote if isinstance(remote, str) and remote.strip() else None


def trunk_push_approved(target: str, remote: str | None) -> bool:
    """True when the User approved publishing `target` to `remote` from this lane.
    `remote` is what the push names (push_remote); a push that names none cannot
    be matched to the approval and is not covered by it."""
    approved = trunk_push_remote(target)
    return approved is not None and remote == approved


def allow_push_to_main() -> bool:
    """pipeline.json `allow_push_to_main`: a project-level decision to let a plain
    push reach the trunk without the one-shot marker. Default false, and only a
    literal `true` turns it on - a typo, a string or an unreadable config must
    not open the remote, the same reading push_needs_approval() gives its key.
    It never covers force or delete pushes, and never an extra protected branch."""
    return state.load_pipeline().get("allow_push_to_main", False) is True


def consume_trunk_push_marker() -> bool:
    """Spend the approval on the push it allowed: one push per approval.

    The marker is renamed to a unique spent name (os.replace is atomic), so two
    pushes racing for one approval cannot both win: the loser finds no marker. True
    only when THIS call took the marker out of the way. False on any failure (the
    marker already gone, or a rename that failed), and the caller must then deny:
    an unlink that failed silently would leave a one-shot approval standing for
    the next push."""
    marker = trunk_push_marker_path()
    spent = marker.with_name(f"{marker.name}.spent-{uuid.uuid4().hex}")
    try:
        os.replace(marker, spent)
    except OSError:
        return False
    try:
        spent.unlink()  # tidy only; the approval is gone either way
    except OSError:
        pass
    return True


def leak_check(ref: str, repo) -> tuple:
    """leak_guard.check(ref, repo): (0, []) clean, (1, leaked paths), (2, [error]).
    One seam, so the import itself sits inside the caller's fail-closed handler and
    a test can stand in for the git lookups."""
    import leak_guard

    return leak_guard.check(ref, repo, deadline=_push_deadline)


def push_repo(command: str, cwd: str) -> str | None:
    """The working tree the push runs in: the first repo_candidates() entry git
    accepts as one, or None when none is."""
    for repo in repo_candidates(command, cwd):
        try:
            if not Path(repo).is_dir():
                continue
            proc = git_run(["git", "rev-parse", "--is-inside-work-tree"], repo)
            if proc.returncode == 0 and proc.stdout.strip() == "true":
                return str(repo)
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
    return None


LEAK_PATHS_SHOWN = 10


def implicit_push_remote(command: str, cwd: str, branch: str) -> str | None:
    """The remote a push that names none goes to, in git's own order:
    branch.<b>.pushRemote, remote.pushDefault, branch.<b>.remote, else origin.
    None when git cannot be asked, which the caller treats as not matching."""
    repo = push_repo(command, cwd)
    if repo is None:
        return None
    keys = [f"branch.{branch}.pushRemote", "remote.pushDefault", f"branch.{branch}.remote"]
    try:
        for key in keys:
            proc = git_run(["git", "config", "--get", key], repo)
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()
            if proc.returncode not in (0, 1):  # 1 is "key not set"
                return None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return TRUNK_PUSH_DEFAULT_REMOTE


def push_leak_reason(command: str, cwd: str, sources: list) -> str:
    """Why this push may not go out because of what it would publish (leak
    guard), or '' when every pushed source is clean. Fail-CLOSED: the guard
    raising, answering anything but 0, or the repo being unfindable all read as a
    leak, because the caller would otherwise allow on an exception."""
    try:
        repo = push_repo(command, cwd)
        if repo is None:
            return "the repository this push runs in could not be found"
        for ref in dict.fromkeys(src for src in sources if src):
            code, lines = leak_check(ref, repo)
            if code == 0:
                continue
            shown = ", ".join(str(line) for line in lines[:LEAK_PATHS_SHOWN])
            if code == 1:
                import leak_guard

                return (f"'{ref}' would publish project-internal files that {leak_guard.base_ref()} "
                        f"does not have: {shown}")
            return f"'{ref}' could not be checked ({shown})"
        return ""
    except PushBudgetExpired:
        return f"the push checks did not finish within their {PUSH_BUDGET:g}s time budget"
    except Exception as exc:  # any failure here must deny, not allow
        return f"the check itself failed ({type(exc).__name__})"


def check_push_target(command: str, branch: str, local: list | None = None,
                      cwd: str = "", orch: bool = True) -> tuple:
    """(verdict, spend) - deny a push landing on any protected branch, in every
    spelling the argv resolver can see: `origin main`, `HEAD:main`, `+main`,
    `--force origin main`, `feature:main`, and the refspec-less form while
    sitting on a protected branch. The one exception is the approved trunk push
    above, and `spend` is true when this push may consume that approval. The
    approval names the remote it was given for, so the same ref sent to another
    remote or a URL is a different push.

    A push that passes all of that is then checked by the leak guard, whatever
    branch it publishes.

    The marker is NOT consumed here: handle_bash can still refuse the command
    afterwards (wrong branch, no run row, task push unapproved), and an approval
    burned by a push that never happened is an approval the User has to give
    twice. The caller spends it only on the way out through allow().

    `orch` is False for a subagent payload. The marker belongs to the orchestrator
    (the User approved the ORCHESTRATOR's push), and nothing binds it to a caller, so
    a subagent that pushed the trunk would spend it. Subagents never push the trunk:
    that is denied before the marker, allow_push_to_main or the remote is read."""
    protected = push_protected_branches()
    for args in (a for sub, a in git_invocations(command) if sub == "push"):
        closer_ref = push_ref_with_closer(args)
        if closer_ref is not None:
            return deny(
                f"This push names '{closer_ref}', a remote or ref that holds a shell "
                f"closer (a parenthesis, a backtick or $( ). Git allows those in a branch "
                f"name, but the gate cannot tell such a name from the end of a command "
                f"substitution, so it refuses rather than cut the ref and guess where it "
                f"lands. Push a branch whose name has none of them: git push -u origin "
                f"<type>/task-<id>."), False
    triples = push_remote_pairs(command, branch, local)
    if triples is None:
        return deny(
            "This push cannot be resolved to a target branch, so the gate refuses "
            "rather than guessing (an unresolvable push gates). Run git push "
            "directly instead of wrapping it in another shell, and name the branch: "
            "git push -u origin <type>/task-<id>. The trunk is reached by a pull "
            "request in 'pr' mode or by an approved local merge in 'solo' mode, "
            "never by a push."), False
    destructive = None
    for args in (a for sub, a in git_invocations(command) if sub == "push"):
        destructive = destructive or push_destructive_reason(args)
    approved = False
    for remote, _src, name in triples:
        if name not in protected:
            continue
        # A subagent has no approval to use: neither the marker nor allow_push_to_main
        # is read for it, and the marker is left as the User recorded it.
        subagent_trunk = not orch and name in push_trunk_names()
        if remote is None and not destructive and not subagent_trunk and trunk_push_remote(name):
            remote = implicit_push_remote(command, cwd, branch)
        if not destructive and not subagent_trunk and trunk_push_approved(name, remote):
            approved = True
            continue
        if (not destructive and not subagent_trunk and name in push_trunk_names()
                and allow_push_to_main()):
            continue
        approved_remote = None if destructive or subagent_trunk else trunk_push_remote(name)
        return deny(
            f"Push to protected branch '{name}' is forbidden (protected: "
            f"{', '.join(sorted(protected))}) in every workflow mode. Push your "
            f"work branch instead - '{name}' is reached by a pull request in 'pr' "
            f"mode or by an approved local merge in 'solo' mode, never by a push. "
            f"See .claude/rules/git-workflow.md."
            + (" A subagent never pushes the trunk, approved or not: the approval is the "
               "User's for the orchestrator's one push and is left unspent. Report to the "
               "orchestrator instead." if subagent_trunk else "")
            + (f" An approved trunk push cannot cover this one: {destructive}, and "
               f"publishing the trunk is neither rewriting nor deleting it - the "
               f"approval is left unspent." if destructive else "")
            + (f" The trunk-push approval on file is for the remote '{approved_remote}', "
               f"and this push goes to {remote or 'a remote the gate could not resolve'}; "
               f"it is left unspent. Name that remote in the command, or record a new "
               f"approval with --remote." if approved_remote else "")), False
    # A push naming an approved trunk AND an unapproved protected branch is
    # denied above, and must not have burned the approval on the way out.
    leak = push_leak_reason(command, cwd, [src for _, src, _ in triples])
    if leak:
        return deny(
            f"Push refused by the leak guard: {leak}. A real project's memory, overlay "
            f"and task files must never reach the public repository, and a check that "
            f"cannot run counts as a leak. See .claude/rules/git-workflow.md."), False
    return allow(), approved


def repo_bootstrap(command: str, cwd: str, main_branch: str) -> bool:
    """True when the repo has no commits yet (unborn HEAD), or the
    configured main branch does not exist yet - there is no main to cut a
    task branch from, so the branch-naming/base rule cannot apply. Fail-open
    means "no exemption" here: any git error falls back to the existing,
    unchanged branch-gate behavior rather than silently granting a bypass."""
    for repo in repo_candidates(command, cwd):
        try:
            if not Path(repo).is_dir():
                continue
            # A non-zero exit from `rev-parse --verify HEAD` means EITHER
            # "unborn HEAD" OR "not a git repository at all" - the two are
            # indistinguishable from that command alone. Confirm this really
            # is a repo first; if not, fall through to the next candidate
            # (same fall-through discipline as current_branch/staged_files),
            # instead of granting a bootstrap exemption for a path that has
            # no repo here (e.g. the workspace root in a multi-repo layout).
            is_repo = git_run(["git", "rev-parse", "--is-inside-work-tree"], repo)
            if is_repo.returncode != 0 or is_repo.stdout.strip() != "true":
                continue
            head = git_run(["git", "rev-parse", "--verify", "-q", "HEAD"], repo)
            if head.returncode != 0:
                return True  # unborn HEAD - zero commits
            branch = git_run(["git", "rev-parse", "--verify", "-q", f"refs/heads/{main_branch}"], repo)
            return branch.returncode != 0
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
    return False


# --- Planning-and-documentation path set ---
# The work product lives under .agentry/. Paths under .claude/ do not hold it - a
# write to one is a stray, not bookkeeping, and must not be exempt.
C2_PREFIXES = (
    ".agentry/plans/",
    ".agentry/specs/",
    ".agentry/tasks/",
    "docs/",
)
C2_ROOT_MD_RE = re.compile(r"^[^/]+\.md$", re.IGNORECASE)


def matches_c2(path: str) -> bool:
    p = path.replace("\\", "/").lower()
    if C2_ROOT_MD_RE.match(p):
        return True
    return any(p.startswith(prefix) for prefix in C2_PREFIXES)


def staged_files(command: str, cwd: str) -> list:
    for repo in repo_candidates(command, cwd):
        try:
            if not Path(repo).is_dir():
                continue
            # --no-renames: without it, git prints only the post-image path
            # for a detected rename (e.g. `git mv real/code.py .agentry/plans/x.md`
            # shows as one line, `.agentry/plans/x.md`), which would let renamed
            # code slip through the planning exemption undetected.
            proc = git_run(["git", "diff", "--cached", "--name-only", "--no-renames"], repo)
            if proc.returncode == 0:
                return [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
    return []


def commit_uses_dash_a(command: str) -> bool:
    """git commit -a / -am / --all stages every dirty tracked file at commit
    time, after the index was already inspected - an unrelated dirty code file
    would ship silently through the planning exemption. The exemption is
    refused outright for -a/-am/--all rather than diff against `git diff
    HEAD --name-only`, because that HEAD-diff already includes everything the
    plain index check does PLUS every unstaged tracked change, i.e. it is just
    a more expensive way to reach "not all planning paths" - refusing directly is the
    same outcome with less surface. Tokenized via git_invocations() so a
    flag-looking substring inside a quoted commit message isn't mistaken for a
    real flag, and a global option can't hide the subcommand.

    KNOWN LIMITATION - this check is textual and NOT total. It only sees flags
    present in the command itself. An `-a` that arrives through git config or an
    alias (`git -c alias.ci='!git commit -a' ci`, or an `[alias]` entry in
    .gitconfig) is invisible here, so such a commit could still be granted the
    planning exemption. Resolving aliases would mean shelling out to `git config`
    per repo on every hook call, which is not worth it. Do not assume
    this function catches every `-a` commit."""
    for sub, args in git_invocations(command):
        if sub == GIT_UNKNOWN:
            return True  # unparseable git text - refuse the exemption
        if sub != "commit":
            continue
        for tok in args:
            if tok == "--":
                break
            if tok == "--all":
                return True
            if tok.startswith("-") and not tok.startswith("--") and "a" in tok[1:]:
                return True
    return False


def planning_only_commit(command: str, cwd: str) -> bool:
    """The exemption applies only when every staged path matches the
    planning path set - all-or-nothing by construction, so one path outside the set
    disqualifies the whole commit. No staged files means nothing to exempt.
    A `-a`/`-am`/`--all` commit never qualifies (see commit_uses_dash_a)."""
    if commit_uses_dash_a(command):
        return False
    files = staged_files(command, cwd)
    return bool(files) and all(matches_c2(f) for f in files)


# The forbidden target reached by a REAL redirect operator: `>`, `>>`, `2>`,
# `&>`, `<`, with or without a space before the target, and with the target
# optionally quoted. Not `in command`: that read the literal inside a commit
# message, a heredoc body or a prose argument as the act itself.
# The lookbehind keeps arrows (`->`, `-->`, `=>`) out; a word glued to the
# operator (`echo hi>/dev/null`) is still a redirect and still matches.
DEV_NULL_REDIR_RE = re.compile(
    r"(?<![-<>=])\d*[<>&]{0,2}[<>]\s*['\"]?/dev/null['\"]?(?![\w./-])", re.IGNORECASE)


def redirects_to_dev_null(command: str, _depth: int = 0) -> bool:
    """True when `command` really redirects to the forbidden target.

    Heredoc bodies are dropped first, and a match is kept only when the
    OPERATOR sits outside quotes - mask_quoted() preserves length, so the
    masked string can be indexed by the match offset in the original. That is
    what separates `ls 2>/dev/null` (a redirect) from
    `memory.py --fix "never write 2>/dev/null"` (a sentence about one), while a
    quoted TARGET (`> '/dev/null'`) stays caught because its operator is bare.

    Nested bodies are then scanned recursively, the same layering
    redirect_write_target() and git_invokes() carry. Without it the quoting
    awareness above WAS the bypass: `bash -c 'ls >/dev/null'` has its operator
    inside a quoted span, so every match was discarded and the wrapped form was
    allowed where the bare one is denied."""
    text = strip_heredocs(command)
    masked = mask_quoted(text)
    if any(masked[m.start()] == text[m.start()]
           for m in DEV_NULL_REDIR_RE.finditer(text)):
        return True
    if unscannable_depth(command, _depth):
        return True
    return any(redirects_to_dev_null(body, _depth + 1)
               for body in nested_command_bodies(command))


def check_piped_test_suite(command: str) -> int:
    """H: deny piping a test-suite run into a pager/filter."""
    if not gates_cfg().get("forbid_piped_test_suite"):
        return allow()
    sink = piped_test_suite_sink(command)
    if not sink:
        return allow()
    return deny(
        f"Piping a test-suite run (unittest / pytest) into '{sink}' is denied "
        f"(gates.forbid_piped_test_suite). Run the suite unpiped, capture it "
        f"(`out=$(cmd 2>&1)`), or redirect it into a file under the project's tmp/.")


def check_destructive_and_repl(command: str, low: str) -> int:
    """A + B + G, all data-driven from pipeline.json 'gates' so no project/stack
    scope leaks into the code."""
    cfg = gates_cfg()

    if cfg.get("forbid_dev_null"):  # B
        operand = eval_redirect(command)
        if operand:
            return deny(
                f"`eval` carries a redirect operator in a string this gate cannot "
                f"resolve ('{operand}'). The target of an eval'd redirect is only "
                f"known once it runs, so the redirect policy (gates.forbid_dev_null) "
                f"cannot be checked and the gate refuses rather than guessing. Write "
                f"the command out instead of eval'ing it.")
    if cfg.get("forbid_dev_null") and redirects_to_dev_null(command):  # B
        return deny("Redirect to /dev/null is denied by project policy "
                    "(gates.forbid_dev_null). Drop the redirect, or capture output: "
                    "out=$(cmd 2>&1), or write it to a file under tmp/. Do not use "
                    ">NUL or 2>NUL: it creates a file named NUL that Windows cannot delete.")

    allow_if = [str(s).lower() for s in cfg.get("destructive_allow_if", [])]  # A
    for pat in cfg.get("destructive_command_patterns", []):
        try:
            if re.search(pat, command, re.IGNORECASE):
                if any(a in low for a in allow_if):
                    return allow()
                return deny(f"Destructive command blocked by project policy (matched '{pat}'): "
                            f"it can irreversibly wipe data. Use the safe, additive alternative "
                            f"for this stack. See .claude project rules.")
        except re.error:
            continue

    kw = str(cfg.get("repl_write_keyword", "")).lower()  # G
    if kw and kw in low:
        for pat in cfg.get("repl_write_patterns", []):
            try:
                if re.search(pat, command, re.IGNORECASE):
                    return deny("Write operation inside the live REPL hits the real dev "
                                "database and persists junk. Use a rolled-back test or "
                                "read-only queries instead. See .claude testing rules.")
            except re.error:
                continue
    return allow()


def check_commit_attribution(command: str) -> int:
    """D: no AI-authorship trailer in commit messages."""
    if not git_invokes(command, "commit"):
        return allow()
    if AI_ATTRIB_RE.search(command):
        return deny("Commit message carries an AI-authorship trailer (Co-Authored-By / "
                    "Generated by / AI-assisted). Remove it - no AI attribution in commits, ever.")
    return allow()


def has_forbidden_dash(text: str) -> bool:
    return any(d in text for d in EM_EN_DASH)


def under_home_claude(file_path: str) -> bool:
    """H: writes under the runtime home ~/.claude/ (never the project's own
    .claude/) store project data outside the repo - forbidden. Exception:
    ~/.claude/plans/ is the harness's own plan-mode scratch area (Claude Code
    forces the plan file there); denying it bricks plan mode, and the final
    plan is copied into <project>/.agentry/plans/ anyway.
    Exception 2: exactly ~/.claude/CLAUDE.md, the user's own global
    memory file - not project data. The compare is on the resolved path, case-folded
    on Windows (normcase), so a CLAUDE.md in a subdirectory, a `..` spelling that
    lands elsewhere, or a symlink to another file stays denied."""
    if is_unc(file_path):
        return False
    try:
        p = Path(file_path).resolve()
        home_claude = (Path.home() / ".claude").resolve()
        if p == home_claude or home_claude in p.parents:
            if (home_claude / "plans") in p.parents:
                return False  # harness plan-mode scratch file - allowed
            if os.path.normcase(p) == os.path.normcase(home_claude / "CLAUDE.md"):
                return False  # the user's global CLAUDE.md - allowed
            # allow if it is actually the project's own .claude (repo under home)
            root_claude = (state.ROOT / ".claude").resolve()
            return not (p == root_claude or root_claude in p.parents)
        return False
    except (OSError, ValueError):
        return False


def active_review_run(conn, path: str = "", cwd: str = "") -> dict | None:
    """The 'review' stage is read-only: the reviewer analyzes the tree, so a code
    edit underneath it would invalidate the findings it is producing.

    A review run with a recorded worktree freezes only the edits inside its own tree
    (`path` placed by worktree.owner_of): another task's tree stays editable, and any
    doubt about the tree or the path keeps the freeze (owns_path). A run with no
    recorded worktree (a legacy run, which reviews the one shared checkout) freezes
    every code edit, as does a call with no `path`."""
    for r in state.all_runs(conn):
        if (r["stage"] == "review" and r["stage_status"] != state.ST_BLOCKED
                and not state.is_paused(r)):
            if path and r.get("worktree") and not owns_path(r["task"], path, cwd):
                continue
            return r
    return None


# --- Task worktrees (behind worktrees.enabled) ------------------
# worktree.py owns every fact about trees: the flag, which tree a task owns, which
# checkout is the trunk. It is imported lazily and no check here starts a subprocess
# (the push budget and the hook watchdog are unchanged). While the flag is off and no run
# records a tree, nothing below can change a verdict. Once worktrees are in play a
# question the module cannot answer reads against the caller: the review freeze stays,
# and a subagent's edit or shell write is refused (the main thread is never bricked by
# a broken module: it is the only caller that can repair one).
def worktree_mod():
    try:
        import worktree
    except Exception:
        return None
    return worktree


def config_flag_on() -> bool:
    """worktrees.enabled read straight from the config, by the same literal-true rule as
    worktree.enabled()."""
    try:
        cfg = state.load_pipeline().get("worktrees")
        return isinstance(cfg, dict) and cfg.get("enabled") is True
    except Exception:
        return False


def worktrees_on() -> bool:
    """worktrees.enabled. When the module cannot be asked the config answers, so a broken
    module cannot read as 'flag off' while the config says on."""
    try:
        return bool(worktree_mod().enabled())
    except Exception:
        return config_flag_on()


def worktrees_active() -> bool:
    """Worktrees are in play: the flag is on, or a run that is not done records a tree
    (turning the flag off keeps the trees that exist)."""
    if worktrees_on():
        return True
    try:
        conn = state.connect()
        try:
            return any(r.get("worktree") and r["stage"] != "done" for r in state.all_runs(conn))
        finally:
            conn.close()
    except Exception:
        return False


def owns_path(task: str, path: str, cwd: str = "") -> bool:
    """Whether `path` lies in the recorded worktree of `task`. True on any doubt:
    worktree.owner_of raises Doubt for an unreadable store, a path it cannot place and a
    run that records a tree path that is not valid, and a module that cannot be loaded
    raises as well. Only a clean answer that names no tree, or another task's, says no."""
    try:
        return worktree_mod().owner_of(path, cwd) == task
    except Exception:
        return True


# `\\?\E:\x`, `\\.\E:\x` and `//?/E:/x` are LOCAL spellings of `E:\x` (worktree.EXTENDED_RE,
# which this module cannot import at load time: worktree imports it).
EXTENDED_LOCAL_RE = re.compile(r"^[\\/]{2}[?.][\\/](?=[A-Za-z]:)")


def in_trunk_checkout(path: str, cwd: str = "", strict: bool = False) -> bool:
    """Whether `path` lies in a trunk checkout and outside .agentry/ (bookkeeping is
    never frozen, as everywhere else in this file). The caller asks worktrees_on()
    first: the freeze exists only while the flag is on. `strict` (a subagent) reads a
    failed lookup as 'trunk'. The extended-length spelling of a local path is placed
    like the plain one: only a real network path is outside."""
    path = EXTENDED_LOCAL_RE.sub("", str(path or "").strip().strip("'\""))
    if not path or is_unc(path):
        return False
    low = normalize(path)
    if low.startswith(".agentry/") or "/.agentry/" in low:
        return False
    try:
        return bool(worktree_mod().is_trunk_checkout(path, cwd))
    except Exception:
        return strict


def primary_trunk_checkout(path: str) -> bool:
    """Whether `path` lies in a primary checkout (a repos{} entry whose .git is a
    DIRECTORY, not a linked worktree's file) that no feature branch is known to hold: its
    HEAD is on the trunk, detached or unreadable. worktree.is_trunk_checkout asks only for
    HEAD on the trunk, so a command that moves HEAD off it would lift the freeze; the
    HEAD-moving commands are refused against this wider test. Any doubt is True."""
    try:
        import git_state

        def real(p) -> str:
            return os.path.normcase(os.path.realpath(str(p)))

        target, best = real(path), None
        for repo in git_state.repos():
            here = real(repo)
            if ((target == here or target.startswith(here.rstrip("\\/") + os.sep))
                    and (best is None or len(here) > len(best[0]))):
                best = (here, Path(repo))
        if best is None or not (best[1] / ".git").is_dir():
            return False
        head = (best[1] / ".git" / "HEAD").read_text(encoding="utf-8", errors="replace").strip()
        if head.startswith("ref: refs/heads/"):
            return head[len("ref: refs/heads/"):] == git_state.main_branch()
        return True
    except Exception:
        return True


TRUNK_CHECK_FAILED = "(the trunk-freeze check failed on this command)"


def trunk_bash_write(command: str, cwd: str = "", strict: bool = False) -> str:
    """The first path a Bash command writes (a redirect, tee, sed -i, cp, mv, rm, mkdir,
    touch, install, dd of=, rmdir, unlink, find -delete, patch, and the git calls that
    rewrite the working tree) inside a trunk checkout outside .agentry/, else ''. An
    operand the shell expands ($, a backtick) cannot be placed, so it is returned as
    written: the freeze fails closed on it. A bare `nul` is the session cleanup. The
    operands are agent_gate's, imported lazily because agent_gate imports this module.
    `strict` (a subagent) reads a failure of the check as a hit."""
    try:
        import agent_gate

        pairs = [(tok, dirs) for tok, dirs, _ in agent_gate.write_operands(command, cwd, paths_only=True)]
        pairs.extend(agent_gate.trunk_write_operands(command, cwd))
        for tok, dirs in pairs:
            tok = tok.strip().strip("'\"")
            if not tok or tok.lower() == "nul":
                continue
            if "$" in tok or "`" in tok:
                return tok
            if any(in_trunk_checkout(tok, d, strict) for d in dirs):
                return tok
    except Exception:
        return TRUNK_CHECK_FAILED if strict else ""
    return ""


TRUNK_FREEZE_MSG = (
    "'{target}' is inside the trunk checkout. With worktrees.enabled the checkout on the "
    "trunk branch takes no edits: every task works in its own worktree and the solo "
    "merge runs from this checkout. Edit in the task's worktree (python "
    "\"$AGENTRY_ROOT/tools/pipeline/worktree.py\" --list shows it, the Task worktree line of your "
    "dispatch names it) with an absolute path under it.")
TRUNK_CHECK_FAILED_MSG = (
    "{target}: the command is refused rather than allowed unchecked. Retry with a simpler "
    "command, or report it to the orchestrator.")
TRUNK_EXPANSION_MSG = (
    "'{target}' is written through a shell expansion, so the gate cannot tell whether it "
    "lands in the trunk checkout, which takes no writes while worktrees.enabled. Write to a "
    "literal path under your task's worktree (the Task worktree line of your dispatch "
    "names it) or under tmp/.")


def trunk_freeze_deny(target: str) -> int:
    if target == TRUNK_CHECK_FAILED:
        message = TRUNK_CHECK_FAILED_MSG
    elif "$" in target or "`" in target:
        message = TRUNK_EXPANSION_MSG
    else:
        message = TRUNK_FREEZE_MSG
    return deny(message.format(target=target))


def is_bookkeeping(path: str) -> bool:
    # .agentry/ carries the work product (tasks, plans, specs,
    # state); it is bookkeeping for the same reason .claude/ is.
    # The docs profile's question, not the orchestrator's: the trees match at ANY depth
    # (`some/repo/.claude/rules/x.md` is bookkeeping here, and not for orch_allowed_path(),
    # which anchors them at the project root). README files and the root CLAUDE.md are
    # the documents the docs profile owns, and `..` is resolved first so
    # `docs/../src/a.py` cannot ride the docs/ prefix.
    p = normalize(path)
    return (any(p.startswith(x) or "/" + x in p for x in ORCH_ALLOW_PREFIXES)
            or bool(README_RE.search(p)) or is_root_claude_md(path))


# --- per-task plan approval ---------------------------------------
# The build flow's first steps are `plan` (the owning agent writes what it intends
# to change and why) and `plan-approval` (the User's checkpoint). Until the plan
# approval is recorded in run.db, nothing outside .agentry/ may be written for
# that task: the commit gate cannot stand in for it, because by the time a commit
# is attempted every stage has already run. Edit and Write are denied here, the
# way a commit is denied without its approval, and so are the shell spellings of
# a file write the gate can read. Interpreter-written files (`python -c
# "open(...).write(...)"`) are not seen - the stated limit shared with every
# other command check in this file.
#
# Read from config, never from a stage name: a flow with no stage that declares
# the `plan` checkpoint has nothing pending, so a pipeline.json written before
# this step existed behaves exactly as it did. Fail-open on any error.
PLAN_CHECKPOINT = "plan"
PLAN_WRITE_PREFIX = ".agentry/"
PLAN_GIT_WRITERS = frozenset({"restore", "reset", "clean", "rebase"})
PLAN_GIT_STASH_ARGS = ("pop", "apply", "drop")
PLAN_PATH_COMMANDS = frozenset({"rm", "mv", "cp", "mkdir", "ln", "chmod", "truncate"})


def plan_checkpoint_index(pipeline: dict, which: str = state.BUILD) -> int | None:
    """Position of the first stage of `which` that declares the plan checkpoint."""
    for i, stage in enumerate(state.stages(pipeline, which)):
        declared = stage.get("checkpoints")
        if isinstance(declared, list) and PLAN_CHECKPOINT in {str(c).lower() for c in declared}:
            return i
    return None


def plan_pending(run: dict | None, pipeline: dict) -> bool:
    """True for a build-flow run that has not yet passed its plan checkpoint: it
    stands at or before the stage declaring it and the approval is not recorded.
    A run past the stage, a run on another flow, and a config without the stage
    are all False. The plan flow keeps its own `approval` stage and its own
    parking in advance.py."""
    if not run or run.get("plan_approved") or state.run_pipeline(run) != state.BUILD:
        return False
    gate = plan_checkpoint_index(pipeline, state.BUILD)
    names = state.stage_names(pipeline, state.BUILD)
    stage = run.get("stage")
    return gate is not None and stage in names and names.index(stage) <= gate


def plan_pending_tasks() -> list[str]:
    """Every task whose plan approval is still owed. [] when the config has no plan
    step (answered before the run store is opened) and on any error."""
    try:
        pipeline = state.load_pipeline()
        if plan_checkpoint_index(pipeline) is None:
            return []
        conn = state.connect()
        try:
            runs = state.all_runs(conn)
        finally:
            conn.close()
        return [r["task"] for r in runs if plan_pending(r, pipeline)]
    except Exception:
        return []


def plan_pending_task(branch: str, pending: list[str] | None = None) -> str:
    """The task `branch` belongs to when its plan approval is owed, else ''."""
    task = task_from_branch(branch)
    owed = plan_pending_tasks() if pending is None else pending
    return task if task and task in owed else ""


def plan_write_allowed(path: str) -> bool:
    """Whether a file may be written while a plan is unapproved: only under the
    project's .agentry/ (plans, task files, specs) and the harness plan scratch
    ~/.claude/plans/. `.claude/`, `plugin/` and docs/ are NOT on the list - in
    this repository the code itself lives under plugin/tools."""
    if is_unc(path):
        return False
    try:
        p = Path(path)
        if not p.is_absolute():
            p = state.ROOT / p
        p = p.resolve()
        try:
            rel = p.relative_to(state.ROOT.resolve()).as_posix().lower()
        except ValueError:
            home_plans = (Path.home() / ".claude" / "plans").resolve()
            return p == home_plans or home_plans in p.parents
        return rel.startswith(PLAN_WRITE_PREFIX)
    except (OSError, ValueError):
        return True  # fail-open


def plan_blocked_task(path: str = "", command: str = "", cwd: str = "") -> str:
    """The task whose unapproved plan forbids a write on the checked-out branch,
    else ''. A file edit is placed by the repository holding the file (its nearest
    existing parent), a shell command by the usual cwd / -C / cd resolution."""
    try:
        pending = plan_pending_tasks()
        if not pending:
            return ""
        if path:
            if not is_unc(path):  # a network path is never probed (see UNC_RE): the caller's cwd stands
                here = Path(path) if Path(path).is_absolute() else state.ROOT / path
                while not here.is_dir() and here != here.parent:
                    here = here.parent
                cwd = str(here)
        return plan_pending_task(current_branch(command, cwd), pending)
    except Exception:
        return ""


def plan_operands_allowed(segment: list, hit: str) -> bool:
    """Whether a path-operand command (`hit` is its name) writes only where the
    plan phase allows: it has at least one operand and every operand passes
    plan_write_allowed(). `rm` of the bare Windows device names `nul` / `NUL` in
    any case is always allowed, because the session start and end cleanup runs
    it. An operand the shell would expand (`$`, backtick) is not judged by its
    text, and a command with no operand (`xargs rm`) takes its paths from stdin."""
    if hit not in PLAN_PATH_COMMANDS:
        return False
    i = argv0_index(segment)
    operands = [t for t in segment[i + 1:] if not t.startswith("-")] if i is not None else []
    if not operands or any("$" in t or "`" in t for t in operands):
        return False
    if hit == "rm" and all(t.lower() == "nul" for t in operands):
        return True
    return all(plan_write_allowed(t) for t in operands)


def plan_mutating_command(command: str, _depth: int = 0) -> str:
    """A file-mutating simple command (rm, mv, cp, mkdir, ln, chmod, truncate,
    installers, and git commands that rewrite tracked files), nested shell
    bodies included, else ''. `tee` and `sed -i` are judged by the caller, which
    knows their targets. The command list is agent_gate's, imported lazily
    because agent_gate imports this module."""
    try:
        import agent_gate
    except Exception:
        return ""
    for segment in command_segments(command) or []:
        hit = agent_gate.mutating_command(segment)
        if hit and hit not in ("tee", "sed -i") and not plan_operands_allowed(segment, hit):
            return hit
    for sub, args in git_invocations(command):
        if sub in PLAN_GIT_WRITERS or (sub == "checkout" and "--" in args):
            return f"git {sub}"
        if sub == "stash" and args and args[0].lower() in PLAN_GIT_STASH_ARGS:
            return f"git stash {args[0].lower()}"
    if unscannable_depth(command, _depth):
        return DEPTH_EXCEEDED
    for body in nested_command_bodies(command):
        hit = plan_mutating_command(body, _depth + 1)
        if hit:
            return hit
    return ""


def plan_bash_write(command: str) -> str:
    """The fragment of a Bash command that writes a file outside the plan-phase
    allowance, else ''. Answered before anything is parsed or imported when the
    config has no plan step: nothing is pending then (plan_pending_tasks)."""
    try:
        if plan_checkpoint_index(state.load_pipeline()) is None:
            return ""
    except Exception:
        return ""  # fail-open, like plan_pending_tasks
    for frag in redirect_write_fragments(command):
        if frag == DEPTH_EXCEEDED or not plan_write_allowed(redirect_target(frag).strip("'\"")):
            return frag
    m = ORCH_TEE_RE.search(command)
    if m and not plan_write_allowed(m.group("t")):
        return m.group(0)
    if ORCH_SED_RE.search(command):
        return "sed -i"
    if ORCH_PATCH_RE.search(command):
        return "patch / git apply"
    return plan_mutating_command(command)


def plan_deny(task: str, what: str) -> int:
    return deny(f"{task} is at its plan step and the User has not approved the plan, so nothing "
                f"outside .agentry/ may be written yet ({what}). Write the plan to "
                f".agentry/plans/<date>-<slug>-{task}.md, run advance.py, and wait for the "
                f"approval (approve.py --task {task} --gate plan). Rejecting the plan costs "
                f"nothing but the plan.", human=human_notice("plan", task=task))


TOO_COMPLEX_MSG = (
    "This command is too complex to check: it nests more shells, command substitutions "
    "and quotes than the gate scans (a budget of {budget} characters of work). The gate "
    "cannot tell what it runs, so it refuses rather than guessing. Split it into simpler "
    "commands, or write the script to a file with Write/Edit and run that.")


def unc_deny(command: str, cwd: str) -> int:
    """deny() for a git command that names a network path, allow() otherwise."""
    unc = unc_operand(command, cwd)
    if not unc:
        return allow()
    return deny(
        f"This git command names a network path ({unc}). The gate never contacts a "
        f"host the command names - that can stall the hook past its timeout, and a "
        f"timeout is an allow - so it refuses rather than look. Run the command in "
        f"a local clone instead.")


def judge_git(command: str, cwd: str, orch: bool, placed: bool = False) -> int:
    """The verdict on the git calls of ONE command text run in `cwd`: a network path, a
    push target, a merge onto the trunk, and the run approvals of every commit and push.
    `placed` says `command` is one call and `cwd` is where it runs (judge_git_per_call).
    handle_bash() sets up the push time budget and answers for its expiry."""
    is_commit = git_invokes(command, "commit")
    is_push = git_invokes(command, "push")
    is_merge = bool(merge_invocations(command) or pull_invocations(command))
    verdict = unc_deny(command, cwd)
    if verdict != 0:
        return verdict

    pipeline = state.load_pipeline()
    main_branch = str(pipeline.get("main_branch", "main"))
    if main_branch.startswith("{{"):
        main_branch = "main"

    spend_trunk_push = False
    # Checked before current_branch() - a repo with no commits has an
    # unborn HEAD, which makes `git rev-parse --abbrev-ref HEAD` fail there and
    # would otherwise fall through repo_candidates() to an unrelated repo.
    if is_commit and repo_bootstrap(command, cwd, main_branch):
        return allow()
    branch = current_branch(command, cwd)
    local = local_branches(command, cwd) if is_push else None
    if is_push:
        verdict, spend_trunk_push = check_push_target(command, branch, local, cwd, orch)
        if verdict != 0:
            return verdict

    def finish() -> int:
        """Allow, spending the trunk-push approval if this push earned it. Every
        deny between here and the end leaves the marker for the push the User
        actually approved."""
        # Spent BEFORE the allow, and a spend that fails is a deny: allowing on a
        # marker that could not be taken out of the way would leave the one-shot
        # approval standing for the next push.
        if spend_trunk_push and not consume_trunk_push_marker():
            return deny(
                f"The trunk-push approval ({trunk_push_marker_path().name}) could not be "
                f"spent, so this push is refused: it was already spent by another push, or "
                f"the state directory is not writable. Ask the User to record a new "
                f"approval (approve.py --trunk-push) once the cause is fixed.")
        return allow()

    # A merge onto a protected branch commits there, which is exactly what the
    # trunk rule refuses - unless solo mode allows it for an approved task. A
    # merge while HEAD is a work branch (pulling main into a feature branch) is
    # untouched, as is a merge the gate cannot place (branch unreadable).
    if is_merge and branch in push_protected_branches():
        verdict = check_trunk_merge(command, branch, cwd)
        if verdict != 0:
            return verdict

    # A commit is judged by the checked-out branch; a push by the refs it pushes.
    # A merge-only command needs no run row: check_trunk_merge above is the
    # whole check.
    head_task = task_from_branch(branch)
    planning = False
    if is_commit and not head_task:
        if not planning_only_commit(command, cwd):
            return deny("Not on a feature branch (no task-XXXX). Create the task branch first "
                        "per .claude/rules/git-workflow.md.")
        # The exemption is for the commit only. A push chained to it still goes
        # through the checks below and still spends the trunk marker.
        planning = True
    # A commit is judged as the task its message tags, the branch's
    # task only when it carries no tag. A tag naming another task is a request to
    # borrow that task's approval, so it is checked below.
    commit_ts = ([t for t in commit_tasks(command, branch, cwd) if t]
                 if is_commit and not planning else [])
    push_tasks = pushed_tasks(command, branch, local) if is_push else []
    if push_tasks is None:
        return deny(
            "This push sends a ref that names no task (a sha, HEAD~n or an untracked "
            "branch) to a protected branch, so there is no task approval to check it "
            "against. Push the task branch by name, merge it first, or publish the "
            "trunk itself: git push origin main.")
    borrowed = []
    for task in dict.fromkeys([t for t in [*commit_ts, *push_tasks] if t]):
        tagged_elsewhere = task in commit_ts and task != head_task
        # The commit and push checks fail CLOSED, following check_merge_source()
        # rather than inventing a second style for the same question. Both failure
        # modes below were silent exit 0 before, and a lane mismatch (the session
        # that registered the task is not the session committing it) reaches the
        # second one as an ordinary, expected event - not an exotic one.
        try:
            conn = state.connect()
            try:
                run = state.get_run(conn, task)
            finally:
                conn.close()
        except Exception:
            return deny(
                f"The pipeline run state ({state.DB_PATH}) could not be read, so the "
                f"checkpoint approval for {task} cannot be verified. This path fails "
                f"closed on purpose. Check PIPELINE_LANE"
                f"{f'={state.LANE!r}' if state.LANE else ' (unset)'} and that the state "
                f"directory is writable.")
        if tagged_elsewhere:
            # The tag must not let a commit pick another task's approval. The
            # branch and the tag disagree, so say so, and accept the tag only for a
            # task that is registered, unfinished, and declares (`branch:` in its
            # frontmatter, frozen into the run row at registration - the field
            # merge detection already resolves) that it rides on THIS branch.
            clash = (f"This commit is tagged [{task}] but the checked-out branch "
                     f"'{branch}' belongs to {head_task}.")
            if run is None:
                return deny(f"{clash} {task} has no run row in {state.DB_PATH}, so there is no "
                            f"approval to judge the commit by. Tag the commit with {head_task}, "
                            f"or register {task} first.")
            if run["stage"] == "done":
                return deny(f"{clash} {task} is already done, so it cannot approve a new "
                            f"commit. Tag it with {head_task}.")
            if state.task_branch(task) != branch:
                return deny(f"{clash} {task} did not declare, when it was registered, that it "
                            f"rides on '{branch}', so its approval cannot cover work on this "
                            f"branch. Tag the commit {head_task}, which owns this branch. If "
                            f"{task} really shares it, ask the orchestrator: the declaration "
                            f"('branch:' in the task file) is frozen into the run row at "
                            f"registration, so editing the file now changes nothing and only "
                            f"the User can have the task registered again with it.")
            borrowed.append(f"{task} (branch is {head_task}'s)")
        if run is None:
            return deny(
                f"{task} has no row in the run store ({state.DB_PATH}), so the "
                f"checkpoint approval cannot be verified and the gate refuses rather "
                f"than assuming approval. Either register the task - python "
                f"\"$AGENTRY_ROOT/tools/pipeline/advance.py\" --task {task} --type <type> - or, if "
                f"it IS registered, this session is in the wrong lane: PIPELINE_LANE"
                f"{f'={state.LANE!r}' if state.LANE else ' is unset'} selects the store "
                f"above, and a lane holds its own runs.")
        if task in commit_ts and not run["commit_approved"]:
            via = (f" (the commit is tagged [{task}]; the branch '{branch}' belongs to "
                   f"{head_task})" if tagged_elsewhere else "")
            return deny(f"Commit for {task} is not approved yet{via}. Surface the diff and wait "
                        f"for User approval, then: python \"$AGENTRY_ROOT/tools/pipeline/approve.py\" "
                        f"--task {task} --gate commit.",
                        human=human_notice("commit", task=task))
        if task in commit_ts and run.get("worktree"):
            bound = check_commit_binding(task, run, command, cwd, placed)
            if bound != 0:
                return bound
        if task in push_tasks and push_needs_approval() and not run["push_approved"]:
            return deny(f"Push for {task} is not approved yet. Wait for User approval, then: "
                        f"python \"$AGENTRY_ROOT/tools/pipeline/approve.py\" --task {task} --gate push.",
                        human=human_notice("push", task=task))
    for note in borrowed:
        print(f"commit gate: judged as {note} by its [task-NNNN] tag, not by the branch name.",
              file=sys.stderr)
    return finish()


def handle_bash(command: str, cwd: str = "", orch: bool = False) -> int:
    # Before anything that scans: a 300-character command can outlast the hook
    # timeout, and a hook that times out is an allow.
    if too_complex(command):
        return deny(TOO_COMPLEX_MSG.format(budget=SCAN_BUDGET))
    if orch and persistent_level() and level_locked(command, cwd):
        return deny(level_locked_msg())
    # A command that mentions git runs under the push time budget from its first git
    # call: the branch-base check, the bootstrap check, the staged-files read and the
    # push checks all draw on it, so none of them can outlast the hook timeout, which is
    # an allow. The test is the git word alone: a subcommand spelled `pu""sh` or hidden
    # behind an alias would slip past any word list, and the cost of over-arming is only
    # that a slow git call denies where it would have waited.
    if MENTIONS_GIT_RE.search(command):
        start_push_budget()
    try:
        low = " ".join(command.lower().split())

        # Parse failure gates, but it must say WHY: falling through to the
        # commit/push block would deny an unparseable heredoc with "Commit for task-XXXX
        # is not approved yet", which names the wrong cause entirely.
        if git_unparseable(command):
            return deny(UNPARSEABLE_GIT_MSG)

        for check in (
            check_branch_creation(command, cwd),      # 4 (naming) + C (base)
            check_destructive_and_repl(command, low),  # A + B + G
            check_bare_nul(command),                    # NUL is a real file
            check_piped_test_suite(command),            # H
            check_commit_attribution(command),         # D
            orch_check_bash(command, cwd) if orch else allow(),  # orchestrator profile
        ):
            if check != 0:
                return check

        # A write while the plan is unapproved. Text first (cheap), run store second.
        written = plan_bash_write(command)
        if written:
            blocked = plan_blocked_task(command=command, cwd=cwd)
            if blocked:
                return plan_deny(blocked, written)

        if worktrees_on():
            frozen = trunk_bash_write(command, cwd, strict=not orch)
            if frozen:
                return trunk_freeze_deny(frozen)

        is_commit = git_invokes(command, "commit")
        is_push = git_invokes(command, "push")
        # Not git_invokes(command, "merge"): its substring safety net would match
        # `git merge-base --is-ancestor main HEAD`, the read-only base check every
        # task runs. Argv resolution tells the two subcommand tokens apart.
        # A pull merges too, and carries no `merge` token: without it here a
        # `git pull . <branch>` on the trunk never reaches check_trunk_merge().
        is_merge = bool(merge_invocations(command) or pull_invocations(command))
        if not (is_commit or is_push or is_merge):
            # A merge or pull inside a nested body (`bash -c`, eval, a substitution) was never
            # gated; while worktrees are in play it is judged call by call like any other.
            if not (git_invokes(command, "merge", "pull") and worktrees_active()):
                return allow()

        verdict = unc_deny(command, cwd)
        if verdict != 0:
            return verdict

        if worktrees_active():
            verdict = judge_git_per_call(command, cwd, orch)
            if verdict is not None:
                return verdict
        return judge_git(command, cwd, orch)
    except PushBudgetExpired:
        return deny(
            f"The git checks for this command (branch, refs, leak guard) did not finish "
            f"within their {PUSH_BUDGET:g}s time budget. A hook that times out is an "
            f"allow, so the gate refuses instead. Retry; if it keeps happening, run "
            f"python \"$AGENTRY_ROOT/tools/pipeline/leak_guard.py\" --ref=<branch> by hand to see "
            f"which git call is slow.")
    finally:
        end_push_budget()


LIVE_HARNESS_MSG = ("{who}: '{path}' is the live harness (gate code, hook wiring, an agent "
                    "definition, a rule, skill or command under the project root's .claude/, "
                    "its .mcp.json, or the inside of a .git directory). A subagent that could "
                    "write it could switch the gates off for the next call. Change the "
                    "checkout under src/ and let the orchestrator deploy it, or report "
                    "the change you need to the orchestrator.")


def handle_edit(file_path: str, content: str = "", orch: bool = False, cwd: str = "") -> int:
    if not file_path:
        return allow()

    if not orch and is_live_harness(file_path, cwd):
        return deny(LIVE_HARNESS_MSG.format(who="Subagent", path=file_path))

    if orch and persistent_level() and level_state_write(file_path, cwd):
        return deny(level_locked_msg())

    if under_home_claude(file_path):  # H
        return deny("Project files must not be written under the runtime home ~/.claude/. "
                    "Keep everything inside the project (its own .claude/, .agentry/, docs/, "
                    "src, ...).")

    if content and has_forbidden_dash(content):  # F
        return deny("Content contains an em dash or en dash (U+2014 / U+2013). Use a plain "
                    "hyphen '-' everywhere - code, comments, docs, strings. (global rule)")

    if orch:
        code = orch_check_edit(file_path, cwd)
        if code != 0:
            return code

    if not plan_write_allowed(file_path):
        blocked = plan_blocked_task(path=file_path)
        if blocked:
            return plan_deny(blocked, file_path)

    if worktrees_on() and in_trunk_checkout(file_path, cwd, strict=not orch):
        return trunk_freeze_deny(file_path)

    if is_bookkeeping(file_path):
        return allow()
    try:
        conn = state.connect()
        try:
            review = active_review_run(conn, file_path, cwd)
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        # An unreadable run store opens this check, as it always has (the plan gate
        # does the same). Said here so the subagent fail-closed handler in evaluate()
        # does not turn a damaged store into a deny for every code edit.
        review = None
    if review:
        return deny(f"{review['task']} is in the read-only '{review['stage']}' stage - code edits "
                    f"are blocked. To change code, send it back: python "
                    f"\"$AGENTRY_ROOT/tools/pipeline/approve.py\" --task {review['task']} --reject "
                    f"--reason \"<why>\"")
    return allow()


def read_payload() -> dict:
    """The hook payload from stdin, decoded as UTF-8 explicitly.

    sys.stdin's own encoding follows the host locale - cp1252 on Windows, where
    byte 0x97 decodes to U+2014 and 0x96 to U+2013. Non-ASCII content (Cyrillic, for
    one) would therefore arrive carrying em dashes it never
    contained, and the dash gate would refuse the edit. Reading the raw bytes fixes
    the DECODE; the dash rule itself stays exactly as strict.

    The text fallback covers a stdin with no binary buffer (test doubles, some
    embedded runtimes) - it is the same JSON, not a bypass."""
    return json.loads(state.paths.read_stdin_text())


# The hook's own timeout is 20 s in settings.json and a hook that times out is an
# allow. This watchdog answers first: a subagent call, and a command that runs git
# push / commit / merge / pull, that is still being judged after WATCHDOG_SECONDS
# is denied from a timer thread, which no blocking filesystem or sqlite call in
# the main thread can hold up. Other orchestrator commands are not watched
# (the timeout allows), because a stall there must not brick the orchestrator.
# 14 s leaves 6 s of the 20 s for the interpreter to start before the timer is even armed.
WATCHDOG_SECONDS = 14.0
WATCHDOG_MSG = ("The pretool gate did not finish checking this call within {seconds:g}s. A "
                "hook that times out is an allow, so the call is refused instead. Retry; "
                "if it keeps happening a filesystem or git call is stalling - report it to "
                "the orchestrator.")
_watchdog_lock = threading.Lock()
_watchdog_done = False


def watchdog_deny_and_exit(reason: str) -> None:
    """Write a PreToolUse deny and end the process with status 2. Both gates' watchdogs use
    it. os.write skips the stream locks the main thread may be holding, and os._exit skips
    its cleanup, so nothing the stalled thread owns can hold the verdict back."""
    try:
        verdict = json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": reason}})
        os.write(1, (verdict + "\n").encode("utf-8"))
        os.write(2, (reason + "\n").encode("utf-8"))
    finally:
        os._exit(2)


def _watchdog_fire() -> None:
    with _watchdog_lock:
        if _watchdog_done:
            return
        watchdog_deny_and_exit(WATCHDOG_MSG.format(seconds=WATCHDOG_SECONDS))


def start_watchdog_timer(callback, reason: str, seconds: float) -> threading.Timer:
    """Start a daemon timer for a gate's watchdog. If the thread cannot be started the gate
    would run unguarded, so the call is denied on the spot instead."""
    timer = threading.Timer(seconds, callback)
    timer.daemon = True
    try:
        timer.start()
    except Exception:  # RuntimeError: can't start new thread
        watchdog_deny_and_exit(reason)
    return timer


def arm_watchdog(tool: str, ti: dict, is_subagent: bool) -> threading.Timer | None:
    """Start the watchdog timer for a call that needs one, else None."""
    global _watchdog_done
    if not is_subagent:
        command = str(ti.get("command", "")) if tool == "Bash" else ""
        if not MENTIONS_GIT_RE.search(command):
            return None
    with _watchdog_lock:
        _watchdog_done = False
    return start_watchdog_timer(_watchdog_fire, WATCHDOG_MSG.format(seconds=WATCHDOG_SECONDS),
                                WATCHDOG_SECONDS)


def disarm_watchdog(timer: threading.Timer | None) -> None:
    """Stop the timer. Taking the lock waits out a callback that already started,
    and that callback ends the process, so a verdict is never written twice."""
    global _watchdog_done
    if timer is None:
        return
    with _watchdog_lock:
        _watchdog_done = True
    timer.cancel()


# The question card. At the `persistent` level nobody is there to answer it, so the main
# thread is refused the card and told what to do in its place (approvals.py, `persistent`).
ASK_TOOL = "AskUserQuestion"
PERSISTENT_ASK_MSG = (
    "Persistent mode: nobody is here to answer, so do not ask. Take the option you "
    "recommend and record it: python \"$AGENTRY_ROOT/tools/pipeline/approve.py\" --decide "
    "--task task-NNNN --question \"<question>\" --option \"<A>\" --option \"<B>\" "
    "--chosen \"<A>\" --why \"<reason>\". If the choice needs the User (plan approval, "
    "push, abandon, deletion, resuming a pause), park the task and take the next ready one.")


def persistent_level() -> bool:
    """True at the `persistent` approvals level; any failure to read it is False."""
    try:
        import approvals
        return approvals.persistent()
    except Exception:
        return False


# At the `persistent` level the approvals level binds the main thread, so the main thread
# cannot lower it. The lock judges where a path RESOLVES, not how it is spelled: any write
# into .agentry/state/ is refused (the scripts - approve.py, advance.py, the memory tools -
# do their state work as processes, not as shell writes), whether it comes from a redirect,
# a writer, a Write or an Edit, and whatever `cd`, `..`, `./`, a doubled slash or a stream
# suffix stands in front of the name. The one carve-out is state/evidence/: the UI
# evidence the test gate reads is written there by the orchestrator, and it cannot lower
# the level. Reading the level (`approvals.py --show`) stays allowed. The User changes it
# outside the harness's tool calls, from their own terminal.
#
# Code an interpreter runs is only a net. It reads the inline code an interpreter is handed
# (`-c`, `-e`, `-E`, `-r`, `--eval`, or a heredoc body on a stdin-reading one) and refuses it
# when that code names the approvals module or file next to a writing call. Text that only
# mentions the names, in an argument of a script or in a message, is not code and is not read;
# neither is code that arrives on a pipe or from a script file (rules/orchestration.md,
# NOT COVERED). A perl in-place edit (`-i`) writes the files it is given, so those are judged
# as state writes.
INLINE_LEVEL_WRITE_RE = re.compile(
    r"(?:write|replace|rename|copy|move|dump|append|link|truncate|put_contents|fputs|run_path"
    r"|run_module)\w{0,40}\s*\(|\b(?:main|cp|mv)\w{0,8}\s*\("
    r"|open\s*\(.{0,200}?['\"][rbt]{0,2}(?:[wax>]|\+)[bt+>]{0,2}['\"]", re.IGNORECASE | re.DOTALL)
APPROVALS_WORD_RE = re.compile(r"\bapprovals\b", re.IGNORECASE)
LEVEL_LOCKED_MSG = (
    "Persistent mode: the approvals level binds you, so you cannot change it (approvals.py "
    "with a level, or any write into .agentry/state/ or to .agentry/pipeline.json). Park what "
    "needs the User and carry on. The User switches the level from their own terminal, not "
    "from a tool call: ! {command}")
LEVEL_LOCKED_FALLBACK_COMMAND = 'python "<path of approvals.py>" auto'


def level_locked_msg() -> str:
    """The deny text. Building it must never turn a deny into a crash, so a failure to
    name the script falls back to a placeholder path."""
    try:
        import approvals
        command = approvals.user_command("auto")
    except Exception:
        command = LEVEL_LOCKED_FALLBACK_COMMAND
    return LEVEL_LOCKED_MSG.format(command=command)


def in_evidence_dir(path: str, cwd: str = "", directory: bool = False) -> bool:
    """True when every real location of `path` lies inside .agentry/state/evidence/ (or is
    that directory, for a path named as a destination). The evidence directory must itself
    sit where it says: a junction from evidence/ onto state/ widens nothing."""
    state_dir = normalize(os.path.realpath(state.STATE_DIR))
    evidence = state_dir + "/evidence"
    if normalize(os.path.realpath(state.STATE_DIR / "evidence")) != evidence:
        return False
    real = [normalize(form) for form in path_forms(path, cwd)[1:]]
    return bool(real) and all(form.startswith(evidence + "/") or (directory and form == evidence)
                              for form in real)


def hardlinked_state_file(path: str, cwd: str = "") -> bool:
    """True when `path` is an existing file with more than one name that is the same file as
    one in the state directory: a hard link to the level file made earlier (`cp -l`, `ln`)
    is another way to write it, and realpath does not follow a hard link."""
    try:
        import approvals
        state_files = [approvals.APPROVALS_PATH, state.PIPELINE_PATH] + [
            entry.path for entry in os.scandir(state.STATE_DIR) if entry.is_file()]
        for form in path_forms(path, cwd)[1:]:
            if os.path.isfile(form) and os.stat(form).st_nlink > 1 and any(
                    os.path.samefile(form, known) for known in state_files if os.path.exists(known)):
                return True
    except (OSError, ValueError):
        return False
    return False


def level_state_write(path: str, cwd: str = "", directory: bool = False) -> bool:
    """True when a write to `path`, judged from `cwd`, lands under .agentry/state/ (or on
    pipeline.json, which the state test covers) outside state/evidence/, or on a hard link
    to a file there. `directory` marks a destination the writer may name as a directory."""
    import agent_gate
    if agent_gate.is_protected_state(path, cwd):
        return not in_evidence_dir(path, cwd, directory) or hardlinked_state_file(path, cwd)
    return hardlinked_state_file(path, cwd)


def sets_level(command: str, _depth: int = 0) -> bool:
    """True when `command` runs approvals.py with anything but no argument or `--show`,
    in any segment or nested shell body. Fail-closed on text that cannot be tokenised.
    The segment walk is agent_gate's; the import is lazy because agent_gate imports
    this module."""
    import agent_gate
    segments = command_segments(command)
    if segments is None:
        return True
    for seg in segments:
        call = agent_gate.state_setter_call(seg)
        if call and call[0] == "approvals.py" and agent_gate.is_setting_call(*call):
            return True
    if agent_gate.piped_setter(command, segments) == "approvals.py":
        return True
    if unscannable_depth(command, _depth):
        return True
    return any(sets_level(body, _depth + 1) for body in nested_command_bodies(command))


# The short options that hand an interpreter its code, by the start of its name. `-r` is
# php's code and ruby's library; reading the library name as code costs nothing.
INLINE_CODE_OPTIONS = {"py": "c", "node": "ep", "ruby": "er", "perl": "eE", "php": "r"}
INLINE_CODE_LONG = ("--eval", "--print")
SCRIPT_FILE_RE = re.compile(r"\.(?:py|js|mjs|cjs|rb|pl|php)$", re.IGNORECASE)
# `python -m MODULE` runs a module, except these, whose operands are code or a program to run.
CODE_MODULES = ("timeit", "cProfile", "profile", "pdb")


def inline_code(segment: list, j: int) -> tuple:
    """(code, argv, files, stdin) for the interpreter at segment[j]: the texts it is handed as
    inline code, every other word behind it (the program's arguments, option values), the
    operands a perl in-place edit (`-i`) rewrites, and whether it reads its program from
    stdin (no inline code, script file or module). A here-string is code on stdin.

    The scan covers the whole segment: a script file or a module that runs only means the
    program does not come from stdin, and a word that is no option is the value of one
    (`node -r ./x.js -e ...`, `perl -I lib -e ...`)."""
    name = re.split(r"[\\/]", segment[j])[-1].lower()
    stem = next((k for k in INLINE_CODE_OPTIONS if name.startswith(k)), "")
    letters = INLINE_CODE_OPTIONS.get(stem, "")
    code, argv, files, here = [], [], [], []
    in_place = script = False
    n = j + 1
    while n < len(segment):
        tok, n = segment[n], n + 1
        if tok.startswith("<<<"):
            here.append(tok[3:] or "".join(segment[n:n + 1]))
            n += 0 if tok[3:] else 1
        elif REDIR_TOKEN_RE.match(tok):
            n += 1 if REDIR_BARE_RE.match(tok) else 0
        elif tok.startswith("--"):
            option, eq, value = tok.partition("=")
            if option in INLINE_CODE_LONG and stem == "node":
                code.append(value if eq else "".join(segment[n:n + 1]))
                n += 0 if eq else 1
            else:
                argv.append(tok)
        elif tok.startswith("-") and len(tok) > 1:
            for k, c in enumerate(tok[1:], 1):
                glued = tok[k + 1:]
                if c in letters:
                    # node takes the next word as its code: the tail of `-pe` is the `e`
                    glued = "" if stem == "node" else glued
                    code.append(glued or "".join(segment[n:n + 1]))
                    n += 0 if glued else 1
                    break
                if stem == "perl" and c in "MmIdDVxCF":
                    break  # the rest of the cluster is the option's value, not more options
                if stem == "perl" and c == "i":
                    in_place = True
                    break
                if stem == "py" and c in "XW":
                    n += 0 if glued else 1
                    break
                if stem == "py" and c == "m":
                    module = glued or "".join(segment[n:n + 1])
                    n += 0 if glued else 1
                    if module in CODE_MODULES:
                        code.extend(segment[n:])
                        n = len(segment)
                    else:
                        script = True
                    break
        elif tok == "-":
            continue
        elif in_place:
            files.append(tok)
        elif SCRIPT_FILE_RE.search(tok) and not code:
            script = True
        else:
            argv.append(tok)
    stdin = not code and not script and not in_place
    return code + here if stdin else code, argv, files, stdin


def inline_level_write(command: str, cwd: str = "", _depth: int = 0) -> bool:
    """True when a segment that runs an interpreter hands it inline code that names a
    writing call, with the approvals module or file named in that code or among the
    arguments around it (`python -c "open(sys.argv[1], 'w')" .agentry/state/approvals`,
    `P=.agentry/state/approvals python -c "open(os.environ['P'], 'w')"`),
    or has perl rewrite a state file in place, in `command` or any nested shell body."""
    segments = command_segments(command)
    bodies = None
    for seg in segments or []:
        for j in sorted({j for j, name in exec_tokens(seg) if j >= 0 and INTERPRETER_RE.match(name)}):
            code, argv, files, stdin = inline_code(seg, j)
            if stdin:
                if bodies is None:
                    bodies = [body for _, body in split_heredocs(command, any_shell=True)[1]]
                code = code + bodies
            if (INLINE_LEVEL_WRITE_RE.search("\n".join(code))
                    and APPROVALS_WORD_RE.search("\n".join(code + argv + seg[:j]))):
                return True
            if any(APPROVALS_WORD_RE.search(tok) or level_state_write(tok, cwd) for tok in files):
                return True
    return _depth < MAX_SHELL_DEPTH and any(
        inline_level_write(body, cwd, _depth + 1) for body in nested_command_bodies(command))


HIDDEN_CD_WORDS = ("eval", "source", ".", "builtin")


def hides_directory_change(command: str, _depth: int = 0) -> bool:
    """True when a segment of `command` or of a nested body runs `eval`, `source`, `.` or
    `builtin`: the directory walk follows `cd`, `pushd` and `popd` only, so a `cd` inside
    one of these moves the later commands where the text does not show."""
    for seg in command_segments(command) or []:
        i = argv0_index(seg)
        if i is not None and seg[i] in HIDDEN_CD_WORDS:
            return True
    return _depth < MAX_SHELL_DEPTH and any(
        hides_directory_change(body, _depth + 1) for body in nested_command_bodies(command))


def operand_locked(tok: str, dirs, directory: bool, cwd: str) -> bool:
    """One write operand against the level lock. A write no text places (`dirs` None) is
    locked, and so is a relative operand behind a directory the walk lost (a None entry); an
    absolute one is judged where it stands."""
    import agent_gate
    if dirs is None:
        return True
    for d in dirs:
        if d is None:
            if not os.path.isabs(msys_to_win(strip_streams(tok.strip().strip("'\"")))):
                return True
            d = cwd
        if agent_gate.protected_operand(
                tok, [d], lambda path, base: level_state_write(path, base, directory),
                deny_capped=True):
            return True
    return False


def writes_state_tree(command: str, cwd: str = "") -> bool:
    """True when a shell command writes into .agentry/state/ (a redirect or a writer, each
    operand judged from every directory the walker places it in) or hands inline
    interpreter code a write call on the approvals module. A command that writes and also
    runs `eval`, `source`, `.` or `builtin` is locked: it may have changed directory out of
    the walker's sight. Fails open on a reader error, like the rest of the main thread's
    shell checks, except that a glob that outlasts its deadline is locked."""
    if inline_level_write(command, cwd):
        return True
    import agent_gate
    try:
        operands = list(agent_gate.orch_write_operands(command, cwd))
        if operands and hides_directory_change(command):
            return True
        return any(operand_locked(tok, dirs, isinstance(tok, agent_gate.Dir), cwd)
                   for tok, dirs, *_ in operands)
    except agent_gate.GlobDeadline:
        return True
    except Exception:
        return False


def level_locked(command: str, cwd: str = "") -> bool:
    return sets_level(command) or writes_state_tree(command, cwd)


def main() -> int:
    del PENDING_HUMAN[:]
    code = evaluate()
    if code == 2:
        emit_human()
    return code


def evaluate() -> int:
    if "agent_gate" in sys.modules:
        sys.modules["agent_gate"].reset_glob_budget()
    try:
        payload = read_payload()
    except (ValueError, OSError, UnicodeDecodeError):
        return allow()
    is_subagent = False
    try:
        tool = payload.get("tool_name", "")
        ti = payload.get("tool_input", {}) or {}
        # Subagent detection: settings-level hooks also fire inside subagents,
        # but the orchestrator profile must only bind the MAIN thread (subagents
        # carry their own frontmatter hooks -> agent_gate.py). Two signals:
        #   1. explicit agent identity keys in the payload (newer harnesses);
        #   2. the transcript path - subagent transcripts live under a
        #      .../subagents/ directory as agent-<id>.jsonl.
        is_subagent = any(str(payload.get(k) or "").strip()
                          for k in ("agent_type", "subagent_type", "agent_name", "agent_id"))
        tp = str(payload.get("transcript_path") or "").replace("\\", "/").lower()
        if "/subagents/" in tp or tp.rsplit("/", 1)[-1].startswith("agent-"):
            is_subagent = True
        orch = not is_subagent
        watchdog = arm_watchdog(tool, ti, is_subagent)
        try:
            if tool == "Bash":
                return handle_bash(str(ti.get("command", "")), str(payload.get("cwd", "")),
                                   orch=orch)
            if tool in EDIT_TOOLS:
                path, content = edit_target(tool, ti)
                return handle_edit(path, content, orch=orch, cwd=str(payload.get("cwd", "")))
            if tool == ASK_TOOL and orch and persistent_level():
                return deny(PERSISTENT_ASK_MSG)
            return allow()
        finally:
            disarm_watchdog(watchdog)
    except Exception as exc:
        # An exception in an early check skips every check behind it, so what the
        # gate does with it IS the policy. A subagent call denies: it is the
        # untrusted caller, and failing open here would hand it whatever the broken
        # step would have refused. The MAIN thread stays
        # fail-open on purpose: a bug in this file must not brick the orchestrator,
        # the only caller that can repair it.
        if is_subagent:
            return deny(f"The pretool gate failed while checking this subagent call "
                        f"({type(exc).__name__}), so the call is refused rather than "
                        f"allowed unchecked. Report it to the orchestrator.")
        return allow()


if __name__ == "__main__":
    raise SystemExit(main())
