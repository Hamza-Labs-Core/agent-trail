"""Every agent's integration: `trail remind` (the one question they all ask), the Codex and
Cursor hook adapters, `trail init --agent`, and the agent-neutral `agent:` field."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent_trail import config, core, hook, integrations, recall, remind
from agent_trail.cli import main
from conftest import GOOD, g, merge_pr, write

SRC = Path(__file__).resolve().parents[1] / "src"


@pytest.fixture(autouse=True)
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(remind, "STATE_DIR", tmp_path / "state")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    hook._WARNED_MEMORY.clear()
    return tmp_path / "state"


def _make_trail_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    g(path, "init", "-q", "-b", "main")
    g(path, "config", "user.email", "t@example.invalid")
    g(path, "config", "user.name", "t")
    write(path, ".trail.toml", "[hooks]\nrequire_recall = true\n")
    g(path, "add", "-A")
    g(path, "commit", "-qm", "init")
    return path


def origin(repo: Path) -> None:
    g(repo, "remote", "add", "origin", str(repo))
    g(repo, "fetch", "-q", "origin")


# ---- the event field ------------------------------------------------------------------


def test_agent_is_an_optional_free_text_field(mcfg: config.Config) -> None:
    for agent in ("claude-code", "codex", "Cursor 1.7", "my own agent"):
        _, errs = core.event_from(
            "docs/trail/events/0700-a.md", GOOD.replace("session: local_abc", f"session: s\nagent: {agent}"), mcfg
        )
        assert errs == [], (agent, errs)
    for bad in ("", "[a, b]", "42"):
        _, errs = core.event_from(
            "docs/trail/events/0700-a.md", GOOD.replace("session: local_abc", f"session: s\nagent: {bad}"), mcfg
        )
        assert any("agent names the agent" in e for e in errs), bad


# ---- remind ---------------------------------------------------------------------------


def test_merge_numbers() -> None:
    assert remind.merge_numbers("gh pr merge 702 --merge") == {702}
    assert remind.merge_numbers("gh pr merge --merge --delete-branch 703 && gh pr merge 704") == {703, 704}
    assert remind.merge_numbers("gh pr view 705") == set()
    assert remind.merge_numbers("gh pr merge --repo org/x 706") == {706}


def test_remind_for_given_prs_and_lately_merged_ones(repo: Path, cfg: config.Config) -> None:
    merge_pr(repo, 700, {"a.txt": "a"})
    merge_pr(repo, 701, {"b.txt": "b", "docs/trail/events/0701-b.md": GOOD.replace("700", "701")})
    merge_pr(repo, 702, {"docs/trail/events/0699-x.md": GOOD.replace("700", "699")})  # trail-only
    origin(repo)
    r = remind.remind(repo, cfg, {700, 701, 702, 12}, tags=False, fetch=False)
    assert r.prs == [700] and "#700" in r.text(cfg)
    r = remind.remind(repo, cfg, None, days=30, tags=False, fetch=False)
    assert [n for n, _, _ in r.recent] == [700]


def test_remind_lists_tags_with_no_snapshot(repo: Path, cfg: config.Config) -> None:
    merge_pr(repo, 700, {"a.txt": "a", "docs/trail/events/0700-a.md": GOOD})
    g(repo, "tag", "v0.4.0")
    origin(repo)
    r = remind.remind(repo, cfg, None, days=30, fetch=False)
    assert r.tags == ["v0.4.0"] and "v0.4.0" in r.text(cfg)


def test_remind_skips_tags_at_or_before_snapshots_after_tag(repo: Path) -> None:
    merge_pr(repo, 700, {"a.txt": "a", "docs/trail/events/0700-a.md": GOOD})
    g(repo, "tag", "v0.1.64")
    g(repo, "tag", "v0.1.65")
    write(repo, ".trail.toml", (repo / ".trail.toml").read_text() + '\n[snapshots]\nafter_tag = "v0.1.65"\n')
    g(repo, "commit", "-qam", "after_tag")
    origin(repo)
    cfg = config.load(repo)
    r = remind.remind(repo, cfg, None, days=30, fetch=False)
    assert r.tags == [] and not r
    g(repo, "tag", "v0.1.66")
    r = remind.remind(repo, cfg, None, days=30, fetch=False)
    assert r.tags == ["v0.1.66"] and "v0.1.66" in r.text(cfg)


def test_the_remind_command(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    merge_pr(repo, 700, {"a.txt": "a"})
    origin(repo)
    r = str(repo)
    assert main(["--root", r, "remind", "--no-fetch", "--no-tags", "--pr", "700"]) == 0
    assert "#700" in capsys.readouterr().out
    assert main(["--root", r, "remind", "--no-fetch", "--no-tags", "--pr", "700", "--strict"]) == 1
    capsys.readouterr()
    assert main(["--root", r, "remind", "--no-fetch", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [x["pr"] for x in out["recent"]] == [700] and out["tags"] == []
    write(repo, "docs/trail/events/0700-a.md", GOOD)  # written in the working tree (a worktree)
    assert main(["--root", r, "remind", "--no-fetch", "--strict"]) == 0
    assert "nothing missing" in capsys.readouterr().out


def test_remind_without_a_config_is_an_error(tmp_path: Path) -> None:
    g(tmp_path, "init", "-q")
    assert main(["--root", str(tmp_path), "remind"]) == 2


# ---- the Codex adapter ----------------------------------------------------------------


def codex(repo: Path, event: str, **kw: object) -> dict[str, object] | None:
    return hook.handle({"hook_event_name": event, "session_id": "cx1", "cwd": str(repo), **kw}, repo, agent="codex")


def test_codex_records_the_merge_and_blocks_its_stop_once(repo: Path) -> None:
    merge_pr(repo, 700, {"a.txt": "a"})
    origin(repo)
    assert codex(repo, "Stop") is None  # nothing merged yet
    assert codex(repo, "PostToolUse", tool_name="Bash", tool_input={"command": "gh pr merge 700 --merge"}) is None
    out = codex(repo, "Stop", stop_hook_active=False)
    assert out is not None and out["decision"] == "block" and "#700" in str(out["reason"])
    assert codex(repo, "Stop", stop_hook_active=True) is None
    resumed = codex(repo, "SessionStart", source="resume")
    assert resumed is not None and "#700" in str(resumed["hookSpecificOutput"])
    assert codex(repo, "SessionEnd") is None
    start = hook.handle({"hook_event_name": "SessionStart", "source": "startup", "session_id": "cx2"}, repo, agent="codex")
    assert start is not None and "#700" in str(start) and "cx1" in str(start)


def test_codex_is_quiet_once_the_event_exists(repo: Path) -> None:
    merge_pr(repo, 700, {"a.txt": "a"})
    origin(repo)
    codex(repo, "PostToolUse", tool_input={"command": "gh pr merge 700"})
    write(repo, "docs/trail/events/0700-a.md", GOOD)
    assert codex(repo, "Stop") is None


# ---- the Cursor adapter ---------------------------------------------------------------


def cursor(repo: Path, event: str, **kw: object) -> dict[str, object] | None:
    data = {"hook_event_name": event, "conversation_id": "cu1", "workspace_roots": [str(repo)], **kw}
    return hook.handle(data, repo, agent="cursor")


def test_cursor_records_the_merge_and_follows_up_once(repo: Path) -> None:
    merge_pr(repo, 700, {"a.txt": "a"})
    origin(repo)
    assert cursor(repo, "stop", status="completed", loop_count=0) == {}
    assert cursor(repo, "afterShellExecution", command="gh pr merge 700 --merge", output="", duration=5) == {}
    out = cursor(repo, "stop", status="completed", loop_count=0)
    assert out is not None and "#700" in str(out["followup_message"])
    assert cursor(repo, "stop", status="completed", loop_count=1) == {}
    assert cursor(repo, "sessionEnd") == {}
    start = cursor(repo, "sessionStart", session_id="x")
    assert start is not None and "#700" in str(start["additional_context"])


def test_cursor_hook_always_prints_json(repo: Path) -> None:
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    for stdin in ("not json", json.dumps({"hook_event_name": "stop", "workspace_roots": [str(repo)], "loop_count": 0})):
        r = subprocess.run(
            [sys.executable, "-m", "agent_trail", "hook", "--agent", "cursor"],
            input=stdin,
            env=env,
            capture_output=True,
            text=True,
        )
        assert r.returncode == 0 and json.loads(r.stdout) == {}


def test_hooks_do_nothing_outside_a_trail_repository(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    g(plain, "init", "-q")
    assert hook.handle({"hook_event_name": "Stop"}, plain, agent="codex") is None
    assert hook.handle({"hook_event_name": "SessionStart", "source": "startup"}, plain, agent="claude") is None
    assert hook.handle({"hook_event_name": "PreToolUse", "tool_name": "Edit"}, plain, agent="claude") is None
    assert hook.handle({"hook_event_name": "SessionStart", "source": "startup"}, plain, agent="codex") is None
    assert hook.handle({"hook_event_name": "stop"}, plain, agent="cursor") is None
    assert hook.handle({"hook_event_name": "sessionStart"}, plain, agent="cursor") is None
    assert hook.handle({"hook_event_name": "SessionStart", "source": "startup"}, plain, agent="gemini") is None
    assert hook.handle({"hookEventName": "SessionStart"}, plain, agent="antigravity") is None


def test_session_start_adds_recall_instruction_and_digest_for_all_hook_providers(repo: Path) -> None:
    write(repo, "docs/trail/events/0700-cache.md", GOOD)
    # Claude: startup and compact get digest; resume gets short rule without digest (item 9)
    for src in ("startup", "compact"):
        out = hook.handle({"hook_event_name": "SessionStart", "source": src, "transcript_path": ""}, repo, agent="claude")
        assert out is not None
        ctx = str(out["hookSpecificOutput"]["additionalContext"])
        assert "trail recall" in ctx and "before changing anything" in ctx.lower()
        assert "0700-cache" in ctx and "stale cache" in ctx
    resumed = hook.handle({"hook_event_name": "SessionStart", "source": "resume", "transcript_path": ""}, repo, agent="claude")
    assert resumed is not None
    rctx = str(resumed["hookSpecificOutput"]["additionalContext"])
    assert "trail recall" in rctx and "0700-cache" not in rctx

    # Codex: startup and compact get digest; resume omits digest
    for src in ("startup", "compact"):
        out = codex(repo, "SessionStart", source=src)
        assert out is not None
        ctx = str(out["hookSpecificOutput"]["additionalContext"])
        assert "trail recall" in ctx and "0700-cache" in ctx
    cx_resumed = codex(repo, "SessionStart", source="resume")
    assert cx_resumed is not None
    assert "trail recall" in str(cx_resumed["hookSpecificOutput"]["additionalContext"])
    assert "0700-cache" not in str(cx_resumed["hookSpecificOutput"]["additionalContext"])

    # Cursor: sessionStart returns additional_context
    cur = cursor(repo, "sessionStart", session_id="x")
    assert cur is not None
    cctx = str(cur["additional_context"])
    assert "trail recall" in cctx and "0700-cache" in cctx

    # Gemini CLI: SessionStart returns hookSpecificOutput.additionalContext; resume omits digest
    gem = hook.handle({"hook_event_name": "SessionStart", "source": "startup", "session_id": "g1"}, repo, agent="gemini")
    assert gem is not None
    gctx = str(gem["hookSpecificOutput"]["additionalContext"])
    assert "trail recall" in gctx and "0700-cache" in gctx
    gem_res = hook.handle({"hook_event_name": "SessionStart", "source": "resume", "session_id": "g1"}, repo, agent="gemini")
    assert gem_res is not None
    assert "trail recall" in str(gem_res["hookSpecificOutput"]["additionalContext"])
    assert "0700-cache" not in str(gem_res["hookSpecificOutput"]["additionalContext"])

    # Antigravity: SessionStart returns injectSteps with nested systemMessage
    agy = hook.handle(
        {"hookEventName": "SessionStart", "conversationId": "a1", "workspacePaths": [str(repo)]}, repo, agent="antigravity"
    )
    assert agy is not None
    actx = str(agy["injectSteps"][0]["systemMessage"]["systemMessage"])
    assert "trail recall" in actx and "0700-cache" in actx

    # Turning the digest off keeps the recall instruction and drops the digest across all providers
    write(repo, ".trail.toml", (repo / ".trail.toml").read_text() + "\n[hooks]\ndigest_chars = 0\n")
    for ag, ev_key, ev_val in (
        ("claude", "hook_event_name", "SessionStart"),
        ("codex", "hook_event_name", "SessionStart"),
        ("cursor", "hook_event_name", "sessionStart"),
        ("gemini", "hook_event_name", "SessionStart"),
        ("antigravity", "hookEventName", "SessionStart"),
    ):
        out = hook.handle({ev_key: ev_val, "source": "startup"}, repo, agent=ag)
        assert out is not None
        txt = json.dumps(out)
        assert "trail recall" in txt and "0700-cache" not in txt


def test_claude_session_start_after_compact_keeps_missing_event_reminder(repo: Path, tmp_path: Path) -> None:
    merge_pr(repo, 700, {"a.txt": "a"})
    origin(repo)
    write(repo, "docs/trail/events/0699-prior.md", GOOD.replace("700", "699"))
    t = tmp_path / "s.jsonl"
    t.write_text(json.dumps({"message": {"content": [{"type": "tool_use", "input": {"command": "gh pr merge 700"}}]}}) + "\n")
    out = hook.handle({"hook_event_name": "SessionStart", "source": "compact", "transcript_path": str(t)}, repo, agent="claude")
    assert out is not None
    ctx = str(out["hookSpecificOutput"]["additionalContext"])
    assert "trail recall" in ctx and "0699-prior" in ctx and "#700" in ctx


def test_session_start_isolates_malformed_utf8_and_part_failures(
    repo: Path, state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression (blocker 5): invalid UTF-8 or a failing digest/reminder must never drop the recall rule."""
    write(repo, "docs/trail/events/0700-good.md", GOOD)
    (repo / "docs/trail/events/0705-corrupt.md").write_bytes(b"\xff\xfe\x00not utf8")
    remind.remember_unwritten(repo, "old-sess", [9001], "claude")
    out = hook.handle({"hook_event_name": "SessionStart", "source": "startup"}, repo, agent="claude")
    assert out is not None
    ctx = str(out["hookSpecificOutput"]["additionalContext"])
    assert "trail recall" in ctx and "0700-good" in ctx and "#9001" in ctx

    # Even if digest raises, recall rule and reminder still go out.
    monkeypatch.setattr(recall, "digest", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("digest boom")))
    out2 = hook.handle({"hook_event_name": "SessionStart", "source": "startup"}, repo, agent="claude")
    assert out2 is not None
    ctx2 = str(out2["hookSpecificOutput"]["additionalContext"])
    assert "trail recall" in ctx2 and "#9001" in ctx2

    # Even if reminder raises too, recall rule still goes out.
    monkeypatch.setattr(remind, "earlier_unwritten", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("rem boom")))
    out3 = hook.handle({"hook_event_name": "SessionStart", "source": "startup"}, repo, agent="claude")
    assert out3 is not None
    assert "trail recall" in str(out3["hookSpecificOutput"]["additionalContext"])


