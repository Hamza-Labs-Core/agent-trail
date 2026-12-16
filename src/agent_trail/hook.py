"""Session and tool hooks for coding agents: guard against forgetting to read the trail before
editing, inject a bounded lesson digest at session start, and remind when a merged pull
request has no event.

    trail hook --agent claude       Claude Code (the plugin's hooks/hooks.json): PreToolUse,
                                    PostToolUse, Stop, PreCompact, SessionStart, SessionEnd.
    trail hook --agent codex        Codex (.codex/hooks.json): PreToolUse, PostToolUse, Stop,
                                    SessionStart, SessionEnd.
    trail hook --agent cursor       Cursor (.cursor/hooks.json): preToolUse,
                                    beforeShellExecution, afterShellExecution, stop,
                                    sessionStart, sessionEnd.
    trail hook --agent gemini       Gemini CLI (.gemini/settings.json): SessionStart,
                                    BeforeTool, AfterTool, SessionEnd.
    trail hook --agent antigravity  Antigravity (.agents/hooks.json): SessionStart,
                                    PreToolUse, PostToolUse, Stop.

This enforcement is a guard against honest mistakes (forgetting to check the trail), not a
security boundary against evasion. Recall is credited ONLY after a completed, successful
topical `trail recall "<words>"` (a successful topical search with zero matches counts;
overview-only `trail recall` / `trail recall ""`, failed, or cancelled recalls do not), and
ONLY to the repository that the recall actually read. Before recall, shell commands follow a
simple conservative read-only allowlist (plus test runners). If tracking state cannot be
written or no session id is provided, enforcement fails open and emits a one-time notice.

It does nothing in a repository with no .trail.toml (Cursor permission hooks still emit an
explicit `{"permission": "allow"}` so Cursor never treats an empty response as a block). It
never fails the session: any error exits 0, every git call has a timeout, and every
invocation runs under an overall deadline (hooks.timeout, default 5 s).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sys
import time
from pathlib import Path
from typing import Any

from . import config as config_mod
from . import recall
from . import remind as R
from .config import Config

AGENTS = ("claude", "codex", "cursor", "gemini", "antigravity")
JSON_AGENTS = {"cursor", "gemini", "antigravity"}
_CURSOR_PERM_EVENTS = {"preToolUse", "beforeShellExecution"}

DENY_REASON = (
    'Trail: run `trail recall "<words about your task>"` before changing files or running write commands in this repository.'
)

# Tool names per provider.
_CLAUDE_WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
_CLAUDE_SHELL_TOOLS = {"Bash", "PowerShell"}
_CODEX_WRITE_TOOLS = {"apply_patch", "ApplyPatch", "Edit", "Write", "MultiEdit", "NotebookEdit", "write_file", "edit_file"}
_CODEX_SHELL_TOOLS = {"Bash", "bash", "shell", "Shell", "exec_command", "ExecCommand"}
_CURSOR_WRITE_TOOLS = {"Write", "Edit", "StrReplace", "Delete", "MultiEdit", "NotebookEdit", "WriteFile", "EditFile"}
_CURSOR_SHELL_TOOLS = {"Shell", "Bash", "shell", "bash"}
_GEMINI_WRITE_TOOLS = {"write_file", "replace"}
_GEMINI_SHELL_TOOLS = {"run_shell_command"}
_ANTIGRAVITY_WRITE_TOOLS = {
    "write_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
}
_ANTIGRAVITY_SHELL_TOOLS = {"run_command"}

# Recall output line emitted by `trail recall` for a completed topical query (matches OR 0 matches).
_RECALL_OUTPUT_RE = re.compile(r'trail recall: (?:\d+ of \d+ matching lessons for "|nothing in .+ matches ")')
_PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Update|Add|Delete) File:\s*(.+?)\s*$|^\*\*\* Move to:\s*(.+?)\s*$", re.M)

# ---- Simple conservative read-only shell allowlist (used before recall) ---------------

_SAFE_REDIRECT_RE = re.compile(r"(?:\d*>>?&(?:\d+|-)|(?:\d*)?>>?\s*/dev/null)")
_ANY_REDIRECT_RE = re.compile(r"(?:>>?|&>|&>>|\|>|<>|<<)")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")

_READONLY_SIMPLE_CMDS = {
    "pwd",
    "true",
    "false",
    "echo",
    "printf",
    "which",
    "type",
    "uname",
    "whoami",
    "id",
    "hostname",
    "printenv",
    "ls",
    "ll",
    "dir",
    "stat",
    "file",
    "wc",
    "du",
    "df",
    "realpath",
    "readlink",
    "dirname",
    "basename",
    "cat",
    "head",
    "tail",
    "nl",
    "tac",
    "cut",
    "tr",
    "comm",
    "diff",
    "cmp",
    "strings",
    "shasum",
    "sha256sum",
    "md5",
    "md5sum",
    "cksum",
    "grep",
    "egrep",
    "fgrep",
    "ag",
    "ack",
    "jq",
    "locate",
}

_GIT_READONLY_SUBS = {
    "status",
    "log",
    "diff",
    "show",
    "rev-parse",
    "rev-list",
    "ls-files",
    "ls-tree",
    "cat-file",
    "grep",
    "blame",
    "describe",
    "shortlog",
    "merge-base",
    "name-rev",
    "for-each-ref",
    "show-ref",
    "check-ignore",
    "count-objects",
    "version",
    "help",
}

_TRAIL_READONLY_SUBS = {
    "recall",
    "check",
    "remind",
    "missing",
    "index",
    "skeleton",
    "unsnapshotted",
    "size",
    "dupes",
    "is-trail-only",
}

_FIND_WRITE_FLAGS = {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls"}
_GH_READONLY_ACTIONS = {"view", "list", "status", "diff", "checks"}
_RECALL_PIPE_CMDS = {"head"}
_READ_PIPE_CMDS = {"head", "tail", "grep", "egrep", "fgrep"}
_GIT_GLOBAL_VALUE_FLAGS = {
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--super-prefix",
    "--config-env",
    "--attr-source",
}
_GIT_BRANCH_SOLO_FLAGS = {
    "-a",
    "--all",
    "-r",
    "--remotes",
    "-v",
    "-vv",
    "--verbose",
    "-l",
    "--list",
    "--show-current",
    "--color",
    "--no-color",
    "--abbrev",
    "--no-abbrev",
    "--column",
    "--no-column",
    "-i",
    "--ignore-case",
}
_GIT_BRANCH_OPT_VAL_FLAGS = {"--contains", "--no-contains", "--merged", "--no-merged", "--points-at"}
_GIT_BRANCH_VAL_FLAGS = {"--sort", "--format", "--color", "--abbrev", "--column"}
_GIT_TAG_SOLO_FLAGS = {
    "-l",
    "--list",
    "-v",
    "--verify",
    "--color",
    "--no-color",
    "--column",
    "--no-column",
    "-i",
    "--ignore-case",
}
_GIT_TAG_OPT_VAL_FLAGS = {"--contains", "--no-contains", "--merged", "--no-merged", "--points-at", "-n"}
_GIT_TAG_VAL_FLAGS = {"--sort", "--format", "--color", "--column"}


def _has_unsafe_shell_syntax(cmd: str) -> bool:
    """True if cmd contains unquoted redirections (other than /dev/null or fd dups), heredocs,
    command substitution (`$(...)` or backticks), or process substitution."""
    in_single = False
    in_double = False
    unquoted: list[str] = []
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if in_single:
            if ch == "'":
                in_single = False
            unquoted.append(" ")
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                unquoted.append("  ")
                i += 2
                continue
            if ch == '"':
                in_double = False
                unquoted.append(" ")
                i += 1
                continue
            if ch == "`" or (ch == "$" and i + 1 < n and cmd[i + 1] == "("):
                return True
            unquoted.append(" ")
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            unquoted.append("  ")
            i += 2
            continue
        if ch == "'":
            in_single = True
            unquoted.append(" ")
            i += 1
            continue
        if ch == '"':
            in_double = True
            unquoted.append(" ")
            i += 1
            continue
        if ch == "`":
            return True
        if ch in "$<>" and i + 1 < n and cmd[i + 1] == "(":
            return True
        unquoted.append(ch)
        i += 1
    if in_single or in_double:
        return True
    cleaned = _SAFE_REDIRECT_RE.sub(" ", "".join(unquoted))
    return bool(_ANY_REDIRECT_RE.search(cleaned))


def _has_unquoted_or_doublequoted_var(cmd: str) -> bool:
    """True when `cmd` contains shell `$VAR` expansion outside single quotes."""
    in_single = False
    in_double = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = not in_double
            i += 1
            continue
        if ch == "$":
            return True
        i += 1
    return False


def _split_shell_ops(cmd: str) -> list[tuple[str, str]] | None:
    """Split a shell command into `(operator_before, segment)` pairs outside quotes.

    Strips a single trailing newline (`\\r\\n` or `\\n`), preserves `>&` fd duplications like
    `2>&1` instead of treating `&` as backgrounding, and returns None on unclosed quotes or `&`.
    """
    if cmd.endswith("\r\n"):
        cmd = cmd[:-2]
    elif cmd.endswith("\n"):
        cmd = cmd[:-1]
    segs: list[tuple[str, str]] = []
    buf: list[str] = []
    op = ""
    in_single = False
    in_double = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if in_single:
            buf.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                buf.append(ch)
                buf.append(cmd[i + 1])
                i += 2
                continue
            buf.append(ch)
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(cmd[i + 1])
            i += 2
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if ch == "&" and buf and buf[-1] == ">":
            # Fd duplication (`2>&1`, `>&2`), not backgrounding or `&&`.
            buf.append(ch)
            i += 1
            continue
        if ch == "&" and i + 1 < n and cmd[i + 1] == ">":
            # Combined stdout+stderr redirect (`&>`, `&>>`), not backgrounding `&`.
            buf.append(ch)
            i += 1
            continue
        if ch == "|" and buf and buf[-1] == ">":
            # Noclobber redirect (`>|`), not pipe `|`.
            buf.append(ch)
            i += 1
            continue
        if ch in ";\n|&":
            if ch in "|&" and i + 1 < n and cmd[i + 1] == ch:
                nxt_op = ch + ch
                i += 2
            elif ch == "&":
                return None  # backgrounding `&`
            else:
                nxt_op = ch
                i += 1
            seg = "".join(buf).strip()
            if not seg:
                return None
            segs.append((op, seg))
            op = nxt_op
            buf = []
            continue
        buf.append(ch)
        i += 1
    if in_single or in_double:
        return None
    tail = "".join(buf).strip()
    if tail:
        segs.append((op, tail))
    elif op:
        return None
    return segs


def _strip_safe_redirects(tokens: list[str]) -> list[str]:
    """Remove benign `2>&1` and `/dev/null` redirection tokens so subcommand checks see real args."""
    out: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if _SAFE_REDIRECT_RE.fullmatch(tok):
            i += 1
            continue
        if tok in ("2>", "2>>", ">", ">>", "1>", "1>>") and i + 1 < len(tokens) and tokens[i + 1] == "/dev/null":
            i += 2
            continue
        out.append(tok)
        i += 1
    return out


def _parse_git_globals(args: list[str], cur_dir: Path | None) -> tuple[int, list[Path], bool]:
    """Skip git global options before the subcommand.

    Returns `(sub_index, target_dirs, replaces_cwd)` where `target_dirs` holds resolved paths from
    `-C`, `--git-dir`, and `--work-tree`, and `replaces_cwd` is True when `-C` (or both
    `--git-dir` and `--work-tree`) redirects the command away from `cur_dir`.
    """
    git_cwd = cur_dir
    c_dir: Path | None = None
    extra_dirs: list[Path] = []
    saw_git_dir = False
    saw_work_tree = False
    i = 0
    while i < len(args) and args[i].startswith("-"):
        flag = args[i]
        if flag == "--":
            i += 1
            break
        if flag == "-C" and i + 1 < len(args):
            nxt = _resolve_dir(git_cwd, args[i + 1])
            if nxt is not None:
                git_cwd = nxt
                c_dir = nxt
            i += 2
        elif flag.startswith("-C") and len(flag) > 2:
            nxt = _resolve_dir(git_cwd, flag[2:])
            if nxt is not None:
                git_cwd = nxt
                c_dir = nxt
            i += 1
        elif flag in ("--git-dir", "--work-tree") and i + 1 < len(args):
            nxt = _resolve_dir(git_cwd, args[i + 1])
            if nxt is not None:
                extra_dirs.append(nxt)
                if flag == "--git-dir":
                    saw_git_dir = True
                else:
                    saw_work_tree = True
            i += 2
        elif flag.startswith("--git-dir="):
            nxt = _resolve_dir(git_cwd, flag.split("=", 1)[1])
            if nxt is not None:
                extra_dirs.append(nxt)
                saw_git_dir = True
            i += 1
        elif flag.startswith("--work-tree="):
            nxt = _resolve_dir(git_cwd, flag.split("=", 1)[1])
            if nxt is not None:
                extra_dirs.append(nxt)
                saw_work_tree = True
            i += 1
        elif flag in _GIT_GLOBAL_VALUE_FLAGS:
            i += 2
        else:
            i += 1
    dirs = ([c_dir] if c_dir is not None else []) + extra_dirs
    replaces_cwd = c_dir is not None or (saw_git_dir and saw_work_tree)
    return i, dirs, replaces_cwd


def _is_readonly_git_branch(rest: list[str]) -> bool:
    """Allow `git branch` ONLY in its listing forms."""
    if not rest:
        return True
    has_list = False
    for tok in rest:
        if tok == "--":
            break
        if tok == "--list" or (
            tok.startswith("-") and not tok.startswith("--") and all(c in "arvli" for c in tok[1:]) and "l" in tok[1:]
        ):
            has_list = True
            break
    i = 0
    while i < len(rest):
        a = rest[i]
        if a == "--":
            return has_list
        if a.startswith("--"):
            if "=" in a:
                flag = a.split("=", 1)[0]
                if flag in _GIT_BRANCH_OPT_VAL_FLAGS or flag in _GIT_BRANCH_VAL_FLAGS:
                    i += 1
                    continue
                return False
            if a in _GIT_BRANCH_SOLO_FLAGS:
                i += 1
                continue
            if a in _GIT_BRANCH_OPT_VAL_FLAGS:
                i += 1
                if i < len(rest) and not rest[i].startswith("-"):
                    i += 1
                continue
            if a in _GIT_BRANCH_VAL_FLAGS:
                if i + 1 >= len(rest):
                    return False
                i += 2
                continue
            return False
        if a.startswith("-") and len(a) > 1:
            if all(ch in "arvli" for ch in a[1:]):
                i += 1
                continue
            return False
        if not has_list:
            return False
        i += 1
    return True


def _is_readonly_git_tag(rest: list[str]) -> bool:
    """Allow `git tag` ONLY in its listing / verification forms."""
    if not rest:
        return True
    allow_pos = False
    for tok in rest:
        if tok == "--":
            break
        if tok in ("-l", "--list", "-v", "--verify"):
            allow_pos = True
            break
    i = 0
    while i < len(rest):
        a = rest[i]
        if a == "--":
            return allow_pos
        if a.startswith("--"):
            if "=" in a:
                flag = a.split("=", 1)[0]
                if flag in _GIT_TAG_OPT_VAL_FLAGS or flag in _GIT_TAG_VAL_FLAGS:
                    i += 1
                    continue
                return False
            if a in _GIT_TAG_SOLO_FLAGS:
                i += 1
                continue
            if a in _GIT_TAG_OPT_VAL_FLAGS:
                i += 1
                if i < len(rest) and not rest[i].startswith("-"):
                    i += 1
                continue
            if a in _GIT_TAG_VAL_FLAGS:
                if i + 1 >= len(rest):
                    return False
                i += 2
                continue
            return False
        if a.startswith("-") and len(a) > 1:
            if a in _GIT_TAG_SOLO_FLAGS:
                i += 1
                continue
            if a == "-n":
                i += 1
                if i < len(rest) and rest[i].isdigit():
                    i += 1
                continue
            if a.startswith("-n") and a[2:].isdigit():
                i += 1
                continue
            return False
        if not allow_pos:
            return False
        i += 1
    return True


def _is_readonly_git(args: list[str]) -> bool:
    i, _, _ = _parse_git_globals(args, None)
    if i >= len(args):
        return True  # `git --version` / `git --help`
    sub = args[i]
    rest = args[i + 1 :]
    if sub in ("diff", "log", "show"):
        return not any(a == "--output" or a.startswith("--output=") for a in rest)
    if sub == "grep":
        for a in rest:
            if a == "--":
                break
            if a in ("-O", "--open-files-in-pager") or a.startswith(("-O", "--open-files-in-pager=")):
                return False
            if a.startswith("-") and not a.startswith("--") and "O" in a[1:]:
                return False
        return True
    if sub in _GIT_READONLY_SUBS:
        return True
    if sub == "branch":
        return _is_readonly_git_branch(rest)
    if sub == "tag":
        return _is_readonly_git_tag(rest)
    if sub == "worktree":
        return bool(rest) and rest[0] == "list"
    if sub == "remote":
        return not rest or rest[0] in ("-v", "--verbose", "show", "get-url")
    if sub == "stash":
        return bool(rest) and rest[0] in ("list", "show")
    if sub == "config":
        write_flags = {
            "--unset",
            "--unset-all",
            "--add",
            "--replace-all",
            "--rename-section",
            "--remove-section",
            "--edit",
            "-e",
        }
        if any(a in write_flags for a in rest):
            return False
        read_flags = {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l"}
        if any(a in read_flags for a in rest):
            return True
        # Single key read like `git config user.name` or `git config --global user.name` (1 positional arg).
        scope_flags = {"--local", "--global", "--system", "--worktree", "--show-origin", "--show-scope", "--null", "-z"}
        pos = [a for a in rest if not a.startswith("-")]
        unknown_flags = [a for a in rest if a.startswith("-") and a not in scope_flags]
        return not unknown_flags and len(pos) == 1
    return False


def _is_readonly_gh(args: list[str]) -> bool:
    if not args:
        return True
    if args[0] in ("--version", "--help", "-h", "status", "search"):
        return True
    if args[0] == "auth":
        return len(args) >= 2 and args[1] == "status"
    if args[0] == "api":
        i = 1
        while i < len(args):
            a = args[i]
            if a in ("-f", "-F", "--field", "--raw-field", "--input"):
                return False
            if a.startswith(("--field=", "--raw-field=", "--input=")):
                return False
            if a in ("-X", "--method"):
                if i + 1 >= len(args) or args[i + 1].upper() != "GET":
                    return False
                i += 2
                continue
            if a.startswith("--method=") and a.split("=", 1)[1].upper() != "GET":
                return False
            i += 1
        return True
    return len(args) >= 2 and args[1] in _GH_READONLY_ACTIONS


def _is_readonly_trail(args: list[str]) -> bool:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "--root":
            i += 2
        elif args[i].startswith("--root="):
            i += 1
        else:
            return args[i] in ("--version", "-h", "--help")
    if i >= len(args):
        return False
    sub = args[i]
    rest = args[i + 1 :]
    if sub in _TRAIL_READONLY_SUBS:
        return True
    if sub == "section":
        # Only exact read form (`trail section <file> <name>`): reject any flag (`--set`, `--se`, etc.).
        return len(rest) == 2 and not any(a.startswith("-") for a in rest)
    return False


def _mypy_has_write_flag(args: list[str]) -> bool:
    return any((a.startswith("--") and "-report" in a) or a == "--junit-xml" or a.startswith("--junit-xml=") for a in args)


def _is_readonly_tokens(tokens: list[str]) -> bool:
    tokens = _strip_safe_redirects(tokens)
    if not tokens:
        return True
    if _ENV_ASSIGN_RE.match(tokens[0]):
        return False
    prog = Path(tokens[0]).name
    args = tokens[1:]
    if prog in _READONLY_SIMPLE_CMDS:
        return True
    if prog == "find":
        return not any(a in _FIND_WRITE_FLAGS for a in args)
    if prog in ("fd", "fdfind"):
        for a in args:
            if a in ("-x", "-X", "--exec", "--exec-batch") or a.startswith(("--exec=", "--exec-batch=")):
                return False
            if a.startswith("-") and not a.startswith("--") and ("x" in a[1:] or "X" in a[1:]):
                return False
        return True
    if prog == "tree":
        for a in args:
            if a in ("-o", "--output") or a.startswith(("-o", "--output=")):
                return False
            if a.startswith("-") and not a.startswith("--") and "o" in a[1:]:
                return False
        return True
    if prog == "rg":
        return not any(a == "--pre" or a.startswith("--pre=") for a in args)
    if prog == "date":
        return not any(
            a in ("-s", "--set") or a.startswith(("-s", "--set=")) or (not a.startswith("-") and not a.startswith("+"))
            for a in args
        )
    if prog == "mypy":
        return not _mypy_has_write_flag(args)
    if prog == "git":
        return _is_readonly_git(args)
    if prog == "gh":
        return _is_readonly_gh(args)
    if prog in ("trail", "agent-trail"):
        return _is_readonly_trail(args)
    if prog in ("python", "python3"):
        if len(args) == 1 and args[0] in ("--version", "-V", "--help", "-h"):
            return True
        if len(args) >= 2 and args[0] == "-m":
            mod = args[1]
            if mod == "agent_trail":
                return _is_readonly_trail(args[2:])
            if mod in ("pytest", "unittest"):
                return True
            if mod == "mypy":
                return not _mypy_has_write_flag(args[2:])
        return False
    if prog in ("pytest", "jest", "vitest"):
        return not any(a in ("--fix", "--write") or a.startswith(("--fix=", "--write=")) for a in args)
    if prog == "cargo":
        if not args or any(a in ("--fix", "--write") or a.startswith(("--fix=", "--write=")) for a in args[1:]):
            return False
        return args[0] in ("test", "check", "clippy")
    if prog in ("npm", "pnpm", "yarn", "bun"):
        # Allow script runners ONLY with no extra arguments (any extra arg, `--fix`, `--write`, etc. needs recall).
        if args == ["test"]:
            return True
        return len(args) == 2 and args[0] == "run" and args[1] in ("test", "typecheck", "lint", "check")
    if prog == "go":
        return (
            bool(args)
            and args[0] in ("test", "vet")
            and not any(a in ("--fix", "--write") or a.startswith(("--fix=", "--write=")) for a in args[1:])
        )
    if prog == "uv":
        # Only allow `uv run [flags] <readonly>` without `--directory`/`--project` targeting outside repos.
        i = 0
        while i < len(args) and args[i].startswith("-"):
            if args[i] in ("--directory", "--project") or args[i].startswith(("--directory=", "--project=")):
                return False
            if args[i] in ("--python", "--config-file"):
                i += 2
            else:
                i += 1
        if i >= len(args) or args[i] != "run":
            return False
        j = i + 1
        while j < len(args) and args[j].startswith("-"):
            if args[j] in ("--directory", "--project") or args[j].startswith(("--directory=", "--project=")):
                return False
            if args[j] in ("--group", "--with", "--python", "--extra", "-p"):
                j += 2
            elif args[j] == "--":
                j += 1
                break
            else:
                j += 1
        return bool(args[j:]) and _is_readonly_tokens(args[j:])
    if prog == "uvx":
        j = 0
        while j < len(args) and args[j].startswith("-"):
            if args[j] in ("--from", "--with", "--python", "-p"):
                j += 2
            else:
                j += 1
        return bool(args[j:]) and _is_readonly_tokens(args[j:])
    return False


def _is_safe_pipe_stage(seg: str, allowed_progs: set[str]) -> bool:
    try:
        tokens = _strip_safe_redirects(shlex.split(seg))
    except ValueError:
        return False
    if not tokens or _ENV_ASSIGN_RE.match(tokens[0]):
        return False
    return Path(tokens[0]).name in allowed_progs


def is_readonly_shell(cmd: str, cwd: Path | None = None) -> bool:
    """Simple, conservative read-only shell check before a session has completed `trail recall`.

    Allows a single read-only command (or test runner) with no control flow, except harmless
    `2>&1` / `/dev/null` redirections and trailing `| head` / `| tail` / `| grep` pipes, plus
    the `cd <path> && trail recall <words>` form needed to run recall itself.
    """
    if not cmd or not cmd.strip():
        return True
    if _has_unsafe_shell_syntax(cmd):
        return False
    # Allow a clean `cd <path> && trail recall <words>` so recall itself can run before unlock.
    if recall_target_repo(cmd, cwd or Path.cwd(), require_config=False) is not None:
        return True
    ops = _split_shell_ops(cmd)
    if not ops:
        return False
    _, first = ops[0]
    try:
        first_tokens = shlex.split(first)
    except ValueError:
        return False
    if not first_tokens or not _is_readonly_tokens(first_tokens):
        return False
    return all(op == "|" and _is_safe_pipe_stage(seg, _READ_PIPE_CMDS) for op, seg in ops[1:])


# ---- Scope A: Strict topical recall parsing & repo attribution -------------------------


def _resolve_dir(base: Path | None, raw: str) -> Path | None:
    """Resolve a shell directory argument relative to `base`; None if unresolvable or uses `$`."""
    if not raw or "$" in raw or "`" in raw or raw == "-":
        return None
    p = Path(os.path.expanduser(raw))
    try:
        if p.is_absolute():
            return p.resolve()
        if base is None:
            return None
        return (base / p).resolve()
    except OSError:
        return None


def _parse_plain_recall(seg: str, cur_dir: Path | None, *, require_config: bool = True) -> Path | None:
    """Parse a plain `trail recall <words>` segment (no env-var prefix, no `$VAR` expansion).

    Resolves the repository root with `config.resolve_root` so explicit `--root` matches the CLI
    literally (no upward walk), and withholds credit when that root has no `.trail.toml`.
    """
    if _has_unquoted_or_doublequoted_var(seg):
        return None
    try:
        tokens = _strip_safe_redirects(shlex.split(seg))
    except ValueError:
        return None
    if not tokens or _ENV_ASSIGN_RE.match(tokens[0]):
        return None
    prog = Path(tokens[0]).name
    args = tokens[1:]
    if prog in ("python", "python3"):
        if len(args) < 2 or args[0] != "-m" or args[1] != "agent_trail":
            return None
        args = args[2:]
    elif prog not in ("trail", "agent-trail"):
        return None

    explicit_root: Path | None = None
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "--root" and i + 1 < len(args):
            nxt = _resolve_dir(cur_dir, args[i + 1])
            if nxt is None:
                return None
            explicit_root = nxt
            i += 2
        elif args[i].startswith("--root="):
            nxt = _resolve_dir(cur_dir, args[i].split("=", 1)[1])
            if nxt is None:
                return None
            explicit_root = nxt
            i += 1
        else:
            return None
    if i >= len(args) or args[i] != "recall":
        return None

    recall_args = args[i + 1 :]
    query_words: list[str] = []
    k = 0
    positional_only = False
    while k < len(recall_args):
        a = recall_args[k]
        if not positional_only and a == "--":
            positional_only = True
            k += 1
            continue
        if not positional_only and a.startswith("-"):
            if a == "--all":
                k += 1
                continue
            if a == "--limit":
                if k + 1 >= len(recall_args):
                    return None
                try:
                    int(recall_args[k + 1])
                except ValueError:
                    return None
                k += 2
                continue
            if a.startswith("--limit="):
                try:
                    int(a.split("=", 1)[1])
                except ValueError:
                    return None
                k += 1
                continue
            return None  # unknown flag, abbreviation, or --help
        query_words.append(a)
        k += 1
    if not any(w.strip() for w in query_words):
        return None
    if explicit_root is None and cur_dir is None:
        return None
    root = config_mod.resolve_root(explicit_root, cur_dir)
    if require_config and not (root / config_mod.CONFIG_NAME).is_file():
        return None
    return root


def recall_target_repo(cmd: str, default_cwd: Path | None, *, require_config: bool = True) -> Path | None:
    """Credit recall ONLY from a plain, single `trail recall <words>` command.

    Allowed extras: optional leading `cd <path> &&`, optional `--root <path>`, and trailing
    `2>&1` / `/dev/null` and `| head`. Anything with `||`, `;`, a pipe into anything else,
    `$(...)`, backticks, or env-var prefixes returns None.
    """
    if not cmd or not cmd.strip() or _has_unsafe_shell_syntax(cmd):
        return None
    ops = _split_shell_ops(cmd)
    if not ops:
        return None
    cur_dir = default_cwd.resolve() if default_cwd is not None else None
    idx = 0
    # Optional leading `cd <path> &&` (must be followed by `&&`, never `|` or `||`).
    if len(ops) >= 2 and ops[1][0] == "&&":
        try:
            cd_tokens = shlex.split(ops[0][1])
        except ValueError:
            return None
        if len(cd_tokens) != 2 or cd_tokens[0] != "cd":
            return None
        nxt = _resolve_dir(cur_dir, cd_tokens[1])
        if nxt is None:
            return None
        cur_dir = nxt
        idx = 1
    recall_seg = ops[idx][1]
    recalled = _parse_plain_recall(recall_seg, cur_dir, require_config=require_config)
    if recalled is None:
        return None
    # Any trailing segments must be `| head` only (`| tail` drops the recall header).
    for op, seg in ops[idx + 1 :]:
        if op != "|" or not _is_safe_pipe_stage(seg, _RECALL_PIPE_CMDS):
            return None
    return recalled


def _extract_response_text(data: dict[str, Any], agent: str = "") -> str:
    """Pull output text from a post-tool hook payload (Claude, Codex, Cursor, Gemini, Antigravity)."""
    parts: list[str] = []
    if agent == "antigravity":
        val = data.get("result")
        if isinstance(val, str) and val:
            parts.append(val)
        elif isinstance(val, dict):
            for key in ("stdout", "output", "content", "llmContent", "returnDisplay", "text"):
                v = val.get(key)
                if isinstance(v, str) and v:
                    parts.append(v)
        return "\n".join(parts)
    for top_key in ("tool_response", "result", "toolResult"):
        val = data.get(top_key)
        if isinstance(val, str) and val:
            parts.append(val)
        elif isinstance(val, dict):
            for key in ("stdout", "output", "content", "llmContent", "returnDisplay", "text"):
                v = val.get(key)
                if isinstance(v, str) and v:
                    parts.append(v)
    out = data.get("output")
    if isinstance(out, str) and out:
        parts.append(out)
    return "\n".join(parts)


def _post_tool_recall_succeeded(data: dict[str, Any], agent: str = "") -> bool:
    """True when a post-tool payload reports exit 0 / no error AND topical recall output."""
    if data.get("error") or data.get("is_error") is True or data.get("isError") is True or data.get("interrupted") is True:
        return False
    status = str(data.get("status") or "").lower()
    if status in {"error", "failed", "failure", "cancelled", "canceled", "denied", "timeout", "interrupted"}:
        return False
    for key in ("exit_code", "exitCode", "return_code", "returnCode", "returncode"):
        val = data.get(key)
        if val is not None and val != 0:
            return False
    containers = ("result",) if agent == "antigravity" else ("tool_response", "result", "toolResult")
    for container_key in containers:
        tr = data.get(container_key)
        if isinstance(tr, dict):
            if tr.get("error") or tr.get("is_error") is True or tr.get("isError") is True or tr.get("interrupted") is True:
                return False
            for key in ("exit_code", "exitCode", "return_code", "returnCode", "returncode"):
                val = tr.get(key)
                if val is not None and val != 0:
                    return False
    text = _extract_response_text(data, agent=agent)
    if not text:
        return False
    return bool(_RECALL_OUTPUT_RE.search(text))


# ---- Fail-open one-time warnings (missing session id / unwritable state dir) -----------

_WARNED_MEMORY: set[str] = set()


def _warn_once(key: str, message: str, *, prefer_state_dir: bool = True) -> str:
    """Return `message` the first time `key` is seen (in-process + user-private marker file)."""
    if key in _WARNED_MEMORY:
        return ""
    _WARNED_MEMORY.add(key)
    digest = hashlib.sha256(key.encode()).hexdigest()[:16]
    dirs = [R.STATE_DIR / "warned"] if prefer_state_dir else []
    cache_base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    dirs.append(Path(cache_base) / "agent-trail" / "warned")
    for base in dirs:
        marker = base / f"failopen-{digest}.flag"
        try:
            if marker.is_file() and (time.time() - marker.stat().st_mtime) < 3600:
                return ""
            base.mkdir(parents=True, exist_ok=True)
            marker.write_text("", encoding="utf-8")
            break
        except OSError:
            continue
    return message


def _fail_open_notice(reason: str, repo: Path, session: str, deadline: float | None = None) -> str:
    rkey = R.repo_key(repo, deadline=deadline)
    if reason == "no_session":
        return _warn_once(
            f"no_session:{rkey}:{R.STATE_DIR}",
            "Trail: recall enforcement is disabled for this call because no session id was provided (failing open).",
            prefer_state_dir=True,
        )
    return _warn_once(
        f"unwritable:{rkey}:{R.STATE_DIR}:{session}",
        f"Trail: recall enforcement is disabled because state directory {R.STATE_DIR} is not writable (failing open).",
        prefer_state_dir=False,
    )


def _session_id(data: dict[str, Any], *keys: str) -> str:
    """Extract a non-empty string session id; JSON null or whitespace yields ''."""
    for k in keys:
        v = data.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _call_id(data: dict[str, Any]) -> str:
    for k in ("tool_use_id", "tool_call_id", "call_id", "generation_id", "id"):
        v = data.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


# ---- Claude Code: the transcript -------------------------------------------------------


def transcripts(transcript: Path) -> list[Path]:
    out = [transcript] if transcript.is_file() else []
    sub = transcript.with_suffix("") / "subagents"
    if sub.is_dir():
        out += sorted(sub.glob("*.jsonl"))
    return out


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return ""


def merge_commands(paths: list[Path], deadline: float | None = None) -> set[int]:
    """Pull request numbers the session (or its subagents) ran `gh pr merge` on."""
    found: set[int] = set()
    for p in paths:
        if deadline is not None and time.monotonic() >= deadline:
            break
        try:
            with p.open(encoding="utf-8", errors="replace") as f:
                for line in f:
                    if "gh pr merge" not in line or '"tool_use"' not in line:
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    for block in (rec.get("message") or {}).get("content") or []:
                        if isinstance(block, dict) and block.get("type") == "tool_use":
                            found |= R.merge_numbers(str((block.get("input") or {}).get("command", "")))
        except OSError:
            continue
    return found


def transcript_has_recall_for_repo(paths: list[Path], target_repo: Path, deadline: float | None = None) -> bool:
    """True when the transcript has a completed, non-error topical `trail recall` that read `target_repo`.

    A transcript pair without a recorded `cwd` cannot unlock a repo unless the command itself
    specifies an absolute `--root` or `cd /abs/path`.
    """
    want_key = R.repo_key(target_repo, deadline=deadline)
    uses: dict[str, tuple[str, Path | None]] = {}  # tool_use_id -> (command, recorded_cwd)
    completed: list[tuple[str, str]] = []  # (tool_use_id, result_text)
    for p in paths:
        if deadline is not None and time.monotonic() >= deadline:
            break
        try:
            with p.open(encoding="utf-8", errors="replace") as f:
                for line in f:
                    if '"tool_use"' not in line and '"tool_result"' not in line:
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    raw_cwd = rec.get("cwd")
                    rec_cwd = Path(raw_cwd) if isinstance(raw_cwd, str) and raw_cwd.strip() else None
                    for block in (rec.get("message") or {}).get("content") or []:
                        if not isinstance(block, dict):
                            continue
                        btype = block.get("type")
                        if btype == "tool_use":
                            bid = str(block.get("id") or "")
                            cmd = str((block.get("input") or {}).get("command", ""))
                            if bid and cmd:
                                uses[bid] = (cmd, rec_cwd)
                        elif btype == "tool_result":
                            if block.get("is_error") is True:
                                continue
                            tid = str(block.get("tool_use_id") or "")
                            text = _result_text(block.get("content"))
                            if tid and text:
                                completed.append((tid, text))
        except OSError:
            continue
    for tid, text in completed:
        if tid not in uses:
            continue
        if not _RECALL_OUTPUT_RE.search(text):
            continue
        cmd, cmd_cwd = uses[tid]
        recalled_repo = recall_target_repo(cmd, cmd_cwd)
        if recalled_repo is not None and R.repo_key(recalled_repo, deadline=deadline) == want_key:
            return True
    return False


# ---- SessionStart context & exact-capped reminders -------------------------------------


def _recall_instruction() -> str:
    return (
        f"Trail: this repository has an agent trail ({config_mod.CONFIG_NAME}). "
        'Before changing anything, run `trail recall "<words about your task>"` to read the '
        "relevant lessons, and run it again whenever your work moves into a new area."
    )


def _format_earlier_reminder(left: list[tuple[str, list[int]]], limit: int) -> str:
    """Format earlier-session unwritten PRs within `limit` characters, never exceeding `limit`."""
    if limit <= 0 or not left:
        return ""
    prefix = "Trail: earlier sessions merged pull requests with no trail event: "
    suffix = ". Write their events from the PRs and their diffs if this session has the context."
    if len(prefix) + len(suffix) >= limit:
        return ""
    rows = [f"{', '.join('#' + str(n) for n in prs)} (session {s})" for s, prs in left]
    kept: list[str] = []
    total = len(rows)
    for row in rows:
        cand_rows = [*kept, row]
        omitted = total - len(cand_rows)
        more = f"; (+{omitted} more)" if omitted > 0 else ""
        cand = f"{prefix}{'; '.join(cand_rows)}{more}{suffix}"
        if len(cand) <= limit:
            kept.append(row)
        else:
            break
    if kept:
        omitted = total - len(kept)
        more = f"; (+{omitted} more)" if omitted > 0 else ""
        return f"{prefix}{'; '.join(kept)}{more}{suffix}"
    first_s, first_prs = left[0]
    total_prs = sum(len(p) for _, p in left)
    pr_tokens: list[str] = []
    for n in first_prs:
        cand_tokens = [*pr_tokens, f"#{n}"]
        omitted_prs = total_prs - len(cand_tokens)
        more = f" (+{omitted_prs} more)" if omitted_prs > 0 else ""
        cand = f"{prefix}{', '.join(cand_tokens)} (session {first_s}){more}{suffix}"
        if len(cand) <= limit:
            pr_tokens.append(f"#{n}")
        else:
            break
    if not pr_tokens:
        return ""
    omitted_prs = total_prs - len(pr_tokens)
    more = f" (+{omitted_prs} more)" if omitted_prs > 0 else ""
    return f"{prefix}{', '.join(pr_tokens)} (session {first_s}){more}{suffix}"


def _format_session_reminder(prs: list[int], cfg: Config, limit: int) -> str:
    """Format this session's unwritten PRs within `limit` characters, never exceeding `limit`."""
    if limit <= 0 or not prs:
        return ""
    full = R.describe(prs, cfg)
    if len(full) <= limit:
        return full
    prefix = "Trail: this session merged "
    suffix = f" with no trail event yet. {R.how_to_write(cfg)}"
    if len(prefix) + len(suffix) >= limit:
        return ""
    kept: list[str] = []
    total = len(prs)
    for n in prs:
        cand_tokens = [*kept, f"#{n}"]
        omitted = total - len(cand_tokens)
        more = f" (+{omitted} more)" if omitted > 0 else ""
        cand = f"{prefix}{', '.join(cand_tokens)}{more}{suffix}"
        if len(cand) <= limit:
            kept.append(f"#{n}")
        else:
            break
    if not kept:
        return ""
    omitted = total - len(kept)
    more = f" (+{omitted} more)" if omitted > 0 else ""
    return f"{prefix}{', '.join(kept)}{more}{suffix}"


