"""Session and tool hooks for coding agents: enforce reading the trail before edits, inject a
bounded lesson digest at session start, and remind when a merged pull request has no event.

    trail hook --agent claude       Claude Code (the plugin's hooks/hooks.json): PreToolUse,
                                    Stop, PreCompact, SessionStart, SessionEnd.
    trail hook --agent codex        Codex (.codex/hooks.json): PreToolUse, PostToolUse, Stop,
                                    SessionStart, SessionEnd.
    trail hook --agent cursor       Cursor (.cursor/hooks.json): preToolUse,
                                    beforeShellExecution, afterShellExecution, stop,
                                    sessionStart, sessionEnd.
    trail hook --agent gemini       Gemini CLI (.gemini/settings.json): SessionStart,
                                    BeforeTool, AfterTool, SessionEnd.
    trail hook --agent antigravity  Antigravity (.agents/hooks.json): SessionStart,
                                    PreToolUse, PostToolUse, Stop.

It does nothing in a repository with no .trail.toml. It never fails the session: any error
prints nothing (Cursor/Gemini/Antigravity: `{}`) and exits 0, every git call has a timeout,
and every invocation runs under an overall deadline (hooks.timeout, default 5 s).
"""

from __future__ import annotations

import json
import os
import re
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

DENY_REASON = (
    'Trail: run `trail recall "<words about your task>"` before changing files or running write commands in this repository.'
)

# Tool names that directly mutate files, per provider (all checked case-insensitively where needed).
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

_RECALL_CMD_RE = re.compile(
    r"(?:^|[;&|(\n])\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*"
    r"(?:(?:uv|uvx)\s+(?:[^\n;&|]*?\s+)?)?"
    r"(?:(?:[^\s;&|]*?/)?(?:trail|agent-trail)|python3?\s+-m\s+agent_trail)"
    r"(?:\s+--root(?:=|\s+)\S+)?\s+recall(?:\s|$|[;&|)])"
)

_SAFE_REDIRECT_RE = re.compile(r"(?:\d*>>?&(?:\d+|-)|2>>?\s*/dev/null|\d*>>?\s*/dev/null)")
_WRITE_REDIRECT_RE = re.compile(r"(?:^|[^<])(?:>>?|&>|&>>|\|>)(?!&)")
_WRITE_CMD_RE = re.compile(
    r"(?:^|[;&|(\n])\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*(?:sudo\s+|env\s+|command\s+|xargs(?:\s+-\S+)*\s+)*"
    r"(?:rm|mv|cp|mkdir|rmdir|touch|chmod|chown|ln|install|truncate|dd|tee|patch|apply_patch|sponge)\b"
)
_INPLACE_EDIT_RE = re.compile(
    r"(?:^|[;&|(\n])\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*"
    r"(?:sed|perl|awk|gawk|ruby)\b[^\n;&|]*?(?:\s-i\b|\s-i[^\s;&|]+|\s--in-place\b)"
)
_GIT_WRITE_RE = re.compile(
    r"(?:^|[;&|(\n])\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*"
    r"git(?:\s+(?:-[Cc]\s+\S+|--git-dir(?:=|\s+)\S+|--work-tree(?:=|\s+)\S+|--no-pager))*\s+"
    r"(?:add|commit|rm|mv|checkout|switch|restore|reset|clean|apply|am|merge|rebase|cherry-pick|revert|stash|tag|push|pull|init|clone)\b"
)
_INLINE_SCRIPT_RE = re.compile(
    r"(?:^|[;&|(\n])\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*(?:python3?|node|ruby|perl)\b[^\n;&|]*?\s-[ce]\s"
)
_INLINE_WRITE_HINT_RE = re.compile(
    r"(?:\bopen\s*\([^)]*['\"][wax+]|\bwrite_text\b|\bwrite_bytes\b|\bwriteFile(?:Sync)?\b|"
    r"\bappendFile(?:Sync)?\b|\bunlink(?:Sync)?\b|\brmtree\b|\bmkdir(?:Sync)?\b|\brename(?:Sync)?\b|"
    r"\bFile\.write\b|\btruncate\b)"
)


def _strip_quotes(cmd: str) -> str:
    """Replace single- and double-quoted segments with spaces so quoted text isn't misread as shell syntax."""
    out: list[str] = []
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if ch == "'":
            out.append(" ")
            i += 1
            while i < n and cmd[i] != "'":
                i += 1
            i += 1
        elif ch == '"':
            out.append(" ")
            i += 1
            while i < n and cmd[i] != '"':
                if cmd[i] == "\\" and i + 1 < n:
                    i += 2
                else:
                    i += 1
            i += 1
        elif ch == "\\" and i + 1 < n:
            out.append(" ")
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def is_recall_command(cmd: str) -> bool:
    """True when a shell command invokes `trail recall`."""
    return bool(cmd and _RECALL_CMD_RE.search(cmd))