def test_session_start_caps_reminder_size_cleanly(repo: Path, state: Path) -> None:
    """Regression (item 9 & round 2 follow-up 8): reminder never exceeds reminder_chars by even 1 char."""
    for i in range(60):
        remind.remember_unwritten(repo, f"session-long-id-{i:03d}", [8000 + i], "claude")
    write(repo, ".trail.toml", (repo / ".trail.toml").read_text() + "\n[hooks]\ndigest_chars = 0\nreminder_chars = 400\n")
    out = hook.handle({"hook_event_name": "SessionStart", "source": "startup"}, repo, agent="claude")
    assert out is not None
    ctx = str(out["hookSpecificOutput"]["additionalContext"])
    parts = ctx.split("\n\n")
    assert len(parts) == 2
    reminder_part = parts[1]
    assert len(reminder_part) <= 400
    assert "(+" in reminder_part and "more)" in reminder_part

    # Exact-cap stress test across every limit when 1 session has 12 PRs (session count 1 vs omitted PR count 10+).
    many_prs = [("s1", list(range(700, 715)))]
    for lim in range(1, 350):
        res = hook._format_earlier_reminder(many_prs, lim)
        assert len(res) <= lim, (lim, len(res), res)


def test_hook_honors_expired_deadline_without_running_git(repo: Path, state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression (item 10): an expired deadline skips git/I/O and still emits the recall instruction."""
    write(repo, "docs/trail/events/0700-a.md", GOOD)
    remind.remember_unwritten(repo, "s1", [9001], "claude")
    called: list[list[str]] = []

    def fail_run(cmd: list[str], **kw: object) -> object:
        called.append(cmd)
        raise AssertionError("git should not be spawned after deadline")

    monkeypatch.setattr(remind.subprocess, "run", fail_run)
    expired = time.monotonic() - 1.0
    assert remind.git(repo, "status", deadline=expired) == ""
    out = hook.handle({"hook_event_name": "SessionStart", "source": "startup"}, repo, agent="claude", deadline=expired)
    assert called == []
    assert out is not None and "trail recall" in str(out["hookSpecificOutput"]["additionalContext"])


# ---- PreToolUse / BeforeTool recall enforcement (blockers 1-5) ------------------------


def test_conservative_readonly_shell_allowlist() -> None:
    """Regression (round 2 blocker 4 & round 3 scope B / bug 8): simple read-only commands and test runners only."""
    for ro in (
        'trail recall "postgres migrations"',
        'trail recall "a > b"',
        "trail recall orchard 2>&1",
        "trail check",
        "trail section docs/trail/current.md Open",
        "git status",
        "git log 2>&1 | head",
        "git log -n 5 --oneline",
        "git show HEAD",
        "git config user.name",
        "git config --get user.name",
        "git config --get-regexp '^user'",
        "python3 --version",
        "grep foo a.py",
        "rg foo src/ | head -n 20",
        "cat README.md",
        "ls -la 2>/dev/null",
        "tail -n 10 README.md",
        "find src -name '*.py'",
        "gh pr view 3",
        "gh issue list",
        "jq -r '.name' package.json",
        "fd '*.py' src",
        "tree src",
        "mypy src",
        "git branch",
        "git branch -a",
        "git branch -r",
        "git branch -v",
        "git branch -vv",
        "git branch --list",
        "git branch --list 'feat/*'",
        "git branch --contains HEAD",
        "git branch --merged main",
        "git branch --no-merged main",
        "git branch --show-current",
        "git branch --points-at HEAD",
        "git tag",
        "git tag -l 'v*'",
        "git status\n",
        "git status\r\n",
        "trail recall cache\n",
        "pytest",
        "uv run --group dev pytest",
        "cargo test",
        "npm test",
    ):
        assert hook.is_readonly_shell(ro), ro

    for blocked in (
        "git status && git diff",  # control flow disallowed before recall (scope B)
        "git status\nrm a.txt",
        "sed -n '1,10p' README.md",  # sed removed (can write via w / -i)
        "sed -e 'w out.txt' README.md",
        "sort -o out.txt a.txt",
        "sort -uo out.txt a.txt",
        "uniq a.txt out.txt",
        "xxd a.txt out.txt",
        "fd -x rm",
        "fd -X rm",
        "fd --exec rm",
        "fd --exec-batch rm",
        "fd -Hx rm",
        "ruff check .",
        "ruff check --output-file out.txt",
        "uv run ruff check .",
        "uv run ruff format --check .",
        "tree -o out.txt",
        "tree -ao out.txt",
        "rg --pre sh foo",
        "date -s 2026-01-01",
        "mypy --html-report /tmp/r src",
        "python3 -m mypy --junit-xml out.xml src",
        "git branch --unset-upstream",
        "git branch --set-upstream-to=origin/main",
        "git branch --set-upstream-to origin/main",
        "git branch -u origin/main",
        "git branch new-branch",
        "git branch -d old-branch",
        "git branch --list --unset-upstream",
        "git tag v1.0",
        "git tag -d v1.0",
        "git tag -l -d v1.0",
        "git diff --output=out.diff",
        "git symbolic-ref HEAD refs/heads/evil",
        "git config user.name evil",
        "trail section docs/trail/current.md Open --se part.md",
        "npm install",
        "npm install lodash",
        "uv run ruff format .",
        "python3 - <<'EOF'\nfrom pathlib import Path\nPath('x').write_text('y')\nEOF",
        "python3 -c \"import shutil; shutil.copyfile('a', 'b')\"",
        "echo hi > a.txt",
        "cat foo | tee bar.txt",
        "rm a.txt",
        "mv a.txt b.txt",
        "find . -name '*.tmp' -delete",
        "find . -exec rm {} \\;",
        "git commit -m 'msg'",
        "git -C /tmp checkout main",
        "gh pr merge 3",
        "trail init",
        "trail section docs/trail/current.md Open --set part.md",
        "trail recall foo && echo evil > bar.py",
        "trail recall foo && npm install",
        "ls $(rm -f x)",
    ):
        assert not hook.is_readonly_shell(blocked), blocked


def test_recall_credit_strict_single_command_rules(tmp_path: Path) -> None:
    """Regression (round 3 scope A & round 4 items 5, 8): plain single `trail recall <words>` (optional cd &&, --root, 2>&1, | head; no | tail)."""
    repo_a = _make_trail_repo(tmp_path / "repo_a")
    repo_b = _make_trail_repo(tmp_path / "repo_b")
    assert hook.recall_target_repo('trail recall "auth"', repo_a) == repo_a
    assert hook.recall_target_repo("trail recall orchard 2>&1", repo_a) == repo_a
    assert hook.recall_target_repo("trail recall cache\n", repo_a) == repo_a
    assert hook.recall_target_repo('trail recall "auth" 2>&1 | head -n 10', repo_a) == repo_a
    assert hook.recall_target_repo(f'cd "{repo_b}" && trail recall "auth"', repo_a) == repo_b
    assert hook.recall_target_repo(f'trail --root "{repo_b}" recall "auth"', repo_a) == repo_b
    for bad in (
        'trail recall "auth" | tail -n 5',
        "true || trail recall x",
        f'cd "{repo_b}" | trail recall x',
        f'trial=1 env -C "{repo_b}" trail recall x',
        "FOO=1 trail recall x",
        "trail recall x; ls",
        "trail recall x | grep foo",
        'trail recall "$(echo x)"',
        'trail recall "$UNSET"',
        'trail recall ""',
        "trail recall",
    ):
        assert hook.recall_target_repo(bad, repo_a) is None, bad


def test_claude_pre_and_post_tool_use_enforces_completed_topical_recall(repo: Path, tmp_path: Path) -> None:
    """Regression (round 2 blocker 1): recall unlocks ONLY after completed, successful topical recall."""
    sid = "cl-enforce-1"
    # Read-only tools are always allowed before recall.
    assert hook.handle({"hook_event_name": "PreToolUse", "session_id": sid, "tool_name": "Read"}, repo, agent="claude") is None
    assert (
        hook.handle(
            {"hook_event_name": "PreToolUse", "session_id": sid, "tool_name": "Bash", "tool_input": {"command": "git status"}},
            repo,
            agent="claude",
        )
        is None
    )
    # File-changing tools and non-readonly Bash commands are denied until recall completes.
    for tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        denied = hook.handle({"hook_event_name": "PreToolUse", "session_id": sid, "tool_name": tool}, repo, agent="claude")
        assert denied is not None
        hso = denied["hookSpecificOutput"]
        assert hso["hookEventName"] == "PreToolUse" and hso["permissionDecision"] == "deny"
        assert "trail recall" in hso["permissionDecisionReason"]
    # Smuggled write chained with `trail recall` is denied.
    smuggled = hook.handle(
        {
            "hook_event_name": "PreToolUse",
            "session_id": sid,
            "tool_name": "Bash",
            "tool_input": {"command": "trail recall foo && echo x > a.py"},
        },
        repo,
        agent="claude",
    )
    assert smuggled is not None and smuggled["hookSpecificOutput"]["permissionDecision"] == "deny"

    # PreToolUse allows `trail recall "cache keys"` to run, but MUST NOT unlock edits yet!
    assert (
        hook.handle(
            {
                "hook_event_name": "PreToolUse",
                "session_id": sid,
                "tool_name": "Bash",
                "tool_input": {"command": 'trail recall "cache keys"'},
            },
            repo,
            agent="claude",
        )
        is None
    )
    assert not remind.has_recalled(repo, sid)
    still_denied = hook.handle({"hook_event_name": "PreToolUse", "session_id": sid, "tool_name": "Edit"}, repo, agent="claude")
    assert still_denied is not None and still_denied["hookSpecificOutput"]["permissionDecision"] == "deny"

    # Failed (`--invalid`, exit 2), overview-only (`""`), and interrupted recalls do NOT unlock.
    for cmd, resp in (
        ("trail recall --invalid", {"stdout": "", "stderr": "usage: trail recall", "exit_code": 2}),
        (
            'trail recall ""',
            {"stdout": "trail recall: 1 lessons in 1 events. Ask with a few words about the task.", "exit_code": 0},
        ),
        ('trail recall "cache"', {"stdout": "", "interrupted": True}),
    ):
        hook.handle(
            {
                "hook_event_name": "PostToolUse",
                "session_id": sid,
                "tool_name": "Bash",
                "tool_input": {"command": cmd},
                "tool_response": resp,
            },
            repo,
            agent="claude",
        )
        assert not remind.has_recalled(repo, sid), cmd

    # Completed successful topical recall (including zero matches!) unlocks edits.
    hook.handle(
        {
            "hook_event_name": "PostToolUse",
            "session_id": sid,
            "tool_name": "Bash",
            "tool_input": {"command": 'trail recall "cache keys"'},
            "tool_response": {
                "stdout": 'trail recall: nothing in 0 events matches "cache keys" (0 lessons searched)',
                "exit_code": 0,
            },
        },
        repo,
        agent="claude",
    )
    assert remind.has_recalled(repo, sid)
    assert hook.handle({"hook_event_name": "PreToolUse", "session_id": sid, "tool_name": "Edit"}, repo, agent="claude") is None
    assert (
        hook.handle(
            {"hook_event_name": "PreToolUse", "session_id": sid, "tool_name": "Bash", "tool_input": {"command": "npm install"}},
            repo,
            agent="claude",
        )
        is None
    )
    # A different session is still blocked until it recalls.
    other = hook.handle({"hook_event_name": "PreToolUse", "session_id": "cl-other", "tool_name": "Edit"}, repo, agent="claude")
    assert other is not None and other["hookSpecificOutput"]["permissionDecision"] == "deny"
    # Turning hooks.require_recall = false disables enforcement.
    write(repo, ".trail.toml", (repo / ".trail.toml").read_text() + "\n[hooks]\nrequire_recall = false\n")
    assert (
        hook.handle({"hook_event_name": "PreToolUse", "session_id": "cl-other", "tool_name": "Edit"}, repo, agent="claude")
        is None
    )


def test_codex_cursor_gemini_and_antigravity_require_post_tool_success(repo: Path) -> None:
    """Regression (round 2 blockers 1 & 5): pre-tool never unlocks; failed post-tool never unlocks; Cursor returns explicit allow."""
    ok_out = 'trail recall: 1 of 1 matching lessons for "auth" (1 events)'

    # Codex: PreToolUse does not unlock; failed PostToolUse (nonzero exit) does not unlock; successful PostToolUse unlocks.
    cx_deny = codex(repo, "PreToolUse", tool_name="apply_patch")
    assert cx_deny is not None and cx_deny["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert codex(repo, "PreToolUse", tool_name="Bash", tool_input={"command": 'trail recall "auth"'}) is None
    assert codex(repo, "PreToolUse", tool_name="apply_patch") is not None  # still denied!
    codex(
        repo,
        "PostToolUse",
        tool_name="Bash",
        tool_input={"command": "trail recall --invalid"},
        tool_response="Process exited with code 2\nusage: trail recall",
    )
    assert codex(repo, "PreToolUse", tool_name="apply_patch") is not None
    codex(repo, "PostToolUse", tool_name="Bash", tool_input={"command": 'trail recall "auth"'}, tool_response=ok_out)
    assert codex(repo, "PreToolUse", tool_name="apply_patch") is None

    # Cursor: explicit {"permission": "allow"} on allowed permission hooks; pre-hook cwd tied via generation_id.
    cu_deny = cursor(repo, "preToolUse", tool_name="Write")
    assert cu_deny is not None and cu_deny["permission"] == "deny" and "trail recall" in str(cu_deny["agent_message"])
    cu_sh = cursor(repo, "beforeShellExecution", command="npm install lodash")
    assert cu_sh is not None and cu_sh["permission"] == "deny"
    assert cursor(repo, "beforeShellExecution", command='trail recall "ui"', cwd=str(repo), generation_id="g-ok") == {
        "permission": "allow"
    }
    assert cursor(repo, "preToolUse", tool_name="Write")["permission"] == "deny"  # not unlocked yet!
    assert (
        cursor(
            repo,
            "afterShellExecution",
            command='trail recall ""',
            output="Ask with a few words about the task.",
            cwd=str(repo),
        )
        == {}
    )
    assert cursor(repo, "preToolUse", tool_name="Write")["permission"] == "deny"
    # afterShellExecution without cwd ties back to the pre-hook's cwd via generation_id.
    assert cursor(repo, "afterShellExecution", command='trail recall "ui"', output=ok_out, generation_id="g-ok") == {}
    assert cursor(repo, "preToolUse", tool_name="Write") == {"permission": "allow"}

    # Gemini CLI: BeforeTool allows recall without unlocking; AfterTool with error doesn't unlock; clean AfterTool unlocks.
    gem_deny = hook.handle(
        {"hook_event_name": "BeforeTool", "session_id": "gm1", "tool_name": "write_file"}, repo, agent="gemini"
    )
    assert gem_deny is not None and gem_deny["decision"] == "deny"
    assert (
        hook.handle(
            {
                "hook_event_name": "BeforeTool",
                "session_id": "gm1",
                "tool_name": "run_shell_command",
                "tool_input": {"command": 'trail recall "db"'},
            },
            repo,
            agent="gemini",
        )
        == {}
    )
    assert (
        hook.handle({"hook_event_name": "BeforeTool", "session_id": "gm1", "tool_name": "write_file"}, repo, agent="gemini")[
            "decision"
        ]
        == "deny"
    )
    hook.handle(
        {
            "hook_event_name": "AfterTool",
            "session_id": "gm1",
            "tool_name": "run_shell_command",
            "tool_input": {"command": 'trail recall "db"'},
            "tool_response": {"error": "exit 2", "llmContent": ""},
        },
        repo,
        agent="gemini",
    )
    assert (
        hook.handle({"hook_event_name": "BeforeTool", "session_id": "gm1", "tool_name": "write_file"}, repo, agent="gemini")[
            "decision"
        ]
        == "deny"
    )
    hook.handle(
        {
            "hook_event_name": "AfterTool",
            "session_id": "gm1",
            "tool_name": "run_shell_command",
            "tool_input": {"command": 'trail recall "db"'},
            "tool_response": {"llmContent": ok_out},
        },
        repo,
        agent="gemini",
    )
    assert (
        hook.handle({"hook_event_name": "BeforeTool", "session_id": "gm1", "tool_name": "write_file"}, repo, agent="gemini") == {}
    )

    # Antigravity (round 3 bug 1): requires `result` showing completed topical recall; no result, `||`, or `$UNSET` give no credit.
    agy_edit = {"hookEventName": "PreToolUse", "conversationId": "ag1", "toolCall": {"name": "edit_file", "args": {}}}
    assert hook.handle(agy_edit, repo, agent="antigravity")["decision"] == "deny"
    assert (
        hook.handle(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "ag1",
                "toolCall": {"name": "run_command", "args": {"CommandLine": 'trail recall "api"'}},
            },
            repo,
            agent="antigravity",
        )
        == {}
    )
    assert hook.handle(agy_edit, repo, agent="antigravity")["decision"] == "deny"
    # No result field -> NO credit!
    hook.handle(
        {
            "hookEventName": "PostToolUse",
            "conversationId": "ag1",
            "toolCall": {"name": "run_command", "args": {"CommandLine": 'trail recall "api"'}},
        },
        repo,
        agent="antigravity",
    )
    assert hook.handle(agy_edit, repo, agent="antigravity")["decision"] == "deny"
    # `true || trail recall x` and `trail recall "$UNSET"` (overview only) -> NO credit!
    for bad_cmd, res_text in (
        ("true || trail recall x", ok_out),
        ('trail recall "$UNSET"', "trail recall: 1 lessons in 1 events. Ask with a few words about the task."),
    ):
        hook.handle(
            {
                "hookEventName": "PostToolUse",
                "conversationId": "ag1",
                "toolCall": {"name": "run_command", "args": {"CommandLine": bad_cmd}},
                "result": res_text,
            },
            repo,
            agent="antigravity",
        )
        assert hook.handle(agy_edit, repo, agent="antigravity")["decision"] == "deny", bad_cmd
    # Error field present -> NO credit!
    hook.handle(
        {
            "hookEventName": "PostToolUse",
            "conversationId": "ag1",
            "toolCall": {"name": "run_command", "args": {"CommandLine": 'trail recall "api"'}},
            "error": "exit status 2",
            "result": ok_out,
        },
        repo,
        agent="antigravity",
    )
    assert hook.handle(agy_edit, repo, agent="antigravity")["decision"] == "deny"
    # Completed with documented `result` field -> CREDITED!
    hook.handle(
        {
            "hookEventName": "PostToolUse",
            "conversationId": "ag1",
            "toolCall": {"name": "run_command", "args": {"CommandLine": 'trail recall "api"'}},
            "result": ok_out,
        },
        repo,
        agent="antigravity",
    )
    assert hook.handle(agy_edit, repo, agent="antigravity") == {}


def test_recall_query_containing_exit_code_1_counts_when_exit_0(repo: Path) -> None:
    """Regression (round 3 bug 2): do not detect failure by regex over output; `trail recall "exit code 1"` with exit 0 counts."""
    sid = "s-exit-query"
    hook.handle(
        {
            "hook_event_name": "PostToolUse",
            "session_id": sid,
            "tool_name": "Bash",
            "tool_input": {"command": 'trail recall "exit code 1"'},
            "tool_response": {"stdout": 'trail recall: 1 of 1 matching lessons for "exit code 1" (1 events)', "exit_code": 0},
        },
        repo,
        agent="claude",
    )
    assert remind.has_recalled(repo, sid)


def test_claude_powershell_is_guarded_like_bash(repo: Path) -> None:
    """Regression (round 3 bug 6): Claude `tool_name="PowerShell"` is denied before recall unless on read-only allowlist."""
    sid = "cl-ps1"
    deny = hook.handle(
        {
            "hook_event_name": "PreToolUse",
            "session_id": sid,
            "tool_name": "PowerShell",
            "tool_input": {"command": "Set-Content a.txt hi"},
        },
        repo,
        agent="claude",
    )
    assert deny is not None and deny["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert (
        hook.handle(
            {
                "hook_event_name": "PreToolUse",
                "session_id": sid,
                "tool_name": "PowerShell",
                "tool_input": {"command": "git status"},
            },
            repo,
            agent="claude",
        )
        is None
    )


def test_round3_cross_repo_writes_codex_patch_cursor_untied_and_transcript_no_cwd(tmp_path: Path) -> None:
    """Regressions (round 3 scope C, bugs 3, 4, 5): writes outside credited repo, Codex apply_patch, Cursor untied, transcript without cwd."""
    repo_a = _make_trail_repo(tmp_path / "repo_a")
    repo_b = _make_trail_repo(tmp_path / "repo_b")
    ok_out = 'trail recall: nothing in 0 events matches "auth" (0 lessons searched)'

    # Credit repo_a for session s-a (repo_b stays uncredited).
    remind.record_recall(repo_a, "s-a")

    # Scope C: env -C, uv --directory, cd/pushd, and Gemini tool_input.dir_path targeting repo_b are all DENIED.
    for cmd in (
        f'env -C "{repo_b}" touch x',
        f'uv --directory "{repo_b}" run pytest',
        f'pushd "{repo_b}" && touch x',
        f'cd "{repo_b}" && touch x',
    ):
        out = hook.handle(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "s-a",
                "cwd": str(repo_a),
                "tool_name": "Bash",
                "tool_input": {"command": cmd},
            },
            repo_a,
            agent="claude",
        )
        assert out is not None and out["hookSpecificOutput"]["permissionDecision"] == "deny", cmd
    gem_dir_deny = hook.handle(
        {
            "hook_event_name": "BeforeTool",
            "session_id": "s-a",
            "cwd": str(repo_a),
            "tool_name": "run_shell_command",
            "tool_input": {"command": "touch x", "dir_path": str(repo_b)},
        },
        repo_a,
        agent="gemini",
    )
    assert gem_dir_deny is not None and gem_dir_deny["decision"] == "deny"

    # Bug 3: Codex `apply_patch` reads patch from `tool_input.command` and denies targeting uncredited repo_b.
    patch_text = f"*** Begin Patch\n*** Update File: {repo_b}/app.py\n@@\n-a\n+b\n*** End Patch\n"
    cx_patch = hook.handle(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "s-a",
            "cwd": str(repo_a),
            "tool_name": "apply_patch",
            "tool_input": {"command": patch_text},
        },
        repo_a,
        agent="codex",
    )
    assert cx_patch is not None and cx_patch["hookSpecificOutput"]["permissionDecision"] == "deny"

    # Bug 4: Cursor `afterShellExecution` without cwd credits pre-hook's cwd when tied, and gives NO credit when untied.
    hook.handle(
        {
            "hook_event_name": "afterShellExecution",
            "conversation_id": "cu-untied",
            "workspace_roots": [str(repo_a), str(repo_b)],
            "command": 'trail recall "ui"',
            "output": ok_out,
        },
        repo_a,
        agent="cursor",
    )
    assert not remind.has_recalled(repo_a, "cu-untied") and not remind.has_recalled(repo_b, "cu-untied")
    # Now tie via generation_id from pre-hook with cwd=repo_b.
    assert hook.handle(
        {
            "hook_event_name": "beforeShellExecution",
            "conversation_id": "cu-tied",
            "generation_id": "gen-42",
            "workspace_roots": [str(repo_a), str(repo_b)],
            "cwd": str(repo_b),
            "command": 'trail recall "ui"',
        },
        repo_b,
        agent="cursor",
    ) == {"permission": "allow"}
    hook.handle(
        {
            "hook_event_name": "afterShellExecution",
            "conversation_id": "cu-tied",
            "generation_id": "gen-42",
            "workspace_roots": [str(repo_a), str(repo_b)],
            "command": 'trail recall "ui"',
            "output": ok_out,
        },
        repo_a,
        agent="cursor",
    )
    assert remind.has_recalled(repo_b, "cu-tied") and not remind.has_recalled(repo_a, "cu-tied")

    # Bug 5: Claude transcript pair without a recorded `cwd` must NOT unlock repo_a.
    no_cwd = tmp_path / "no_cwd.jsonl"
    no_cwd.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "message": {
                            "content": [
                                {"type": "tool_use", "id": "tu1", "name": "Bash", "input": {"command": 'trail recall "auth"'}}
                            ]
                        }
                    }
                ),
                json.dumps(
                    {
                        "message": {
                            "content": [{"type": "tool_result", "tool_use_id": "tu1", "is_error": False, "content": ok_out}]
                        }
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    deny_nocwd = hook.handle(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "s-nocwd",
            "cwd": str(repo_a),
            "transcript_path": str(no_cwd),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(repo_a / "a.py")},
        },
        repo_a,
        agent="claude",
    )
    assert deny_nocwd is not None and deny_nocwd["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_legacy_sha1_fetch_stamp_migrates_to_sha256(
    repo: Path, cfg: config.Config, state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression (round 3 bug 9): pre-existing SHA-1 last-fetch stamp is recognized and migrated to SHA-256."""
    state.mkdir(parents=True, exist_ok=True)
    rkey = remind.repo_key(repo)
    legacy = state / f"last-fetch-{remind._legacy_repo_key(rkey)}"
    legacy.touch()
    called: list[list[str]] = []
    real = subprocess.run

    def fail_fetch(cmd: list[str], **kw: object) -> object:
        if "fetch" in cmd:
            called.append(cmd)
            raise AssertionError("should not fetch when legacy SHA-1 stamp is fresh")
        return real(cmd, **kw)  # type: ignore[call-overload]

    monkeypatch.setattr(remind.subprocess, "run", fail_fetch)
    remind.fetch_main(repo, cfg)
    assert called == []
    assert (state / f"last-fetch-{remind._key(rkey)}").is_file() and not legacy.exists()


def test_recall_credits_only_the_repo_it_actually_read(tmp_path: Path) -> None:
    """Regression (round 2 blocker 2): cross-repo recall, Claude transcript, Cursor multi-root, nested repo."""
    repo_a = _make_trail_repo(tmp_path / "repo_a")
    repo_b = _make_trail_repo(tmp_path / "repo_b")
    ok_out = 'trail recall: nothing in 0 events matches "auth" (0 lessons searched)'

    # 1. From repo A, `trail --root repo_b recall "auth"` credits repo B, NOT repo A.
    hook.handle(
        {
            "hook_event_name": "PostToolUse",
            "session_id": "s-cross",
            "cwd": str(repo_a),
            "tool_name": "Bash",
            "tool_input": {"command": f'trail --root "{repo_b}" recall "auth"'},
            "tool_response": {"stdout": ok_out, "exit_code": 0},
        },
        repo_a,
        agent="claude",
    )
    assert remind.has_recalled(repo_b, "s-cross")
    assert not remind.has_recalled(repo_a, "s-cross")
    # Edit in repo A is still denied; edit targeting a file in repo B is allowed.
    deny_a = hook.handle(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "s-cross",
            "cwd": str(repo_a),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(repo_a / "x.py")},
        },
        repo_a,
        agent="claude",
    )
    assert deny_a is not None and deny_a["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert (
        hook.handle(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "s-cross",
                "cwd": str(repo_a),
                "tool_name": "Edit",
                "tool_input": {"file_path": str(repo_b / "y.py")},
            },
            repo_a,
            agent="claude",
        )
        is None
    )

    # 2. Claude transcript fallback: completed recall in repo A does NOT unlock an edit in repo B;
    #    and a proposed-only (uncompleted) recall never unlocks repo A either.
    proposed = tmp_path / "proposed.jsonl"
    proposed.write_text(
        json.dumps(
            {
                "cwd": str(repo_a),
                "message": {
                    "content": [{"type": "tool_use", "id": "tu1", "name": "Bash", "input": {"command": 'trail recall "auth"'}}]
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert (
        hook.handle(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "s-prop",
                "cwd": str(repo_a),
                "transcript_path": str(proposed),
                "tool_name": "Edit",
            },
            repo_a,
            agent="claude",
        )
        is not None
    )
    done = tmp_path / "done.jsonl"
    done.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "cwd": str(repo_a),
                        "message": {
                            "content": [
                                {"type": "tool_use", "id": "tu1", "name": "Bash", "input": {"command": 'trail recall "auth"'}}
                            ]
                        },
                    }
                ),
                json.dumps(
                    {
                        "cwd": str(repo_a),
                        "message": {
                            "content": [{"type": "tool_result", "tool_use_id": "tu1", "is_error": False, "content": ok_out}]
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    # Edit in repo B must be DENIED even though transcript has completed recall in repo A!
    deny_b = hook.handle(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "s-tr",
            "cwd": str(repo_a),
            "transcript_path": str(done),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(repo_b / "b.py")},
        },
        repo_a,
        agent="claude",
    )
    assert deny_b is not None and deny_b["hookSpecificOutput"]["permissionDecision"] == "deny"
    # Edit in repo A IS unlocked by repo A's completed transcript recall!
    assert (
        hook.handle(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "s-tr",
                "cwd": str(repo_a),
                "transcript_path": str(done),
                "tool_name": "Edit",
                "tool_input": {"file_path": str(repo_a / "a.py")},
            },
            repo_a,
            agent="claude",
        )
        is None
    )

    # 3. Cursor multi-root workspace: workspace_roots=[repo_a, repo_b] with cwd=repo_b credits repo B, not repo A!
    cursor_payload = {
        "hook_event_name": "afterShellExecution",
        "conversation_id": "cu-multi",
        "workspace_roots": [str(repo_a), str(repo_b)],
        "cwd": str(repo_b),
        "command": 'trail recall "ui"',
        "output": ok_out,
    }
    assert hook._repo(cursor_payload) == repo_b
    hook.handle(cursor_payload, hook._repo(cursor_payload), agent="cursor")
    assert remind.has_recalled(repo_b, "cu-multi")
    assert not remind.has_recalled(repo_a, "cu-multi")

    # 4. Nested independent git repo without .trail.toml inside repo_a is never blocked.
    nested = repo_a / "nested_plain"
    nested.mkdir()
    g(nested, "init", "-q", "-b", "main")
    assert (
        hook.handle(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "s-nested",
                "cwd": str(nested),
                "tool_name": "Edit",
                "tool_input": {"file_path": str(nested / "f.py")},
            },
            nested,
            agent="claude",
        )
        is None
    )