def _start_context(
    repo: Path,
    cfg: Config,
    *,
    include_digest: bool = True,
    earlier: bool = True,
    session_prs_fn: Any = None,
    deadline: float | None = None,
) -> str:
    """Build SessionStart context with each part isolated so failures never drop the rule."""
    parts = [_recall_instruction()]
    if include_digest and cfg.digest_chars > 0:
        try:
            d = recall.digest(cfg, cfg.digest_chars, deadline=deadline)
        except Exception:
            d = ""
        if d:
            parts.append(d)
    if cfg.reminder_chars > 0:
        reminder = ""
        try:
            if earlier:
                left = R.earlier_unwritten(repo, cfg, deadline=deadline)
                reminder = _format_earlier_reminder(left, cfg.reminder_chars)
            elif session_prs_fn is not None:
                prs = session_prs_fn()
                reminder = _format_session_reminder(prs, cfg, cfg.reminder_chars)
        except Exception:
            reminder = ""
        if reminder:
            parts.append(reminder)
    return "\n\n".join(parts)


# ---- Tool-use helpers (path/repo resolution & pre/post enforcement) --------------------


def _command(data: dict[str, Any]) -> str:
    ti = data.get("tool_input")
    if isinstance(ti, dict):
        cmd = ti.get("command") or ti.get("cmd") or ""
    else:
        tc = data.get("toolCall")
        if isinstance(tc, dict) and isinstance(tc.get("args"), dict):
            args = tc["args"]
            cmd = args.get("CommandLine") or args.get("command") or ""
        else:
            cmd = data.get("command", "")
    if isinstance(cmd, list):
        cmd = " ".join(str(x) for x in cmd)
    return str(cmd or "")