def is_writing_shell(cmd: str) -> bool:
    """True when a shell command writes files or mutates repository state."""
    if not cmd or not cmd.strip():
        return False
    unquoted = _strip_quotes(cmd)
    cleaned = _SAFE_REDIRECT_RE.sub(" ", unquoted)
    if _WRITE_REDIRECT_RE.search(cleaned):
        return True
    if _WRITE_CMD_RE.search(cleaned) or _INPLACE_EDIT_RE.search(cleaned) or _GIT_WRITE_RE.search(cleaned):
        return True
    return bool(_INLINE_SCRIPT_RE.search(cleaned) and _INLINE_WRITE_HINT_RE.search(cmd))


# ---- Claude Code: the transcript -------------------------------------------------------


def transcripts(transcript: Path) -> list[Path]:
    out = [transcript] if transcript.is_file() else []
    sub = transcript.with_suffix("") / "subagents"
    if sub.is_dir():
        out += sorted(sub.glob("*.jsonl"))
    return out


def _transcript_commands(paths: list[Path], deadline: float | None = None) -> list[str]:
    cmds: list[str] = []
    for p in paths:
        if deadline is not None and time.monotonic() >= deadline:
            break
        try:
            with p.open(encoding="utf-8", errors="replace") as f:
                for line in f:
                    if '"tool_use"' not in line:
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    for block in (rec.get("message") or {}).get("content") or []:
                        if isinstance(block, dict) and block.get("type") == "tool_use":
                            cmd = str((block.get("input") or {}).get("command", ""))
                            if cmd:
                                cmds.append(cmd)
        except OSError:
            continue
    return cmds


def merge_commands(paths: list[Path], deadline: float | None = None) -> set[int]:
    """Pull request numbers the session (or its subagents) ran `gh pr merge` on."""
    found: set[int] = set()
    for cmd in _transcript_commands(paths, deadline=deadline):
        if "gh pr merge" in cmd:
            found |= R.merge_numbers(cmd)
    return found


def transcript_has_recall(paths: list[Path], deadline: float | None = None) -> bool:
    """True when the session transcript already contains a clean `trail recall` command."""
    return any(is_recall_command(cmd) and not is_writing_shell(cmd) for cmd in _transcript_commands(paths, deadline=deadline))


# ---- SessionStart context & capped reminders -------------------------------------------


def _recall_instruction() -> str:
    return (
        f"Trail: this repository has an agent trail ({config_mod.CONFIG_NAME}). "
        'Before changing anything, run `trail recall "<words about your task>"` to read the '
        "relevant lessons, and run it again whenever your work moves into a new area."
    )


def _format_earlier_reminder(left: list[tuple[str, list[int]]], limit: int) -> str:
    """Format earlier-session unwritten PRs within `limit` characters, never cutting mid-PR."""
    if limit <= 0 or not left:
        return ""
    prefix = "Trail: earlier sessions merged pull requests with no trail event: "
    suffix = ". Write their events from the PRs and their diffs if this session has the context."
    if len(prefix) + len(suffix) >= limit:
        return ""
    rows = [f"{', '.join('#' + str(n) for n in prs)} (session {s})" for s, prs in left]
    kept: list[str] = []
    used = len(prefix) + len(suffix)
    total = len(rows)
    for row in rows:
        sep = "; " if kept else ""
        rem = total - len(kept) - 1
        more = f"; (+{rem} more)" if rem > 0 else ""
        if used + len(sep) + len(row) + len(more) <= limit:
            kept.append(row)
            used += len(sep) + len(row)
        else:
            break
    if not kept:
        # Try keeping just the first session's PR numbers that fit.
        first_s, first_prs = left[0]
        pr_tokens: list[str] = []
        base = len(prefix) + len(suffix) + len(f" (session {first_s})")
        for n in first_prs:
            tok = f"#{n}"
            sep = ", " if pr_tokens else ""
            more = f" (+{total} more)"
            if base + sum(len(t) for t in pr_tokens) + max(0, len(pr_tokens) - 1) * 2 + len(sep) + len(tok) + len(more) <= limit:
                pr_tokens.append(tok)
            else:
                break
        if not pr_tokens:
            return ""
        omitted_prs = sum(len(p) for _, p in left) - len(pr_tokens)
        more_tail = f" (+{omitted_prs} more)" if omitted_prs > 0 else ""
        return f"{prefix}{', '.join(pr_tokens)} (session {first_s}){more_tail}{suffix}"
    omitted = total - len(kept)
    more_tail = f"; (+{omitted} more)" if omitted > 0 else ""
    return f"{prefix}{'; '.join(kept)}{more_tail}{suffix}"