def test_unwritable_state_and_missing_session_id_fail_open_and_warn_once(repo: Path, state: Path) -> None:
    """Regression (round 2 blocker 3 & round 3 bug 7): unwritable state, null session id, and Cursor/Antigravity notice delivery."""
    ok_out = 'trail recall: 1 of 1 matching lessons for "x" (1 events)'
    # JSON null session_id / conversationId must be treated as missing (never "None") and fail open with notice.
    first_null = hook.handle({"hook_event_name": "PreToolUse", "session_id": None, "tool_name": "Edit"}, repo, agent="claude")
    assert first_null is not None and "systemMessage" in first_null and "no session id" in first_null["systemMessage"].lower()
    second_no_sid = hook.handle({"hook_event_name": "PreToolUse", "tool_name": "Edit"}, repo, agent="claude")
    assert second_no_sid is None  # quiet on second call
    hook._WARNED_MEMORY.clear()
    for p in (state / "warned").glob("*"):
        p.unlink()
    ag_null = hook.handle(
        {"hookEventName": "PreToolUse", "conversationId": None, "toolCall": {"name": "edit_file", "args": {}}},
        repo,
        agent="antigravity",
    )
    assert ag_null is not None and ag_null["decision"] == "allow" and "no session id" in str(ag_null.get("reason", "")).lower()

    # Unwritable state dir (chmod 0500): Cursor afterShellExecution and Antigravity PostToolUse must NOT swallow
    # the one-time notice before preToolUse/PreToolUse gets a chance to show it!
    state.mkdir(parents=True, exist_ok=True)
    state.chmod(0o500)
    try:
        cl1 = hook.handle({"hook_event_name": "PreToolUse", "session_id": "ro1", "tool_name": "Edit"}, repo, agent="claude")
        assert cl1 is not None and "systemMessage" in cl1 and "not writable" in cl1["systemMessage"].lower()
        assert (
            hook.handle({"hook_event_name": "PreToolUse", "session_id": "ro1", "tool_name": "Edit"}, repo, agent="claude") is None
        )

        cx1 = codex(repo, "PreToolUse", session_id="ro-cx", tool_name="apply_patch")
        assert cx1 is not None and "systemMessage" in cx1 and "not writable" in cx1["systemMessage"].lower()
        assert codex(repo, "PreToolUse", session_id="ro-cx", tool_name="apply_patch") is None

        # Cursor: preToolUse/beforeShellExecution allow responses ignore user_message, so they must
        # fail open WITHOUT consuming the notice; sessionStart delivers it once via additional_context.
        assert (
            cursor(repo, "afterShellExecution", conversation_id="ro-cu", cwd=str(repo), command='trail recall "x"', output=ok_out)
            == {}
        )
        assert cursor(repo, "preToolUse", conversation_id="ro-cu", tool_name="Write") == {"permission": "allow"}
        assert cursor(repo, "beforeShellExecution", conversation_id="ro-cu", command="touch x") == {"permission": "allow"}
        cu_start1 = cursor(repo, "sessionStart", conversation_id="ro-cu")
        assert cu_start1 is not None and "not writable" in str(cu_start1.get("additional_context", "")).lower()
        cu_start2 = cursor(repo, "sessionStart", conversation_id="ro-cu")
        assert cu_start2 is not None and "not writable" not in str(cu_start2.get("additional_context", "")).lower()

        gm1 = hook.handle(
            {"hook_event_name": "BeforeTool", "session_id": "ro-gm", "tool_name": "write_file"}, repo, agent="gemini"
        )
        assert gm1 is not None and "decision" not in gm1 and "not writable" in str(gm1.get("systemMessage", "")).lower()
        assert (
            hook.handle({"hook_event_name": "BeforeTool", "session_id": "ro-gm", "tool_name": "write_file"}, repo, agent="gemini")
            == {}
        )

        # Antigravity: run PostToolUse first (cannot show notice), then PreToolUse MUST still show it!
        assert (
            hook.handle(
                {
                    "hookEventName": "PostToolUse",
                    "conversationId": "ro-ag",
                    "toolCall": {"name": "run_command", "args": {"CommandLine": 'trail recall "x"'}},
                    "result": ok_out,
                },
                repo,
                agent="antigravity",
            )
            == {}
        )
        ag1 = hook.handle(
            {"hookEventName": "PreToolUse", "conversationId": "ro-ag", "toolCall": {"name": "edit_file", "args": {}}},
            repo,
            agent="antigravity",
        )
        assert ag1 is not None and ag1["decision"] == "allow" and "not writable" in str(ag1.get("reason", "")).lower()
        assert (
            hook.handle(
                {"hookEventName": "PreToolUse", "conversationId": "ro-ag", "toolCall": {"name": "edit_file", "args": {}}},
                repo,
                agent="antigravity",
            )
            == {}
        )
    finally:
        state.chmod(0o700)