def _existing_dir(p: Path) -> Path:
    """Walk up from `p` until an existing directory is found (for new files not yet created)."""
    cur = p if p.is_dir() else p.parent
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    return cur


def _tool_dir_override(data: dict[str, Any], base_cwd: Path) -> Path | None:
    """Extract an explicit working-directory override from tool arguments (e.g. Gemini `dir_path`)."""
    ti = data.get("tool_input")
    tc = data.get("toolCall")
    args: dict[str, Any] | None = None
    if isinstance(ti, dict):
        args = ti
    elif isinstance(tc, dict) and isinstance(tc.get("args"), dict):
        args = tc["args"]
    if args is None:
        return None
    for key in ("dir_path", "workdir", "cwd", "directory"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            resolved = _resolve_dir(base_cwd, val.strip())
            if resolved is not None:
                return resolved
    return None


def _extract_edit_repos(data: dict[str, Any], cwd: Path) -> list[Path]:
    """Resolve the repository root(s) targeted by a file-editing tool's arguments."""
    raw_paths: list[str] = []
    ti = data.get("tool_input")
    tc = data.get("toolCall")
    args: dict[str, Any] | None = None
    if isinstance(ti, dict):
        args = ti
    elif isinstance(tc, dict) and isinstance(tc.get("args"), dict):
        args = tc["args"]
    elif isinstance(ti, str):
        for m in _PATCH_FILE_RE.finditer(ti):
            raw_paths.append(m.group(1) or m.group(2))
    if args is not None:
        for key in ("file_path", "path", "notebook_path", "target_file", "TargetFile", "Path"):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                raw_paths.append(val.strip())
        # Codex `apply_patch` passes patch text in `tool_input.command` (or `input`/`patch`/`diff`).
        for key in ("command", "input", "patch", "diff"):
            val = args.get(key)
            if isinstance(val, str):
                for m in _PATCH_FILE_RE.finditer(val):
                    raw_paths.append(m.group(1) or m.group(2))
    repos: list[Path] = []
    seen: set[Path] = set()
    for raw in raw_paths:
        p = Path(os.path.expanduser(raw))
        full = p if p.is_absolute() else (cwd / p)
        root = config_mod.find_root(_existing_dir(full))
        if root not in seen:
            seen.add(root)
            repos.append(root)
    return repos


def _extract_redirect_paths(seg: str) -> tuple[bool, list[str]]:
    """Find file output redirections (`>`, `>>`, `>|`, `&>`, `&>>`, `<>`) outside quotes.

    Returns `(has_file_redirect, paths)`; benign fd duplications (`2>&1`, `>&2`, `>&-`) and
    `/dev/null` are ignored.
    """
    has_redir = False
    paths: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(seg)
    while i < n:
        ch = seg[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        is_out = False
        if ch == "&" and i + 1 < n and seg[i + 1] == ">":
            i += 3 if (i + 2 < n and seg[i + 2] == ">") else 2
            is_out = True
        elif ch == "<" and i + 1 < n and seg[i + 1] == ">":
            i += 2
            is_out = True
        elif ch == ">":
            if i + 1 < n and seg[i + 1] == "&":
                j = i + 2
                while j < n and seg[j] in " \t":
                    j += 1
                k = j
                while k < n and seg[k].isdigit():
                    k += 1
                is_fd_num = k > j and (k == n or seg[k] in " \t;&|<>")
                is_fd_close = j < n and seg[j] == "-" and (j + 1 == n or seg[j + 1] in " \t;&|<>")
                if is_fd_num or is_fd_close:
                    i = k if is_fd_num else j + 1
                    continue
                i += 2
                is_out = True
            elif i + 1 < n and seg[i + 1] in ">|":
                i += 2
                is_out = True
            else:
                i += 1
                is_out = True
        if not is_out:
            i += 1
            continue
        while i < n and seg[i] in " \t":
            i += 1
        word: list[str] = []
        w_single = False
        w_double = False
        while i < n:
            c = seg[i]
            if w_single:
                if c == "'":
                    w_single = False
                else:
                    word.append(c)
                i += 1
                continue
            if w_double:
                if c == "\\" and i + 1 < n:
                    word.append(seg[i + 1])
                    i += 2
                    continue
                if c == '"':
                    w_double = False
                else:
                    word.append(c)
                i += 1
                continue
            if c in " \t<>;&|":
                break
            if c == "\\" and i + 1 < n:
                word.append(seg[i + 1])
                i += 2
                continue
            if c == "'":
                w_single = True
                i += 1
                continue
            if c == '"':
                w_double = True
                i += 1
                continue
            word.append(c)
            i += 1
        target = "".join(word).strip()
        if target == "/dev/null":
            continue
        has_redir = True
        if target:
            paths.append(target)
    return has_redir, paths


def _shell_target_repos(data: dict[str, Any], cmd: str, default_repo: Path, cwd: Path) -> list[Path]:
    """Return the repository/repositories actually targeted by a shell command (`cwd`,
    `tool_input.dir_path`, `cd`/`pushd`, `env -C`/`--chdir`, `uv --directory`/`--project`,
    `git [globals] -C`/`--git-dir`/`--work-tree`, output redirections, and `tee` file outputs).

    Gates only on the repos the command's segments actually target, so a command aimed solely at
    repo B after recalling B is not blocked by an uncredited repo A, while writes into A (such as
    `uv run --project ../B ...` or `git -C ../B ... > status.txt`) still include A.
    """
    repos: list[Path] = []

    def add_dir(d: Path) -> None:
        r = config_mod.find_root(_existing_dir(d))
        if r not in repos:
            repos.append(r)

    override = _tool_dir_override(data, cwd)
    base_dir = override if override is not None else cwd
    ops = _split_shell_ops(cmd)
    if not ops:
        add_dir(base_dir)
        return repos
    cur_dir = base_dir.resolve()
    for _, seg in ops:
        s = seg.strip()
        while s.startswith("(") and s.endswith(")"):
            s = s[1:-1].strip()
        # Any output redirection writes relative to the shell's cur_dir, regardless of `-C` / `--directory`.
        has_redir, redir_paths = _extract_redirect_paths(s)
        if has_redir:
            if not redir_paths:
                add_dir(cur_dir)
            else:
                for rp in redir_paths:
                    resolved = _resolve_dir(cur_dir, rp)
                    add_dir(resolved if resolved is not None else cur_dir)
        try:
            tokens = shlex.split(s)
        except ValueError:
            add_dir(cur_dir)
            continue
        # Drop leading VAR=val assignments when scanning for directory-changing flags.
        while tokens and _ENV_ASSIGN_RE.match(tokens[0]):
            tokens.pop(0)
        if not tokens:
            continue
        prog = Path(tokens[0]).name
        if prog in ("cd", "pushd") and len(tokens) >= 2:
            nxt = _resolve_dir(cur_dir, tokens[1])
            if nxt is not None:
                cur_dir = nxt
            else:
                add_dir(cur_dir)
            continue
        if prog == "tee":
            tee_files = [
                t
                for t in _strip_safe_redirects(tokens[1:])
                if t != "-" and not t.startswith("-") and t != "/dev/null" and ">" not in t and "<" not in t
            ]
            if tee_files:
                for tf in tee_files:
                    resolved = _resolve_dir(cur_dir, tf)
                    add_dir(resolved if resolved is not None else cur_dir)
            elif not has_redir:
                add_dir(cur_dir)
            continue
        seg_dir = cur_dir
        seg_targets: list[Path] = []
        seg_replaces_cwd = False
        i = 0
        while i < len(tokens):
            p = Path(tokens[i]).name
            if p == "env":
                j = i + 1
                while j < len(tokens):
                    if tokens[j] in ("-C", "--chdir") and j + 1 < len(tokens):
                        nxt = _resolve_dir(seg_dir, tokens[j + 1])
                        if nxt is not None:
                            seg_dir = nxt
                            seg_targets.append(nxt)
                            seg_replaces_cwd = True
                        j += 2
                    elif tokens[j].startswith("--chdir="):
                        nxt = _resolve_dir(seg_dir, tokens[j].split("=", 1)[1])
                        if nxt is not None:
                            seg_dir = nxt
                            seg_targets.append(nxt)
                            seg_replaces_cwd = True
                        j += 1
                    elif tokens[j].startswith("-C") and len(tokens[j]) > 2:
                        nxt = _resolve_dir(seg_dir, tokens[j][2:])
                        if nxt is not None:
                            seg_dir = nxt
                            seg_targets.append(nxt)
                            seg_replaces_cwd = True
                        j += 1
                    elif tokens[j].startswith("-") or _ENV_ASSIGN_RE.match(tokens[j]):
                        j += 1
                    else:
                        break
                i = j
                continue
            if p == "uv":
                j = i + 1
                while j < len(tokens):
                    if tokens[j] == "--directory" and j + 1 < len(tokens):
                        nxt = _resolve_dir(seg_dir, tokens[j + 1])
                        if nxt is not None:
                            seg_dir = nxt
                            seg_targets.append(nxt)
                            seg_replaces_cwd = True
                        j += 2
                    elif tokens[j].startswith("--directory="):
                        nxt = _resolve_dir(seg_dir, tokens[j].split("=", 1)[1])
                        if nxt is not None:
                            seg_dir = nxt
                            seg_targets.append(nxt)
                            seg_replaces_cwd = True
                        j += 1
                    elif tokens[j] == "--project" and j + 1 < len(tokens):
                        # `--project` selects the project env without changing cwd: keep cur_dir as a target too.
                        nxt = _resolve_dir(seg_dir, tokens[j + 1])
                        if nxt is not None:
                            seg_targets.append(nxt)
                        j += 2
                    elif tokens[j].startswith("--project="):
                        nxt = _resolve_dir(seg_dir, tokens[j].split("=", 1)[1])
                        if nxt is not None:
                            seg_targets.append(nxt)
                        j += 1
                    else:
                        j += 1
                break
            if p == "git":
                _, git_dirs, git_replaces = _parse_git_globals(tokens[i + 1 :], seg_dir)
                if git_dirs:
                    seg_targets.extend(git_dirs)
                if git_replaces:
                    seg_replaces_cwd = True
                break
            break
        if seg_targets:
            for d in seg_targets:
                add_dir(d)
            if not seg_replaces_cwd:
                add_dir(cur_dir)
        else:
            add_dir(cur_dir)
    if not repos:
        add_dir(cur_dir)
    return repos


def _check_pre_tool(
    data: dict[str, Any],
    default_repo: Path,
    default_cfg: Config,
    cwd: Path,
    session: str,
    tool_name: str,
    cmd: str,
    write_tools: set[str],
    shell_tools: set[str],
    *,
    transcript_paths: list[Path] | None = None,
    emit_notice: bool = True,
    deadline: float | None = None,
) -> tuple[bool, str]:
    """Return `(deny, notice)`.

    - `deny=True` blocks the tool until this session completes a topical `trail recall` in the
      repository being modified.
    - `deny=False, notice="..."` fails open with a one-time notice when tracking cannot be
      stored or there is no session id (when `emit_notice` is False, fails open without
      consuming the one-time notice).
    """
    is_shell = tool_name in shell_tools
    if is_shell:
        if is_readonly_shell(cmd, cwd=cwd):
            return False, ""
        shell_roots = _shell_target_repos(data, cmd, default_repo, cwd)
        target_repos = [(r, default_cfg if r == default_repo else config_mod.load(r)) for r in shell_roots]
    elif tool_name in write_tools:
        edit_roots = _extract_edit_repos(data, cwd)
        if edit_roots:
            target_repos = [(r, config_mod.load(r)) for r in edit_roots]
        else:
            target_repos = [(default_repo, default_cfg)]
    else:
        return False, ""

    for target_repo, target_cfg in target_repos:
        if not target_cfg.found or not target_cfg.require_recall:
            continue
        if not session:
            return False, _fail_open_notice("no_session", target_repo, session, deadline=deadline) if emit_notice else ""
        if R.has_recalled(target_repo, session, deadline=deadline):
            continue
        if transcript_paths and transcript_has_recall_for_repo(transcript_paths, target_repo, deadline=deadline):
            if not R.record_recall(target_repo, session, deadline=deadline):
                return False, (_fail_open_notice("unwritable", target_repo, session, deadline=deadline) if emit_notice else "")
            continue
        if not R.can_store_recall(target_repo, session, deadline=deadline):
            return False, _fail_open_notice("unwritable", target_repo, session, deadline=deadline) if emit_notice else ""
        return True, ""
    return False, ""


def _record_shell_post(
    data: dict[str, Any],
    default_repo: Path,
    cwd: Path | None,
    session: str,
    cmd: str,
    *,
    agent: str = "",
    emit_notice: bool = True,
    deadline: float | None = None,
) -> str:
    """Record `gh pr merge` and completed, successful topical `trail recall` from a shell tool.

    When `emit_notice` is False (for post-tool schemas that cannot display a message to the
    user/agent, such as Cursor `afterShellExecution` and Antigravity `PostToolUse`), does NOT
    consume the one-time fail-open warning so another event that can display it shows it instead.
    """
    if not cmd:
        return ""
    merges = R.merge_numbers(cmd)
    if merges and config_mod.load(default_repo).found:
        try:
            R.record_merges(default_repo, session, merges, deadline=deadline)
        except OSError:
            pass
    eff_cwd = cwd
    if eff_cwd is not None:
        override = _tool_dir_override(data, eff_cwd)
        if override is not None:
            eff_cwd = override
    recalled_repo = recall_target_repo(cmd, eff_cwd)
    if recalled_repo is None:
        return ""
    if not _post_tool_recall_succeeded(data, agent=agent):
        return ""
    recalled_cfg = config_mod.load(recalled_repo)
    if not recalled_cfg.found:
        return ""
    if not session:
        return _fail_open_notice("no_session", recalled_repo, session, deadline=deadline) if emit_notice else ""
    if not R.record_recall(recalled_repo, session, deadline=deadline):
        return _fail_open_notice("unwritable", recalled_repo, session, deadline=deadline) if emit_notice else ""
    return ""


# ---- Per-agent handlers ---------------------------------------------------------------


def _effective_cwd(data: dict[str, Any], repo: Path) -> Path:
    raw = data.get("cwd")
    if isinstance(raw, str) and raw.strip():
        return Path(raw).resolve()
    return repo.resolve()


def handle(
    data: dict[str, Any],
    repo: Path,
    cfg: Config | None = None,
    agent: str = "claude",
    *,
    deadline: float | None = None,
) -> dict[str, Any] | None:
    event = str(data.get("hook_event_name") or data.get("hookEventName") or "")
    cwd = _effective_cwd(data, repo)
    if cfg is None:
        root = config_mod.find_root(cwd)
        cfg = config_mod.load(root)
        repo = root
    is_tool_event = event in {
        "PreToolUse",
        "PostToolUse",
        "BeforeTool",
        "AfterTool",
        "preToolUse",
        "beforeShellExecution",
        "afterShellExecution",
    }
    if not cfg.found and not is_tool_event:
        return None  # not a trail repository
    if deadline is None:
        budget = min(float(cfg.timeout), 2.0) if (agent == "codex" and event == "SessionEnd") else float(cfg.timeout)
        deadline = time.monotonic() + budget
    if agent == "claude":
        return _claude(data, repo, cfg, cwd, event, deadline)
    if agent == "codex":
        return _codex(data, repo, cfg, cwd, event, deadline)
    if agent == "cursor":
        return _cursor(data, repo, cfg, cwd, event, deadline)
    if agent == "gemini":
        return _gemini(data, repo, cfg, cwd, event, deadline)
    if agent == "antigravity":
        return _antigravity(data, repo, cfg, cwd, event, deadline)
    return None


def _claude(data: dict[str, Any], repo: Path, cfg: Config, cwd: Path, event: str, deadline: float) -> dict[str, Any] | None:
    session = _session_id(data, "session_id")
    tp = str(data.get("transcript_path") or "")
    if event == "PreToolUse":
        tool_name = str(data.get("tool_name") or "")
        cmd = _command(data) if tool_name in _CLAUDE_SHELL_TOOLS else ""
        tpaths = transcripts(Path(tp)) if tp else None
        deny, notice = _check_pre_tool(
            data,
            repo,
            cfg,
            cwd,
            session,
            tool_name,
            cmd,
            _CLAUDE_WRITE_TOOLS,
            _CLAUDE_SHELL_TOOLS,
            transcript_paths=tpaths,
            deadline=deadline,
        )
        if deny:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": DENY_REASON,
                }
            }
        return {"systemMessage": notice} if notice else None
    if event == "PostToolUse":
        notice = _record_shell_post(data, repo, cwd, session, _command(data), agent="claude", emit_notice=True, deadline=deadline)
        return {"systemMessage": notice} if notice else None
    if not cfg.found:
        return None
    if event == "SessionStart":
        source = str(data.get("source") or "")
        is_startup = source in ("", "startup")
        include_digest = source != "resume"
        ctx = _start_context(
            repo,
            cfg,
            include_digest=include_digest,
            earlier=is_startup,
            session_prs_fn=(
                (lambda: R.unwritten(repo, cfg, merge_commands(transcripts(Path(tp)), deadline=deadline), deadline=deadline))
                if (not is_startup and tp)
                else None
            ),
            deadline=deadline,
        )
        return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": ctx}} if ctx else None
    prs = R.unwritten(repo, cfg, merge_commands(transcripts(Path(tp)), deadline=deadline), deadline=deadline) if tp else []
    if not prs:
        return None
    msg = R.describe(prs, cfg)
    if event == "Stop":
        return None if data.get("stop_hook_active") else {"decision": "block", "reason": msg}
    if event == "SessionEnd":
        R.remember_unwritten(repo, session, prs, "claude", deadline=deadline)
    return {"systemMessage": msg}