def _format_session_reminder(prs: list[int], cfg: Config, limit: int) -> str:
    """Format this session's unwritten PRs within `limit` characters, never cutting mid-PR."""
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
    used = len(prefix) + len(suffix)
    total = len(prs)
    for n in prs:
        tok = f"#{n}"
        sep = ", " if kept else ""
        rem = total - len(kept) - 1
        more = f" (+{rem} more)" if rem > 0 else ""
        if used + len(sep) + len(tok) + len(more) <= limit:
            kept.append(tok)
            used += len(sep) + len(tok)
        else:
            break
    if not kept:
        return ""
    omitted = total - len(kept)
    more_tail = f" (+{omitted} more)" if omitted > 0 else ""
    return f"{prefix}{', '.join(kept)}{more_tail}{suffix}"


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


# ---- tool-use helpers -----------------------------------------------------------------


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


def _check_pre_tool(
    repo: Path,
    cfg: Config,
    session: str,
    tool_name: str,
    cmd: str,
    write_tools: set[str],
    shell_tools: set[str],
    *,
    transcript_paths: list[Path] | None = None,
    deadline: float | None = None,
) -> bool:
    """True if the tool call should be DENIED until this session runs `trail recall`.

    Also records a clean `trail recall` shell call in the session state dir.
    """
    is_shell = tool_name in shell_tools
    if is_shell and is_recall_command(cmd) and not is_writing_shell(cmd):
        try:
            R.record_recall(repo, session, deadline=deadline)
        except OSError:
            pass
        return False
    if not cfg.require_recall:
        return False
    needs_recall = tool_name in write_tools or (is_shell and is_writing_shell(cmd))
    if not needs_recall:
        return False
    if R.has_recalled(repo, session, deadline=deadline):
        return False
    if transcript_paths and transcript_has_recall(transcript_paths, deadline=deadline):
        try:
            R.record_recall(repo, session, deadline=deadline)
        except OSError:
            pass
        return False
    return True


def _record_shell_post(repo: Path, session: str, cmd: str, deadline: float | None = None) -> None:
    """Record `gh pr merge` and clean `trail recall` from a completed shell command."""
    if not cmd:
        return
    merges = R.merge_numbers(cmd)
    if merges:
        try:
            R.record_merges(repo, session, merges, deadline=deadline)
        except OSError:
            pass
    if is_recall_command(cmd) and not is_writing_shell(cmd):
        try:
            R.record_recall(repo, session, deadline=deadline)
        except OSError:
            pass


# ---- per-agent handlers ---------------------------------------------------------------


def handle(
    data: dict[str, Any],
    repo: Path,
    cfg: Config | None = None,
    agent: str = "claude",
    *,
    deadline: float | None = None,
) -> dict[str, Any] | None:
    if cfg is None:
        root = config_mod.find_root(repo)
        cfg = config_mod.load(root)
        repo = root
    if not cfg.found:
        return None  # not a trail repository
    event = str(data.get("hook_event_name") or data.get("hookEventName") or "")
    if deadline is None:
        budget = min(float(cfg.timeout), 2.0) if (agent == "codex" and event == "SessionEnd") else float(cfg.timeout)
        deadline = time.monotonic() + budget
    if agent == "claude":
        return _claude(data, repo, cfg, event, deadline)
    if agent == "codex":
        return _codex(data, repo, cfg, event, deadline)
    if agent == "cursor":
        return _cursor(data, repo, cfg, event, deadline)
    if agent == "gemini":
        return _gemini(data, repo, cfg, event, deadline)
    if agent == "antigravity":
        return _antigravity(data, repo, cfg, event, deadline)
    return None


def _claude(data: dict[str, Any], repo: Path, cfg: Config, event: str, deadline: float) -> dict[str, Any] | None:
    session = str(data.get("session_id", ""))
    tp = str(data.get("transcript_path", ""))
    if event == "PreToolUse":
        tool_name = str(data.get("tool_name", ""))
        cmd = _command(data) if tool_name == "Bash" else ""
        tpaths = transcripts(Path(tp)) if tp else None
        if _check_pre_tool(
            repo,
            cfg,
            session,
            tool_name,
            cmd,
            _CLAUDE_WRITE_TOOLS,
            {"Bash"},
            transcript_paths=tpaths,
            deadline=deadline,
        ):
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": DENY_REASON,
                }
            }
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