def test_cursor_permission_events_explicitly_allow_on_no_config_and_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression (round 2 blocker 5): Cursor preToolUse/beforeShellExecution return {"permission": "allow"} on no-config & error."""
    plain = tmp_path / "plain_cursor"
    plain.mkdir()
    g(plain, "init", "-q")
    assert hook.handle({"hook_event_name": "preToolUse", "tool_name": "Write"}, plain, agent="cursor") == {"permission": "allow"}
    assert hook.handle({"hook_event_name": "beforeShellExecution", "command": "ls"}, plain, agent="cursor") == {
        "permission": "allow"
    }

    # Simulate an exception inside hook.handle during `main("cursor")` on preToolUse -> must still emit {"permission": "allow"}.
    monkeypatch.setattr(hook, "handle", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    # Test directly via in-process main() with StringIO stdin
    import io

    payload = json.dumps({"hook_event_name": "preToolUse", "tool_name": "Write", "workspace_roots": [str(plain)]})
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)
    assert hook.main("cursor") == 0
    assert json.loads(buf.getvalue()) == {"permission": "allow"}
    # Also verify CLI subprocess in a plain repo with no .trail.toml
    r = subprocess.run(
        [sys.executable, "-m", "agent_trail", "hook", "--agent", "cursor"],
        input=payload,
        env=env,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0 and json.loads(r.stdout) == {"permission": "allow"}


def test_gemini_and_antigravity_cli_hooks_always_print_json(repo: Path) -> None:
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    for ag in ("gemini", "antigravity"):
        r = subprocess.run(
            [sys.executable, "-m", "agent_trail", "hook", "--agent", ag],
            input="not json",
            env=env,
            capture_output=True,
            text=True,
        )
        assert r.returncode == 0 and json.loads(r.stdout) == {}


def test_antigravity_stop_continues_once_for_unwritten_merge(repo: Path) -> None:
    merge_pr(repo, 700, {"a.txt": "a"})
    origin(repo)
    assert (
        hook.handle(
            {
                "hookEventName": "PostToolUse",
                "conversationId": "ag-stop",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "gh pr merge 700 --merge"}},
            },
            repo,
            agent="antigravity",
        )
        == {}
    )
    out = hook.handle(
        {"hookEventName": "Stop", "conversationId": "ag-stop", "continuationActive": False}, repo, agent="antigravity"
    )
    assert out is not None and out["decision"] == "continue" and "#700" in str(out["reason"])
    again = hook.handle(
        {"hookEventName": "Stop", "conversationId": "ag-stop", "continuationActive": True}, repo, agent="antigravity"
    )
    assert again == {}


# ---- trail init --agent -----------------------------------------------------------------


def test_init_agent_claude_merges_into_settings(repo: Path) -> None:
    write(repo, ".claude/settings.json", json.dumps({"permissions": {"allow": ["Bash(ls)"]}}))
    assert main(["--root", str(repo), "init", "--agent", "claude"]) == 0
    data = json.loads((repo / ".claude/settings.json").read_text())
    assert data["permissions"] == {"allow": ["Bash(ls)"]}
    assert data["extraKnownMarketplaces"]["agent-trail"]["source"] == {
        "source": "github",
        "repo": "Hamza-Labs-Core/agent-trail",
        "ref": "v0",
    }
    assert data["enabledPlugins"]["trail@agent-trail"] is True


def test_init_agent_codex_writes_agents_md_and_hooks_and_is_idempotent(repo: Path) -> None:
    write(repo, "AGENTS.md", "# Notes\n\nOur own rules.\n")
    write(repo, ".codex/hooks.json", json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "other"}]}]}}))
    for _ in range(2):
        assert main(["--root", str(repo), "init", "--agent", "codex"]) == 0
    text = (repo / "AGENTS.md").read_text()
    assert text.startswith("# Notes\n\nOur own rules.\n") and text.count(integrations.BEGIN) == 1
    assert "docs/trail/events/NNNN-slug.md" in text and "docs/claude-trail.md" in text  # the repo's own settings
    hooks = json.loads((repo / ".codex/hooks.json").read_text())["hooks"]
    assert set(hooks) == {"PreToolUse", "PostToolUse", "Stop", "SessionStart", "SessionEnd"}
    stop = json.dumps(hooks["Stop"])
    assert '"other"' in stop and stop.count("trail hook --agent codex") == 1
    assert hooks["SessionEnd"][0]["hooks"][0]["timeout"] <= 3  # Codex's limit for SessionEnd


def test_init_agent_cursor_writes_the_rule_and_hooks(repo: Path) -> None:
    assert main(["--root", str(repo), "init", "--agent", "cursor", "--agent", "agents"]) == 0
    rule = (repo / ".cursor/rules/trail.mdc").read_text()
    assert rule.startswith("---\ndescription: ") and "\nalwaysApply: true\n---\n" in rule
    data = json.loads((repo / ".cursor/hooks.json").read_text())
    assert data["version"] == 1
    assert set(data["hooks"]) == {
        "preToolUse",
        "beforeShellExecution",
        "afterShellExecution",
        "stop",
        "sessionStart",
        "sessionEnd",
    }
    assert (repo / "AGENTS.md").read_text().count(integrations.BEGIN) == 1


def test_init_agent_gemini_writes_agents_md_gemini_md_and_hooks(repo: Path) -> None:
    write(repo, "GEMINI.md", "# Project Gemini Notes\n\nKeep builds green.\n")
    write(repo, ".gemini/settings.json", json.dumps({"theme": "dark"}))
    for _ in range(2):
        assert main(["--root", str(repo), "init", "--agent", "gemini"]) == 0
    agents_text = (repo / "AGENTS.md").read_text()
    gemini_text = (repo / "GEMINI.md").read_text()
    assert agents_text.count(integrations.BEGIN) == 1
    assert gemini_text.startswith("# Project Gemini Notes\n\nKeep builds green.\n")
    assert gemini_text.count(integrations.BEGIN) == 1
    assert "@./AGENTS.md" in gemini_text
    settings = json.loads((repo / ".gemini/settings.json").read_text())
    assert settings["theme"] == "dark"
    assert set(settings["hooks"]) == {"SessionStart", "BeforeTool", "AfterTool", "SessionEnd"}
    assert settings["hooks"]["SessionStart"][0]["hooks"][0]["timeout"] == 15000  # milliseconds


def test_init_agent_gemini_handles_symlink_to_agents_md(repo: Path) -> None:
    """Regression (blocker 2): GEMINI.md symlinked to AGENTS.md must write instructions once, not a self-import."""
    (repo / "GEMINI.md").symlink_to("AGENTS.md")
    assert main(["--root", str(repo), "init", "--agent", "gemini"]) == 0
    text = (repo / "AGENTS.md").read_text()
    assert "MANDATORY" in text and "trail recall" in text and "@./AGENTS.md" not in text
    assert (repo / "GEMINI.md").is_symlink() and (repo / "GEMINI.md").read_text() == text


def test_init_agent_gemini_ignores_code_fence_examples_and_detects_inline_imports(repo: Path) -> None:
    """Regression (blocker 7 & round 2 follow-up 6): Markdown code blocks (fenced, 4-space indented, 4-backtick) handled accurately."""
    fenced = "# Notes\n\nExample:\n```markdown\n@./AGENTS.md\n```\nAnd inline `@./AGENTS.md`.\n"
    write(repo, "GEMINI.md", fenced)
    assert main(["--root", str(repo), "init", "--agent", "gemini"]) == 0
    text = (repo / "GEMINI.md").read_text()
    assert text.count(integrations.BEGIN) == 1 and "@./AGENTS.md" in text.split(integrations.BEGIN)[1]

    # Indented 4-space code block must NOT count as a live import.
    indented = "# Notes\n\nExample:\n\n    @./AGENTS.md\n"
    write(repo, "GEMINI.md", indented)
    assert main(["--root", str(repo), "init", "--agent", "gemini"]) == 0
    assert (repo / "GEMINI.md").read_text().count(integrations.BEGIN) == 1

    # A 4-backtick fence containing a 3-backtick snippet must NOT hide a real import that follows it.
    four_ticks = "# Notes\n\n````markdown\n```\nexample\n```\n````\n\n@./AGENTS.md\n"
    write(repo, "GEMINI.md", four_ticks)
    assert main(["--root", str(repo), "init", "--agent", "gemini"]) == 0
    assert (repo / "GEMINI.md").read_text() == four_ticks

    # Multiline backtick inline span must NOT count as a live import (round 3 bug 10).
    multiline = "# Notes\n\nSee `this example\n@./AGENTS.md` for syntax.\n"
    write(repo, "GEMINI.md", multiline)
    assert main(["--root", str(repo), "init", "--agent", "gemini"]) == 0
    assert (repo / "GEMINI.md").read_text().count(integrations.BEGIN) == 1

    # Existing real inline import must not duplicate.
    inline = "# Notes\n\nRead @./AGENTS.md and @./extra.md before starting.\n"
    write(repo, "GEMINI.md", inline)
    assert main(["--root", str(repo), "init", "--agent", "gemini"]) == 0
    assert (repo / "GEMINI.md").read_text() == inline


def test_init_agent_antigravity_writes_agents_md_and_hooks(repo: Path) -> None:
    write(repo, ".agents/hooks.json", json.dumps({"lint-checker": {"Stop": [{"command": "lint"}]}}))
    for _ in range(2):
        assert main(["--root", str(repo), "init", "--agent", "antigravity"]) == 0
    assert (repo / "AGENTS.md").read_text().count(integrations.BEGIN) == 1
    data = json.loads((repo / ".agents/hooks.json").read_text())
    assert "lint-checker" in data and "agent-trail" in data
    entry = data["agent-trail"]
    assert set(entry) == {"SessionStart", "PreToolUse", "PostToolUse", "Stop"}
    # SessionStart and Stop are flat handler arrays; PreToolUse/PostToolUse are matcher-grouped.
    assert entry["SessionStart"][0]["type"] == "command"
    assert "matcher" in entry["PreToolUse"][0] and "hooks" in entry["PreToolUse"][0]


def test_write_block_refuses_malformed_markers_without_modifying_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Regression (blocker 3): unmatched, reversed, or duplicated markers must raise and leave file untouched."""
    cases = [
        f"{integrations.BEGIN}\n\nImportant user notes that must survive.\n",
        f"User notes\n{integrations.END}\n",
        f"{integrations.END}\nmiddle\n{integrations.BEGIN}\n",
        f"{integrations.BEGIN}\na\n{integrations.END}\n{integrations.BEGIN}\nb\n{integrations.END}\n",
    ]
    for idx, content in enumerate(cases):
        p = tmp_path / f"case-{idx}.md"
        p.write_text(content, encoding="utf-8")
        with pytest.raises(core.TrailError, match="malformed agent-trail markers"):
            integrations.write_block(p, "new body")
        assert p.read_text(encoding="utf-8") == content

    # Also verify CLI returns exit code 2 and preserves AGENTS.md.
    bad_repo = tmp_path / "bad_repo"
    bad_repo.mkdir()
    write(bad_repo, "AGENTS.md", f"{integrations.BEGIN}\n\nKeep these user notes.\n")
    assert main(["--root", str(bad_repo), "init", "--agent", "agents"]) == 2
    assert "malformed agent-trail markers" in capsys.readouterr().err
    assert (bad_repo / "AGENTS.md").read_text() == f"{integrations.BEGIN}\n\nKeep these user notes.\n"