def _codex(data: dict[str, Any], repo: Path, cfg: Config, cwd: Path, event: str, deadline: float) -> dict[str, Any] | None:
    session = _session_id(data, "session_id")
    if event == "PreToolUse":
        tool_name = str(data.get("tool_name") or "")
        cmd = _command(data) if tool_name in _CODEX_SHELL_TOOLS else ""
        deny, notice = _check_pre_tool(
            data, repo, cfg, cwd, session, tool_name, cmd, _CODEX_WRITE_TOOLS, _CODEX_SHELL_TOOLS, deadline=deadline
        )
        if deny:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": DENY_REASON,
                }
            }
        return {"systemMessage": notice} if notice else None
    if event == "PostToolUse":
        notice = _record_shell_post(data, repo, cwd, session, _command(data), agent="codex", emit_notice=True, deadline=deadline)
        return {"systemMessage": notice} if notice else None
    if not cfg.found:
        return None
    if event == "SessionStart":
        source = str(data.get("source") or "")
        is_startup = source in ("", "startup")
        include_digest = source != "resume"
        ctx = _start_context(
            repo,
            cfg,
            include_digest=include_digest,
            earlier=is_startup,
            session_prs_fn=(
                (lambda: R.unwritten(repo, cfg, R.recorded_merges(repo, session, deadline=deadline), deadline=deadline))
                if not is_startup
                else None
            ),
            deadline=deadline,
        )
        return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": ctx}} if ctx else None
    if event == "Stop":
        if data.get("stop_hook_active"):
            return None
        prs = R.unwritten(repo, cfg, R.recorded_merges(repo, session, deadline=deadline), deadline=deadline)
        return {"decision": "block", "reason": R.describe(prs, cfg)} if prs else None
    if event == "SessionEnd":
        # Codex gives SessionEnd at most 3 seconds: no fetch
        prs = R.unwritten(repo, cfg, R.recorded_merges(repo, session, deadline=deadline), fetch=False, deadline=deadline)
        if prs:
            R.remember_unwritten(repo, session, prs, "codex", deadline=deadline)
    return None


