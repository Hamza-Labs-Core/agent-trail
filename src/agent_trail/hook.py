"""Session and tool hooks for coding agents: enforce reading the trail before edits, inject a
bounded lesson digest at session start, and remind when a merged pull request has no event.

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

Recall is credited ONLY after a completed, successful topical `trail recall "<words>"` (a
successful topical search with zero matches counts; overview-only `trail recall` / `trail
recall ""`, failed, or cancelled recalls do not), and ONLY to the repository that the recall
actually read. Before recall, shell commands follow a conservative read-only allowlist. If
tracking state cannot be written or no session id is provided, enforcement fails open and
emits a one-time notice.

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

# Tool names that directly mutate files, per provider.
_CLAUDE_WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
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
_NONZERO_EXIT_TEXT_RE = re.compile(r"(?i)(?:process exited with code|exited with status|exit code:?)\s*[1-9]\d*")
_PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Update|Add|Delete) File:\s*(.+?)\s*$|^\*\*\* Move to:\s*(.+?)\s*$", re.M)

# ---- Conservative read-only shell allowlist (used before recall) ----------------------

_SAFE_REDIRECT_RE = re.compile(r"(?:\d*>>?&(?:\d+|-)|(?:\d*)?>>?\s*/dev/null)")
_ANY_REDIRECT_RE = re.compile(r"(?:>>?|&>|&>>|\|>|<>|<<)")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")

_READONLY_SIMPLE_CMDS = {
    "cd",
    "pushd",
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
    "date",
    "printenv",
    "test",
    "[",
    "ls",
    "ll",
    "dir",
    "tree",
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
    "less",
    "more",
    "bat",
    "cut",
    "tr",
    "uniq",
    "comm",
    "diff",
    "cmp",
    "jq",
    "yq",
    "strings",
    "hexdump",
    "xxd",
    "od",
    "shasum",
    "sha256sum",
    "md5",
    "md5sum",
    "cksum",
    "grep",
    "egrep",
    "fgrep",
    "rg",
    "ag",
    "ack",
    "fd",
    "fdfind",
    "locate",
    "pytest",
    "mypy",
    "jest",
    "vitest",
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
    "symbolic-ref",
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


def _split_shell_segments(cmd: str) -> list[str] | None:
    """Split a shell command on `&&`, `||`, `;`, `|`, and newlines outside quotes."""
    segs: list[str] = []
    buf: list[str] = []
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
        if ch in ";\n|&":
            if ch in "|&" and i + 1 < n and cmd[i + 1] == ch:
                i += 2
            elif ch == "&":
                # Backgrounding `&` is not a clean read-only chain.
                return None
            else:
                i += 1
            seg = "".join(buf).strip()
            if seg:
                segs.append(seg)
            buf = []
            continue
        buf.append(ch)
        i += 1
    if in_single or in_double:
        return None
    tail = "".join(buf).strip()
    if tail:
        segs.append(tail)
    return segs


def _strip_wrappers(tokens: list[str]) -> list[str]:
    """Strip leading env assignments and read-only wrappers (`env`, `command`, `time`)."""
    t = list(tokens)
    while t:
        if _ENV_ASSIGN_RE.match(t[0]):
            t.pop(0)
        elif t[0] in ("command", "time"):
            t.pop(0)
            while t and t[0].startswith("-"):
                t.pop(0)
        elif t[0] == "env":
            t.pop(0)
            while t:
                if t[0] in ("-C", "-u") and len(t) >= 2:
                    t = t[2:]
                elif t[0].startswith("-") or _ENV_ASSIGN_RE.match(t[0]):
                    t.pop(0)
                else:
                    break
        else:
            break
    return t


def _strip_safe_redirects(tokens: list[str]) -> list[str]:
    """Remove benign `/dev/null` and fd redirection tokens so subcommand checks see real args."""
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


def _is_readonly_git(args: list[str]) -> bool:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        flag = args[i]
        if flag in ("-C", "-c", "--git-dir", "--work-tree", "--namespace"):
            i += 2
        else:
            i += 1
    if i >= len(args):
        return True  # `git --version` / `git --help`
    sub = args[i]
    rest = args[i + 1 :]
    if sub in _GIT_READONLY_SUBS:
        return True
    if sub == "branch":
        bad = {"-d", "-D", "-m", "-M", "-c", "-C", "-f", "--delete", "--move", "--copy", "--force", "--set-upstream-to"}
        if any(a in bad for a in rest):
            return False
        # Listing flags only; disallow bare positional arg that creates a branch unless --list is set.
        if "--list" in rest or "-l" in rest:
            return True
        return all(a.startswith("-") for a in rest)
    if sub == "tag":
        return not rest or any(a in ("-l", "--list") or a.startswith("--list=") for a in rest)
    if sub == "worktree":
        return bool(rest) and rest[0] == "list"
    if sub == "remote":
        return not rest or rest[0] in ("-v", "--verbose", "show", "get-url")
    if sub == "stash":
        return bool(rest) and rest[0] in ("list", "show")
    if sub == "config":
        return any(a in ("--get", "--get-all", "--list", "-l") for a in rest) and not any(
            a in ("--unset", "--unset-all", "--add", "--replace-all") for a in rest
        )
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
        return not any(a == "--set" or a.startswith("--set=") for a in rest)
    return False


def _is_readonly_tokens(tokens: list[str]) -> bool:
    tokens = _strip_safe_redirects(_strip_wrappers(tokens))
    if not tokens:
        return True
    prog = Path(tokens[0]).name
    args = tokens[1:]
    if prog in _READONLY_SIMPLE_CMDS:
        return True
    if prog == "sort":
        return not any(a == "-o" or a.startswith(("-o", "--output")) for a in args)
    if prog == "sed":
        return not any(a == "-i" or a.startswith("-i") or a.startswith("--in-place") for a in args)
    if prog in ("awk", "gawk"):
        if any(a == "-i" or a.startswith("-i") for a in args):
            return False
        joined = " ".join(args)
        return ">" not in joined and "system(" not in joined
    if prog == "find":
        return not any(a in _FIND_WRITE_FLAGS for a in args)
    if prog == "git":
        return _is_readonly_git(args)
    if prog == "gh":
        return _is_readonly_gh(args)
    if prog in ("trail", "agent-trail"):
        return _is_readonly_trail(args)
    if prog in ("python", "python3"):
        if len(args) >= 2 and args[0] == "-m":
            mod = args[1]
            if mod == "agent_trail":
                return _is_readonly_trail(args[2:])
            if mod in ("pytest", "unittest", "mypy"):
                return True
        return False
    if prog == "ruff":
        if not args:
            return False
        if args[0] == "check":
            return not any(a == "--fix" or a.startswith("--fix") for a in args[1:])
        if args[0] == "format":
            return any(a in ("--check", "--diff") for a in args[1:])
        return False
    if prog == "cargo":
        if not args:
            return False
        if args[0] in ("test", "check"):
            return True
        if args[0] == "clippy":
            return "--fix" not in args[1:]
        return False
    if prog in ("npm", "pnpm", "yarn", "bun"):
        if not args:
            return False
        if args[0] == "test":
            return True
        return args[0] == "run" and len(args) >= 2 and args[1] in ("test", "typecheck", "lint", "check")
    if prog == "go":
        return bool(args) and args[0] in ("test", "vet")
    if prog == "uv":
        # Strip global uv flags before `run`.
        i = 0
        while i < len(args) and args[i].startswith("-"):
            if args[i] in ("--directory", "--project", "--python", "--config-file"):
                i += 2
            else:
                i += 1
        if i >= len(args) or args[i] != "run":
            return False
        j = i + 1
        while j < len(args) and args[j].startswith("-"):
            if args[j] in ("--group", "--with", "--python", "--directory", "--project", "--extra", "-p"):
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


def is_readonly_shell(cmd: str) -> bool:
    """Conservative read-only shell classifier used before a session has run `trail recall`.

    Allows only known read-only commands, `trail` read commands, and test runners; denies
    anything unclassified, any output redirection, heredoc, or command substitution.
    """
    if not cmd or not cmd.strip():
        return True
    if _has_unsafe_shell_syntax(cmd):
        return False
    segs = _split_shell_segments(cmd)
    if not segs:
        return False
    for seg in segs:
        s = seg.strip()
        while s.startswith("(") and s.endswith(")"):
            s = s[1:-1].strip()
        try:
            tokens = shlex.split(s)
        except ValueError:
            return False
        if not tokens or not _is_readonly_tokens(tokens):
            return False
    return True


# ---- Topical recall parsing & repo attribution ----------------------------------------


def _resolve_dir(base: Path, raw: str) -> Path | None:
    """Resolve a shell directory argument relative to `base`; None if it uses shell variables."""
    if not raw or "$" in raw or "`" in raw or raw == "-":
        return None
    p = Path(os.path.expanduser(raw))
    try:
        return p.resolve() if p.is_absolute() else (base / p).resolve()
    except OSError:
        return None


def _parse_topical_recall(tokens: list[str], cur_dir: Path) -> Path | None:
    """If `tokens` is a valid topical `trail recall <words>` command, return the target directory
    whose trail it reads; otherwise return None (overview-only, empty query, invalid flags, etc.)."""
    tokens = _strip_safe_redirects(_strip_wrappers(tokens))
    if not tokens:
        return None
    target_dir = cur_dir
    # Unwrap `uv [flags] run [flags]` or `uvx [flags]`.
    prog = Path(tokens[0]).name
    args = tokens[1:]
    if prog == "uv":
        i = 0
        while i < len(args) and args[i].startswith("-"):
            if args[i] == "--directory" and i + 1 < len(args):
                nxt = _resolve_dir(target_dir, args[i + 1])
                if nxt is None:
                    return None
                target_dir = nxt
                i += 2
            elif args[i].startswith("--directory="):
                nxt = _resolve_dir(target_dir, args[i].split("=", 1)[1])
                if nxt is None:
                    return None
                target_dir = nxt
                i += 1
            elif args[i] in ("--project", "--python", "--config-file"):
                i += 2
            else:
                i += 1
        if i >= len(args) or args[i] != "run":
            return None
        j = i + 1
        while j < len(args) and args[j].startswith("-"):
            if args[j] == "--directory" and j + 1 < len(args):
                nxt = _resolve_dir(target_dir, args[j + 1])
                if nxt is None:
                    return None
                target_dir = nxt
                j += 2
            elif args[j].startswith("--directory="):
                nxt = _resolve_dir(target_dir, args[j].split("=", 1)[1])
                if nxt is None:
                    return None
                target_dir = nxt
                j += 1
            elif args[j] in ("--group", "--with", "--python", "--project", "--extra", "-p"):
                j += 2
            elif args[j] == "--":
                j += 1
                break
            else:
                j += 1
        tokens = args[j:]
        if not tokens:
            return None
        prog = Path(tokens[0]).name
        args = tokens[1:]
    elif prog == "uvx":
        j = 0
        while j < len(args) and args[j].startswith("-"):
            if args[j] in ("--from", "--with", "--python", "-p"):
                j += 2
            else:
                j += 1
        tokens = args[j:]
        if not tokens:
            return None
        prog = Path(tokens[0]).name
        args = tokens[1:]

    if prog in ("python", "python3"):
        if len(args) < 2 or args[0] != "-m" or args[1] != "agent_trail":
            return None
        args = args[2:]
    elif prog not in ("trail", "agent-trail"):
        return None

    # Parse global `trail` options before `recall`.
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "--root" and i + 1 < len(args):
            nxt = _resolve_dir(target_dir, args[i + 1])
            if nxt is None:
                return None
            target_dir = nxt
            i += 2
        elif args[i].startswith("--root="):
            nxt = _resolve_dir(target_dir, args[i].split("=", 1)[1])
            if nxt is None:
                return None
            target_dir = nxt
            i += 1
        else:
            return None
    if i >= len(args) or args[i] != "recall":
        return None

    # Parse `recall` flags and require at least one non-empty query word.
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
            return None  # unknown flag or --help
        query_words.append(a)
        k += 1
    if not any(w.strip() for w in query_words):
        return None
    return config_mod.find_root(target_dir)


def recall_target_repo(cmd: str, default_cwd: Path) -> Path | None:
    """If `cmd` runs a clean, topical `trail recall <words>`, return the repo root it read."""
    if not cmd or not cmd.strip() or _has_unsafe_shell_syntax(cmd):
        return None
    segs = _split_shell_segments(cmd)
    if not segs:
        return None
    cur_dir = default_cwd.resolve()
    found: Path | None = None
    for seg in segs:
        s = seg.strip()
        while s.startswith("(") and s.endswith(")"):
            s = s[1:-1].strip()
        try:
            tokens = shlex.split(s)
        except ValueError:
            return None
        if not tokens:
            continue
        # Handle `env -C <dir> ...` changing directory for this segment.
        seg_dir = cur_dir
        if tokens[0] == "env":
            j = 1
            while j < len(tokens):
                if tokens[j] == "-C" and j + 1 < len(tokens):
                    nxt = _resolve_dir(seg_dir, tokens[j + 1])
                    if nxt is None:
                        return None
                    seg_dir = nxt
                    j += 2
                elif tokens[j] == "-u" and j + 1 < len(tokens):
                    j += 2
                elif tokens[j].startswith("-") or _ENV_ASSIGN_RE.match(tokens[j]):
                    j += 1
                else:
                    break
        stripped = _strip_wrappers(tokens)
        if not stripped:
            continue
        if stripped[0] in ("cd", "pushd"):
            if len(stripped) < 2:
                return None
            nxt = _resolve_dir(cur_dir, stripped[1])
            if nxt is None:
                return None
            cur_dir = nxt
            continue
        recalled = _parse_topical_recall(tokens, seg_dir)
        if recalled is not None:
            found = recalled
    return found


def _extract_response_text(data: dict[str, Any]) -> str:
    """Pull output text from a post-tool hook payload (Claude, Codex, Cursor, Gemini)."""
    parts: list[str] = []
    tr = data.get("tool_response")
    if isinstance(tr, str):
        parts.append(tr)
    elif isinstance(tr, dict):
        for key in ("stdout", "output", "content", "llmContent", "returnDisplay"):
            v = tr.get(key)
            if isinstance(v, str) and v:
                parts.append(v)
    out = data.get("output")
    if isinstance(out, str) and out:
        parts.append(out)
    return "\n".join(parts)


def _post_tool_recall_succeeded(data: dict[str, Any], agent: str) -> bool:
    """True when a post-tool hook payload indicates a completed, successful topical recall."""
    if data.get("error") or data.get("is_error") is True or data.get("isError") is True or data.get("interrupted") is True:
        return False
    status = str(data.get("status") or "").lower()
    if status in {"error", "failed", "failure", "cancelled", "canceled", "denied", "timeout", "interrupted"}:
        return False
    for key in ("exit_code", "exitCode", "return_code", "returnCode", "returncode"):
        val = data.get(key)
        if val is not None and val != 0:
            return False
    tr = data.get("tool_response")
    if isinstance(tr, dict):
        if tr.get("error") or tr.get("is_error") is True or tr.get("isError") is True or tr.get("interrupted") is True:
            return False
        for key in ("exit_code", "exitCode", "return_code", "returnCode", "returncode"):
            val = tr.get(key)
            if val is not None and val != 0:
                return False
    # Antigravity PostToolUse never receives tool stdout by spec; absent `error` means exit 0.
    if agent == "antigravity":
        return True
    text = _extract_response_text(data)
    if not text or _NONZERO_EXIT_TEXT_RE.search(text):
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


def transcript_has_recall_for_repo(
    paths: list[Path], target_repo: Path, default_cwd: Path, deadline: float | None = None
) -> bool:
    """True when the transcript has a completed, non-error topical `trail recall` that read `target_repo`."""
    want_key = R.repo_key(target_repo, deadline=deadline)
    uses: dict[str, tuple[str, Path]] = {}  # tool_use_id -> (command, cwd)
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
                    rec_cwd = Path(str(rec["cwd"])) if rec.get("cwd") else default_cwd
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
        if _NONZERO_EXIT_TEXT_RE.search(text) or not _RECALL_OUTPUT_RE.search(text):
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
    # Fallback: fit as many PR numbers from the first session as fit within `limit`.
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
        for key in ("input", "patch", "diff"):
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


def _shell_target_repos(cmd: str, default_repo: Path, cwd: Path) -> list[Path]:
    """Return default_repo plus any other repo roots entered via `cd` / `pushd` in `cmd`."""
    repos: list[Path] = [default_repo]
    segs = _split_shell_segments(cmd)
    if not segs:
        return repos
    cur_dir = cwd.resolve()
    for seg in segs:
        s = seg.strip()
        while s.startswith("(") and s.endswith(")"):
            s = s[1:-1].strip()
        try:
            tokens = _strip_wrappers(shlex.split(s))
        except ValueError:
            continue
        if len(tokens) >= 2 and tokens[0] in ("cd", "pushd"):
            nxt = _resolve_dir(cur_dir, tokens[1])
            if nxt is not None:
                cur_dir = nxt
                r = config_mod.find_root(cur_dir)
                if r not in repos:
                    repos.append(r)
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
    deadline: float | None = None,
) -> tuple[bool, str]:
    """Return `(deny, notice)`.

    - `deny=True` blocks the tool until this session completes a topical `trail recall` in the
      repository being modified.
    - `deny=False, notice="..."` fails open with a one-time notice when tracking cannot be
      stored or there is no session id.
    """
    is_shell = tool_name in shell_tools
    if is_shell:
        if is_readonly_shell(cmd):
            return False, ""
        shell_roots = _shell_target_repos(cmd, default_repo, cwd)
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
            return False, _fail_open_notice("no_session", target_repo, session, deadline=deadline)
        if R.has_recalled(target_repo, session, deadline=deadline):
            continue
        if transcript_paths and transcript_has_recall_for_repo(transcript_paths, target_repo, cwd, deadline=deadline):
            if not R.record_recall(target_repo, session, deadline=deadline):
                return False, _fail_open_notice("unwritable", target_repo, session, deadline=deadline)
            continue
        if not R.can_store_recall(target_repo, session, deadline=deadline):
            return False, _fail_open_notice("unwritable", target_repo, session, deadline=deadline)
        return True, ""
    return False, ""


def _record_shell_post(
    data: dict[str, Any],
    default_repo: Path,
    cwd: Path,
    session: str,
    cmd: str,
    agent: str,
    deadline: float | None = None,
) -> str:
    """Record `gh pr merge` and completed, successful topical `trail recall` from a shell tool.

    Returns a one-time fail-open warning if a valid recall succeeded but could not be stored.
    """
    if not cmd:
        return ""
    merges = R.merge_numbers(cmd)
    if merges and config_mod.load(default_repo).found:
        try:
            R.record_merges(default_repo, session, merges, deadline=deadline)
        except OSError:
            pass
    recalled_repo = recall_target_repo(cmd, cwd)
    if recalled_repo is None:
        return ""
    if not _post_tool_recall_succeeded(data, agent):
        return ""
    recalled_cfg = config_mod.load(recalled_repo)
    if not recalled_cfg.found:
        return ""
    if not session:
        return _fail_open_notice("no_session", recalled_repo, session, deadline=deadline)
    if not R.record_recall(recalled_repo, session, deadline=deadline):
        return _fail_open_notice("unwritable", recalled_repo, session, deadline=deadline)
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
    session = str(data.get("session_id", ""))
    tp = str(data.get("transcript_path", ""))
    if event == "PreToolUse":
        tool_name = str(data.get("tool_name", ""))
        cmd = _command(data) if tool_name == "Bash" else ""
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
            {"Bash"},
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
        notice = _record_shell_post(data, repo, cwd, session, _command(data), "claude", deadline=deadline)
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
    session = str(data.get("session_id", ""))
    if event == "PreToolUse":
        tool_name = str(data.get("tool_name", ""))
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
        notice = _record_shell_post(data, repo, cwd, session, _command(data), "codex", deadline=deadline)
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
    session = str(data.get("conversation_id") or data.get("session_id") or "")
    if event == "preToolUse":
        tool_name = str(data.get("tool_name", ""))
        cmd = _command(data) if tool_name in _CURSOR_SHELL_TOOLS else ""
        deny, notice = _check_pre_tool(
            data, repo, cfg, cwd, session, tool_name, cmd, _CURSOR_WRITE_TOOLS, _CURSOR_SHELL_TOOLS, deadline=deadline
        )
        if deny:
            return {
                "permission": "deny",
                "user_message": "Blocked until this session runs `trail recall`.",
                "agent_message": DENY_REASON,
            }
        return {"permission": "allow", "user_message": notice} if notice else {"permission": "allow"}
    if event == "beforeShellExecution":
        cmd = _command(data)
        deny, notice = _check_pre_tool(data, repo, cfg, cwd, session, "Shell", cmd, set(), {"Shell"}, deadline=deadline)
        if deny:
            return {
                "permission": "deny",
                "user_message": "Blocked until this session runs `trail recall`.",
                "agent_message": DENY_REASON,
            }
        return {"permission": "allow", "user_message": notice} if notice else {"permission": "allow"}
    if event == "afterShellExecution":
        _record_shell_post(data, repo, cwd, session, _command(data), "cursor", deadline=deadline)
        return {}
    if not cfg.found:
        return {}
    if event == "sessionStart":
        ctx = _start_context(repo, cfg, include_digest=True, earlier=True, deadline=deadline)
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
    session = str(data.get("session_id", ""))
    if event == "BeforeTool":
        tool_name = str(data.get("tool_name", ""))
        cmd = _command(data) if tool_name in _GEMINI_SHELL_TOOLS else ""
        deny, notice = _check_pre_tool(
            data, repo, cfg, cwd, session, tool_name, cmd, _GEMINI_WRITE_TOOLS, _GEMINI_SHELL_TOOLS, deadline=deadline
        )
        if deny:
            return {"decision": "deny", "reason": DENY_REASON}
        return {"systemMessage": notice} if notice else {}
    if event == "AfterTool":
        notice = _record_shell_post(data, repo, cwd, session, _command(data), "gemini", deadline=deadline)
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
    session = str(data.get("conversationId") or data.get("session_id") or "")
    if event == "PreToolUse":
        tc = data.get("toolCall")
        tool_name = str(tc.get("name", "")) if isinstance(tc, dict) else str(data.get("tool_name", ""))
        cmd = _command(data) if tool_name in _ANTIGRAVITY_SHELL_TOOLS else ""
        deny, notice = _check_pre_tool(
            data, repo, cfg, cwd, session, tool_name, cmd, _ANTIGRAVITY_WRITE_TOOLS, _ANTIGRAVITY_SHELL_TOOLS, deadline=deadline
        )
        if deny:
            return {"decision": "deny", "reason": DENY_REASON}
        return {"decision": "allow", "reason": notice} if notice else {}
    if event == "PostToolUse":
        _record_shell_post(data, repo, cwd, session, _command(data), "antigravity", deadline=deadline)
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