def test_agents_md_block_opens_with_mandatory_recall_rule(repo: Path) -> None:
    assert main(["--root", str(repo), "init", "--agent", "agents"]) == 0
    lines = [line.strip() for line in (repo / "AGENTS.md").read_text().splitlines() if line.strip()]
    # After the begin marker and heading, the very first instruction is the mandatory recall rule.
    heading_idx = lines.index("## The agent trail")
    first_rule = " ".join(lines[heading_idx + 1 : heading_idx + 4])
    assert "MANDATORY" in first_rule and "trail recall" in first_rule


def test_init_agent_in_a_new_repository_writes_the_config_too(tmp_path: Path) -> None:
    assert main(["--root", str(tmp_path), "init", "--agent", "agents"]) == 0
    assert (tmp_path / ".trail.toml").is_file() and (tmp_path / "AGENTS.md").is_file()


def test_the_block_is_replaced_between_its_markers(tmp_path: Path) -> None:
    p = tmp_path / "AGENTS.md"
    integrations.write_block(p, "one")
    p.write_text(p.read_text() + "\nafter\n")
    integrations.write_block(p, "two")
    text = p.read_text()
    assert "one" not in text and "two" in text and text.endswith("after\n")


def test_round4_cursor_overlapping_calls_tie_only_when_unambiguous(tmp_path: Path) -> None:
    """Regression (round 4 blocker 1): tie Cursor afterShellExecution without cwd ONLY when exactly one pending pre-event matches command."""
    repo_a = _make_trail_repo(tmp_path / "repo_a")
    repo_b = _make_trail_repo(tmp_path / "repo_b")
    ok_out = 'trail recall: nothing in 0 events matches "ui" (0 lessons searched)'

    # Repro: before(recall in B), then before(`ls -la` in A), then after(recall, no cwd) -> credits B, NOT A!
    assert hook.handle(
        {
            "hook_event_name": "beforeShellExecution",
            "conversation_id": "cu-ov1",
            "generation_id": "gen-1",
            "workspace_roots": [str(repo_a), str(repo_b)],
            "cwd": str(repo_b),
            "command": 'trail recall "ui"',
        },
        repo_b,
        agent="cursor",
    ) == {"permission": "allow"}
    assert hook.handle(
        {
            "hook_event_name": "beforeShellExecution",
            "conversation_id": "cu-ov1",
            "generation_id": "gen-1",
            "workspace_roots": [str(repo_a), str(repo_b)],
            "cwd": str(repo_a),
            "command": "ls -la",
        },
        repo_a,
        agent="cursor",
    ) == {"permission": "allow"}
    hook.handle(
        {
            "hook_event_name": "afterShellExecution",
            "conversation_id": "cu-ov1",
            "generation_id": "gen-1",
            "workspace_roots": [str(repo_a), str(repo_b)],
            "command": 'trail recall "ui"',
            "output": ok_out,
        },
        repo_a,
        agent="cursor",
    )
    assert remind.has_recalled(repo_b, "cu-ov1") and not remind.has_recalled(repo_a, "cu-ov1")

    # Ambiguous: two overlapping pre-events with the SAME command in B and A -> NO credit to either.
    for target in (repo_b, repo_a):
        assert hook.handle(
            {
                "hook_event_name": "beforeShellExecution",
                "conversation_id": "cu-ambig",
                "generation_id": "gen-2",
                "workspace_roots": [str(repo_a), str(repo_b)],
                "cwd": str(target),
                "command": 'trail recall "ui"',
            },
            target,
            agent="cursor",
        ) == {"permission": "allow"}
    hook.handle(
        {
            "hook_event_name": "afterShellExecution",
            "conversation_id": "cu-ambig",
            "generation_id": "gen-2",
            "workspace_roots": [str(repo_a), str(repo_b)],
            "command": 'trail recall "ui"',
            "output": ok_out,
        },
        repo_a,
        agent="cursor",
    )
    assert not remind.has_recalled(repo_a, "cu-ambig") and not remind.has_recalled(repo_b, "cu-ambig")