def _cursor(data: dict[str, Any], repo: Path, cfg: Config, cwd: Path, event: str, deadline: float) -> dict[str, Any]:
    session = _session_id(data, "conversation_id", "session_id")
    cid = _call_id(data)
    if event == "preToolUse":
        tool_name = str(data.get("tool_name") or "")
        cmd = _command(data) if tool_name in _CURSOR_SHELL_TOOLS else ""
        # Cursor only displays `user_message` on deny, never on allow, so do not consume the fail-open notice here.
        deny, _ = _check_pre_tool(
            data,
            repo,
            cfg,
            cwd,
            session,
            tool_name,
            cmd,
            _CURSOR_WRITE_TOOLS,
            _CURSOR_SHELL_TOOLS,
            emit_notice=False,
            deadline=deadline,
        )
        if deny:
            return {
                "permission": "deny",
                "user_message": "Blocked until this session runs `trail recall`.",
                "agent_message": DENY_REASON,
            }
        return {"permission": "allow"}
    if event == "beforeShellExecution":
        cmd = _command(data)
        deny, _ = _check_pre_tool(
            data, repo, cfg, cwd, session, "Shell", cmd, set(), {"Shell"}, emit_notice=False, deadline=deadline
        )
        if deny:
            return {
                "permission": "deny",
                "user_message": "Blocked until this session runs `trail recall`.",
                "agent_message": DENY_REASON,
            }
        if session and cid and cmd:
            R.record_pending_cwd(session, cid, cmd, cwd)
        return {"permission": "allow"}
    if event == "afterShellExecution":
        cmd = _command(data)
        raw_cwd = data.get("cwd")
        post_cwd: Path | None
        if isinstance(raw_cwd, str) and raw_cwd.strip():
            post_cwd = Path(raw_cwd).resolve()
        else:
            # No cwd on afterShellExecution: tie only when there is a single unambiguous pending
            # pre-hook entry with the exact same command text in this conversation & generation.
            post_cwd = R.pop_pending_cwd(session, cid, cmd)
        _record_shell_post(data, repo, post_cwd, session, cmd, agent="cursor", emit_notice=False, deadline=deadline)
        return {}
    if not cfg.found:
        return {}
    if event == "sessionStart":
        ctx = _start_context(repo, cfg, include_digest=True, earlier=True, deadline=deadline)
        notice = ""
        if cfg.require_recall:
            if not session:
                notice = _fail_open_notice("no_session", repo, session, deadline=deadline)
            elif not R.can_store_recall(repo, session, deadline=deadline):
                notice = _fail_open_notice("unwritable", repo, session, deadline=deadline)
        if notice:
            ctx = f"{ctx}\n\n{notice}" if ctx else notice
        return {"additional_context": ctx} if ctx else {}
    if event == "stop":
        if int(data.get("loop_count") or 0) > 0:
            return {}
        prs = R.unwritten(repo, cfg, R.recorded_merges(repo, session, deadline=deadline), deadline=deadline)
        return {"followup_message": R.describe(prs, cfg)} if prs else {}
    if event == "sessionEnd":
        prs = R.unwritten(repo, cfg, R.recorded_merges(repo, session, deadline=deadline), fetch=False, deadline=deadline)
        if prs:
            R.remember_unwritten(repo, session, prs, "cursor", deadline=deadline)
    return {}