def _codex(data: dict[str, Any], repo: Path, cfg: Config, event: str, deadline: float) -> dict[str, Any] | None:
    session = str(data.get("session_id", ""))
    if event == "PreToolUse":
        tool_name = str(data.get("tool_name", ""))
        cmd = _command(data) if tool_name in _CODEX_SHELL_TOOLS else ""
        if _check_pre_tool(repo, cfg, session, tool_name, cmd, _CODEX_WRITE_TOOLS, _CODEX_SHELL_TOOLS, deadline=deadline):
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": DENY_REASON,
                }
            }
        return None
    if event == "PostToolUse":
        _record_shell_post(repo, session, _command(data), deadline=deadline)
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


def _cursor(data: dict[str, Any], repo: Path, cfg: Config, event: str, deadline: float) -> dict[str, Any]:
    session = str(data.get("conversation_id") or data.get("session_id") or "")
    if event == "preToolUse":
        tool_name = str(data.get("tool_name", ""))
        cmd = _command(data) if tool_name in _CURSOR_SHELL_TOOLS else ""
        if _check_pre_tool(repo, cfg, session, tool_name, cmd, _CURSOR_WRITE_TOOLS, _CURSOR_SHELL_TOOLS, deadline=deadline):
            return {
                "permission": "deny",
                "user_message": "Blocked until this session runs `trail recall`.",
                "agent_message": DENY_REASON,
            }
        return {}
    if event == "beforeShellExecution":
        cmd = _command(data)
        if _check_pre_tool(repo, cfg, session, "Shell", cmd, set(), {"Shell"}, deadline=deadline):
            return {
                "permission": "deny",
                "user_message": "Blocked until this session runs `trail recall`.",
                "agent_message": DENY_REASON,
            }
        return {}
    if event == "afterShellExecution":
        _record_shell_post(repo, session, _command(data), deadline=deadline)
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


def _gemini(data: dict[str, Any], repo: Path, cfg: Config, event: str, deadline: float) -> dict[str, Any]:
    session = str(data.get("session_id", ""))
    if event == "BeforeTool":
        tool_name = str(data.get("tool_name", ""))
        cmd = _command(data) if tool_name in _GEMINI_SHELL_TOOLS else ""
        if _check_pre_tool(repo, cfg, session, tool_name, cmd, _GEMINI_WRITE_TOOLS, _GEMINI_SHELL_TOOLS, deadline=deadline):
            return {"decision": "deny", "reason": DENY_REASON}
        return {}
    if event == "AfterTool":
        _record_shell_post(repo, session, _command(data), deadline=deadline)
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


def _antigravity(data: dict[str, Any], repo: Path, cfg: Config, event: str, deadline: float) -> dict[str, Any]:
    session = str(data.get("conversationId") or data.get("session_id") or "")
    if event == "PreToolUse":
        tc = data.get("toolCall")
        tool_name = str(tc.get("name", "")) if isinstance(tc, dict) else str(data.get("tool_name", ""))
        cmd = _command(data) if tool_name in _ANTIGRAVITY_SHELL_TOOLS else ""
        if _check_pre_tool(
            repo, cfg, session, tool_name, cmd, _ANTIGRAVITY_WRITE_TOOLS, _ANTIGRAVITY_SHELL_TOOLS, deadline=deadline
        ):
            return {"decision": "deny", "reason": DENY_REASON}
        return {}
    if event == "PostToolUse":
        _record_shell_post(repo, session, _command(data), deadline=deadline)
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
    for key in ("workspace_roots", "workspacePaths"):
        roots = data.get(key)
        if isinstance(roots, list) and roots:
            return Path(str(roots[0]))
    for var in ("CLAUDE_PROJECT_DIR", "CURSOR_PROJECT_DIR"):
        if os.environ.get(var):
            return Path(os.environ[var])
    return Path(str(data.get("cwd") or "."))


def main(agent: str = "claude") -> int:
    always_json = agent in JSON_AGENTS
    try:
        data = json.load(sys.stdin)
        if not isinstance(data, dict):
            data = {}
        out = handle(data, _repo(data), agent=agent)
        if out is not None and (out or always_json):
            print(json.dumps(out))
        elif always_json:
            print("{}")
    except Exception:  # a hook never breaks the session
        if always_json:
            print("{}")
        return 0
    return 0