def test_round4_explicit_root_subdir_matches_cli_and_withholds_credit(tmp_path: Path) -> None:
    """Regression (round 4 blocker 2): `trail --root src recall cache` uses src literally (no .trail.toml) and must NOT unlock A."""
    repo_a = _make_trail_repo(tmp_path / "repo_a")
    src = repo_a / "src"
    src.mkdir()
    ok_out = 'trail recall: nothing in 0 events matches "cache" (0 lessons searched)'

    # Shared resolver: explicit --root is literal; omitting --root walks upward from subdir.
    assert config.resolve_root("src", repo_a) == src.resolve()
    assert config.resolve_root(None, src) == repo_a.resolve()
    assert hook.recall_target_repo("trail --root src recall cache", repo_a) is None
    assert hook.recall_target_repo("trail recall cache", src) == repo_a.resolve()

    # PostToolUse with `trail --root src recall cache` from repo_a gives NO credit.
    hook.handle(
        {
            "hook_event_name": "PostToolUse",
            "session_id": "s-subroot",
            "cwd": str(repo_a),
            "tool_name": "Bash",
            "tool_input": {"command": "trail --root src recall cache"},
            "tool_response": {"stdout": ok_out, "exit_code": 0},
        },
        repo_a,
        agent="claude",
    )
    assert not remind.has_recalled(repo_a, "s-subroot")

    # Claude transcript fallback with `trail --root src recall cache` also gives NO credit!
    tr = tmp_path / "subroot.jsonl"
    tr.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "cwd": str(repo_a),
                        "message": {
                            "content": [
                                {
                                    "type": "tool_use",
                                    "id": "tu1",
                                    "name": "Bash",
                                    "input": {"command": "trail --root src recall cache"},
                                }
                            ]
                        },
                    }
                ),
                json.dumps(
                    {
                        "cwd": str(repo_a),
                        "message": {
                            "content": [{"type": "tool_result", "tool_use_id": "tu1", "is_error": False, "content": ok_out}]
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    deny = hook.handle(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "s-subroot",
            "cwd": str(repo_a),
            "transcript_path": str(tr),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(repo_a / "a.py")},
        },
        repo_a,
        agent="claude",
    )
    assert deny is not None and deny["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_round4_git_globals_before_C_and_target_only_gating(tmp_path: Path) -> None:
    """Regressions (round 4 blocker 3 & follow-up 7): git global flags before -C / --git-dir / --work-tree, and target-only gating."""
    repo_a = _make_trail_repo(tmp_path / "repo_a")
    repo_b = _make_trail_repo(tmp_path / "repo_b")

    # Credit ONLY repo_a: git global options before -C, plus --git-dir / --work-tree targeting repo_b must be DENIED.
    remind.record_recall(repo_a, "s-only-a")
    for cmd in (
        f'git --no-pager -C "{repo_b}" add .',
        f'git -c user.name=X -C "{repo_b}" add .',
        f'git -P -c core.autocrlf=false -C "{repo_b}" add .',
        f'git --git-dir="{repo_b / ".git"}" --work-tree="{repo_b}" add .',
        f'git --work-tree="{repo_b}" checkout -- .',
        f'git --git-dir="{repo_b / ".git"}" commit -m x',
    ):
        out = hook.handle(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "s-only-a",
                "cwd": str(repo_a),
                "tool_name": "Bash",
                "tool_input": {"command": cmd},
            },
            repo_a,
            agent="claude",
        )
        assert out is not None and out["hookSpecificOutput"]["permissionDecision"] == "deny", cmd

    # Follow-up 7: credit ONLY repo_b; commands aimed solely at repo_b from repo_a are ALLOWED,
    # while a command that also writes in uncredited repo_a is still DENIED.
    remind.record_recall(repo_b, "s-only-b")
    for allowed_b in (
        f'cd "{repo_b}" && touch x',
        f'env -C "{repo_b}" touch x',
        f'git -C "{repo_b}" add .',
        f'git --no-pager -C "{repo_b}" add .',
        f'git --git-dir="{repo_b / ".git"}" --work-tree="{repo_b}" add .',
    ):
        assert (
            hook.handle(
                {
                    "hook_event_name": "PreToolUse",
                    "session_id": "s-only-b",
                    "cwd": str(repo_a),
                    "tool_name": "Bash",
                    "tool_input": {"command": allowed_b},
                },
                repo_a,
                agent="claude",
            )
            is None
        ), allowed_b

    # Gemini tool_input.dir_path aimed solely at credited repo_b is ALLOWED.
    assert (
        hook.handle(
            {
                "hook_event_name": "BeforeTool",
                "session_id": "s-only-b",
                "cwd": str(repo_a),
                "tool_name": "run_shell_command",
                "tool_input": {"command": "touch x", "dir_path": str(repo_b)},
            },
            repo_a,
            agent="gemini",
        )
        == {}
    )

    # Touching uncredited repo_a before cd into repo_b must still be DENIED.
    mixed = hook.handle(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "s-only-b",
            "cwd": str(repo_a),
            "tool_name": "Bash",
            "tool_input": {"command": f'touch a && cd "{repo_b}" && touch b'},
        },
        repo_a,
        agent="claude",
    )
    assert mixed is not None and mixed["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_round4_antigravity_credits_only_from_documented_result_field(repo: Path) -> None:
    """Regression (round 4 follow-up 9): Antigravity must ignore output, toolResult, and tool_response and credit only from `result`."""
    ok_out = 'trail recall: 1 of 1 matching lessons for "api" (1 events)'
    for wrong_field, payload in (
        ("output", ok_out),
        ("toolResult", ok_out),
        ("tool_response", {"stdout": ok_out}),
    ):
        hook.handle(
            {
                "hookEventName": "PostToolUse",
                "conversationId": "ag-field-only",
                "toolCall": {"name": "run_command", "args": {"CommandLine": 'trail recall "api"'}},
                wrong_field: payload,
            },
            repo,
            agent="antigravity",
        )
        assert not remind.has_recalled(repo, "ag-field-only"), wrong_field

    # Trailing newline on recall command also credits when `result` is present (follow-ups 8 & 9).
    hook.handle(
        {
            "hookEventName": "PostToolUse",
            "conversationId": "ag-field-only",
            "toolCall": {"name": "run_command", "args": {"CommandLine": 'trail recall "api"\n'}},
            "result": ok_out,
        },
        repo,
        agent="antigravity",
    )
    assert remind.has_recalled(repo, "ag-field-only")


def test_round5_concurrent_cursor_hooks_preserve_all_pending_entries_and_lock_timeout_fails_closed(
    tmp_path: Path, state: Path
) -> None:
    """Regression (round 5 blocker 1): concurrent Cursor hook processes serialize pending_cwd via flock and fail closed on lock timeout."""
    repo_a = _make_trail_repo(tmp_path / "repo_a")
    repo_b = _make_trail_repo(tmp_path / "repo_b")
    env = {**os.environ, "PYTHONPATH": str(SRC), "AGENT_TRAIL_STATE_DIR": str(state)}

    # Launch 12 real concurrent OS processes running Cursor beforeShellExecution in the same (session, generation).
    procs: list[tuple[str, Path, subprocess.Popen[str]]] = []
    for i in range(12):
        target = repo_a if i % 2 == 0 else repo_b
        cmd = f'trail recall "topic-{i}"'
        payload = json.dumps(
            {
                "hook_event_name": "beforeShellExecution",
                "conversation_id": "cu-concurrent",
                "generation_id": "gen-conc",
                "workspace_roots": [str(repo_a), str(repo_b)],
                "cwd": str(target),
                "command": cmd,
            }
        )
        p = subprocess.Popen(
            [sys.executable, "-m", "agent_trail", "hook", "--agent", "cursor"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert p.stdin is not None
        p.stdin.write(payload)
        p.stdin.close()
        procs.append((cmd, target, p))

    for _, _, p in procs:
        assert p.stdout is not None and p.stderr is not None
        p.wait(timeout=20)
        out = p.stdout.read()
        p.stdout.close()
        p.stderr.close()
        assert p.returncode == 0
        assert json.loads(out) == {"permission": "allow"}

    # Every single one of the 12 concurrent pending entries must survive and pop its exact cwd.
    for cmd, target, _ in procs:
        assert remind.pop_pending_cwd("cu-concurrent", "gen-conc", cmd) == target.resolve(), cmd

    # When another process holds an exclusive flock on the .lock file, lock acquisition times out
    # cleanly: record returns False, pop returns None (no credit), and edits are never blocked.
    if sys.platform != "win32":
        assert remind.record_pending_cwd("cu-locked", "gen-lk", 'trail recall "lock"', repo_b)
        lock_file = remind._pending_cwd_file("cu-locked", "gen-lk").with_suffix(".lock")
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "import fcntl, sys; "
                    "f = open(sys.argv[1], 'a+'); "
                    "fcntl.flock(f.fileno(), fcntl.LOCK_EX); "
                    "print('LOCKED', flush=True); "
                    "sys.stdin.readline()"
                ),
                str(lock_file),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert holder.stdout is not None and holder.stdout.readline().strip() == "LOCKED"
            assert remind.pop_pending_cwd("cu-locked", "gen-lk", 'trail recall "lock"', lock_timeout=0.05) is None
            assert not remind.record_pending_cwd("cu-locked", "gen-lk", 'trail recall "other"', repo_a, lock_timeout=0.05)
        finally:
            if holder.stdin is not None:
                holder.stdin.close()
            if holder.stdout is not None:
                holder.stdout.close()
            holder.wait(timeout=5)
        # Once unlocked, the untouched entry is still intact and pops cleanly.
        assert remind.pop_pending_cwd("cu-locked", "gen-lk", 'trail recall "lock"') == repo_b.resolve()


def test_round5_uv_project_and_output_redirections_gate_original_repo(tmp_path: Path) -> None:
    """Regression (round 5 blocker 2): `uv --project` and output redirections / `tee` targeting uncredited A are denied while real B-only commands stay allowed."""
    repo_a = _make_trail_repo(tmp_path / "repo_a")
    repo_b = _make_trail_repo(tmp_path / "repo_b")
    remind.record_recall(repo_b, "s-r5-b")

    # Commands running from uncredited A that write into A must be DENIED even though B is credited.
    for cmd in (
        f'uv run --project "{repo_b}" --no-sync ruff format main.py',
        f'uv run --project="{repo_b}" ruff format main.py',
        f'git -C "{repo_b}" status --short > status.txt',
        f'git -C "{repo_b}" status --short >> status.txt',
        f'git -C "{repo_b}" status --short &> status.txt',
        f'git -C "{repo_b}" status --short >| status.txt',
        f'git -C "{repo_b}" status --short | tee status.txt',
    ):
        out = hook.handle(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "s-r5-b",
                "cwd": str(repo_a),
                "tool_name": "Bash",
                "tool_input": {"command": cmd},
            },
            repo_a,
            agent="claude",
        )
        assert out is not None and out["hookSpecificOutput"]["permissionDecision"] == "deny", cmd

    # Real B-only commands (including `--directory`, redirect into B, tee into B, cd into B + redirect) stay ALLOWED.
    for allowed in (
        f'uv --directory "{repo_b}" run --no-sync ruff format main.py',
        f'git -C "{repo_b}" status --short > "{repo_b}/status.txt"',
        f'git -C "{repo_b}" status --short | tee "{repo_b}/status.txt"',
        f'cd "{repo_b}" && git status --short > status.txt',
    ):
        assert (
            hook.handle(
                {
                    "hook_event_name": "PreToolUse",
                    "session_id": "s-r5-b",
                    "cwd": str(repo_a),
                    "tool_name": "Bash",
                    "tool_input": {"command": allowed},
                },
                repo_a,
                agent="claude",
            )
            is None
        ), allowed


def test_round5_script_runners_extra_args_and_git_grep_pager_denied() -> None:
    """Regressions (round 5 blocker 3 & follow-up): script runners disallow extra args / --fix / --write; git grep denies -O<cmd>."""
    for allowed in (
        "npm test",
        "pnpm test",
        "yarn test",
        "bun test",
        "npm run test",
        "npm run lint",
        "pnpm run typecheck",
        "yarn run check",
        "git grep foo",
        "git grep -n foo",
        "git grep -- -Ovim",
    ):
        assert hook.is_readonly_shell(allowed), allowed

    for blocked in (
        "npm run lint -- --fix",
        "npm run lint --write",
        "npm test -- --fix",
        "npm test -- -u",
        "pnpm run lint --fix",
        "yarn run test --watch",
        "bun run lint --extra",
        "pytest --fix",
        "jest --write",
        "git grep -O vim foo",
        "git grep -Ovim foo",
        "git grep -nOvim foo",
        "git grep --open-files-in-pager=vim foo",
    ):
        assert not hook.is_readonly_shell(blocked), blocked