def _gemini(data: dict[str, Any], repo: Path, cfg: Config, cwd: Path, event: str, deadline: float) -> dict[str, Any]:
    session = _session_id(data, "session_id")
    if event == "BeforeTool":
        tool_name = str(data.get("tool_name") or "")
        cmd = _command(data) if tool_name in _GEMINI_SHELL_TOOLS else ""
        deny, notice = _check_pre_tool(
            data, repo, cfg, cwd, session, tool_name, cmd, _GEMINI_WRITE_TOOLS, _GEMINI_SHELL_TOOLS, deadline=deadline
        )
        if deny:
            return {"decision": "deny", "reason": DENY_REASON}
        return {"systemMessage": notice} if notice else {}
    if event == "AfterTool":
        notice = _record_shell_post(data, repo, cwd, session, _command(data), agent="gemini", emit_notice=True, deadline=deadline)
        return {"systemMessage": notice} if notice else {}
    if not cfg.found:
        return {}
    if event == "SessionStart":
        source = str(data.get("source") or "")
        is_startup = source in ("", "startup")
        include_digest = source != "resume"
        ctx = _start_context(
            repo,
            cfg,
            include_digest=include_digest,
            earlier=is_startup,
            session_prs_fn=(
                (lambda: R.unwritten(repo, cfg, R.recorded_merges(repo, session, deadline=deadline), deadline=deadline))
                if not is_startup
                else None
            ),
            deadline=deadline,
        )
        return {"hookSpecificOutput": {"additionalContext": ctx}} if ctx else {}
    if event == "SessionEnd":
        prs = R.unwritten(repo, cfg, R.recorded_merges(repo, session, deadline=deadline), fetch=False, deadline=deadline)
        if prs:
            R.remember_unwritten(repo, session, prs, "gemini", deadline=deadline)
    return {}


def _antigravity(data: dict[str, Any], repo: Path, cfg: Config, cwd: Path, event: str, deadline: float) -> dict[str, Any]:
    session = _session_id(data, "conversationId", "session_id")
    if event == "PreToolUse":
        tc = data.get("toolCall")
        tool_name = str(tc.get("name") or "") if isinstance(tc, dict) else str(data.get("tool_name") or "")
        cmd = _command(data) if tool_name in _ANTIGRAVITY_SHELL_TOOLS else ""
        deny, notice = _check_pre_tool(
            data, repo, cfg, cwd, session, tool_name, cmd, _ANTIGRAVITY_WRITE_TOOLS, _ANTIGRAVITY_SHELL_TOOLS, deadline=deadline
        )
        if deny:
            return {"decision": "deny", "reason": DENY_REASON}
        return {"decision": "allow", "reason": notice} if notice else {}
    if event == "PostToolUse":
        _record_shell_post(data, repo, cwd, session, _command(data), agent="antigravity", emit_notice=False, deadline=deadline)
        return {}
    if not cfg.found:
        return {}
    if event == "SessionStart":
        ctx = _start_context(repo, cfg, include_digest=True, earlier=True, deadline=deadline)
        return {"injectSteps": [{"systemMessage": {"systemMessage": ctx}}]} if ctx else {}
    if event == "Stop":
        if data.get("continuationActive"):
            return {}
        prs = R.unwritten(repo, cfg, R.recorded_merges(repo, session, deadline=deadline), deadline=deadline)
        return {"decision": "continue", "reason": R.describe(prs, cfg)} if prs else {}
    return {}


def _repo(data: dict[str, Any]) -> Path:
    """Resolve the active working directory: prefer explicit `cwd` over multi-root workspace lists."""
    raw_cwd = data.get("cwd")
    if isinstance(raw_cwd, str) and raw_cwd.strip():
        return Path(raw_cwd)
    for key in ("workspace_roots", "workspacePaths"):
        roots = data.get(key)
        if isinstance(roots, list) and roots:
            return Path(str(roots[0]))
    for var in ("CLAUDE_PROJECT_DIR", "CURSOR_PROJECT_DIR"):
        if os.environ.get(var):
            return Path(os.environ[var])
    return Path(".")


def _cursor_fallback(data: dict[str, Any]) -> dict[str, Any]:
    if str(data.get("hook_event_name") or "") in _CURSOR_PERM_EVENTS:
        return {"permission": "allow"}
    return {}


def main(agent: str = "claude") -> int:
    always_json = agent in JSON_AGENTS
    data: dict[str, Any] = {}
    try:
        parsed = json.load(sys.stdin)
        if isinstance(parsed, dict):
            data = parsed
        out = handle(data, _repo(data), agent=agent)
        if out is not None and (out or always_json):
            print(json.dumps(out))
        elif always_json:
            print(json.dumps(_cursor_fallback(data) if agent == "cursor" else {}))
    except Exception:  # a hook never breaks the session
        if always_json:
            print(json.dumps(_cursor_fallback(data) if agent == "cursor" else {}))
        return 0
    return 0
