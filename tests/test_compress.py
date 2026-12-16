"""Large trails: the snapshot budget, `trail size` and `trail section` (compressing a snapshot
one section at a time), `trail recall` (querying the lessons instead of reading them all) and
`trail dupes` (finding the items to merge)."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest
from test_trail import snapshot

from agent_trail import core, recall
from agent_trail.cli import main
from agent_trail.config import Config, ConfigError, parse
from conftest import GOOD, MAKTABA_TOML, g, merge_pr, write


def tagged_snapshot(repo: Path, cfg: Config, body: dict[str, str]) -> str:
    merge_pr(repo, 700, {"a.txt": "a", "docs/trail/events/0700-a.md": GOOD})
    g(repo, "tag", "v0.4.0")
    text = snapshot(cfg, "v0.4.0", body)
    write(repo, "docs/trail/snapshots/v0.4.0.md", text)
    write(repo, "docs/trail/current.md", text)
    return text


# ---- the budget -----------------------------------------------------------------------


def test_the_budget_defaults_on_and_refuses_a_negative() -> None:
    assert Config().budget == 40000
    assert parse(MAKTABA_TOML + "[snapshots]\nbudget = 0\n", Path.cwd()).budget == 0
    with pytest.raises(ConfigError, match=r"snapshots\.budget"):
        parse("[snapshots]\nbudget = -1\n", Path.cwd())


def test_check_fails_while_the_newest_snapshot_is_over_the_budget(repo: Path, cfg: Config) -> None:
    item = "- The cache is keyed by path, not by id. (#700)"
    tagged_snapshot(repo, cfg, {"What we learned": "\n".join([item] * 4)})
    small = dataclasses.replace(cfg, budget=100)
    [err] = core.check(small)
    assert "over snapshots.budget (100)" in err and "trail size" in err
    assert core.check(dataclasses.replace(cfg, budget=0)) == []
    assert core.check(cfg) == []  # the default budget is far above this


def test_only_the_newest_snapshot_is_held_to_the_budget(repo: Path, cfg: Config) -> None:
    long = "\n".join(["- The cache is keyed by path, not by id. (#700)"] * 4)
    tagged_snapshot(repo, cfg, {"What we learned": long})
    merge_pr(repo, 701, {"b.txt": "b", "docs/trail/events/0701-b.md": GOOD.replace("700", "701")})
    g(repo, "tag", "v0.4.1")
    new = snapshot(cfg, "v0.4.1", {"What we learned": "- Keyed by path. (#700)"}, built="v0.4.0")
    write(repo, "docs/trail/snapshots/v0.4.1.md", new)
    write(repo, "docs/trail/current.md", new)
    assert core.check(dataclasses.replace(cfg, budget=100)) == []


def test_the_skeleton_says_how_much_it_carried_and_when_to_compress(repo: Path, cfg: Config) -> None:
    tagged_snapshot(repo, cfg, {"Keep doing": "- Key caches by id. (#700)"})
    merge_pr(repo, 701, {"b.txt": "b", "docs/trail/events/0701-b.md": GOOD.replace("700", "701")})
    g(repo, "tag", "v0.4.1")
    carried = len("- Key caches by id. (#700)")
    assert f"size: {carried} characters of lessons carried forward; snapshots.budget is 40000" in core.skeleton("v0.4.1", cfg)
    over = core.skeleton("v0.4.1", dataclasses.replace(cfg, budget=10))
    assert "OVER snapshots.budget (10)" in over and "Compress them: merge items" in over
    # the size lines are inside the comment the session deletes
    comment = over[over.index("<!--") : over.index("-->")]
    assert "OVER" in comment


# ---- size and section -----------------------------------------------------------------


def test_size_reports_each_section_and_exits_1_over_the_budget(
    repo: Path, cfg: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    tagged_snapshot(repo, cfg, {"Open": "- Finish the thing, issue #12. (#700)"})
    assert main(["--root", str(repo), "size"]) == 0
    out = capsys.readouterr().out
    assert "Open" in out and "of 40000 (snapshots.budget)" in out and "Index" in out
    write(repo, ".trail.toml", MAKTABA_TOML + "[snapshots]\nbudget = 10\n")
    assert main(["--root", str(repo), "size", "docs/trail/snapshots/v0.4.0.md"]) == 1
    assert "over by" in capsys.readouterr().out
    assert main(["--root", str(repo), "size", "nope.md"]) == 2


def test_section_prints_and_replaces_one_section(
    repo: Path, cfg: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tagged_snapshot(repo, cfg, {"Keep doing": "- One. (#700)\n- Two. (#700)", "Open": "- Later. (#700)"})
    rel = "docs/trail/snapshots/v0.4.0.md"
    assert main(["--root", str(repo), "section", rel, "Keep doing"]) == 0
    assert capsys.readouterr().out == "- One. (#700)\n- Two. (#700)\n"
    part = tmp_path / "part.md"
    part.write_text("- One and two. (#700)\n", encoding="utf-8")
    assert main(["--root", str(repo), "section", rel, "Keep doing", "--set", str(part)]) == 0
    text = (repo / rel).read_text(encoding="utf-8")
    assert "## Keep doing\n\n- One and two. (#700)\n\n## Stop doing\n" in text
    assert "- Later. (#700)" in text
    write(repo, "docs/trail/current.md", text)
    assert core.check(cfg) == []  # still a valid snapshot
    assert main(["--root", str(repo), "section", rel, "Nope"]) == 2


def test_set_section_handles_the_last_section_and_an_empty_body() -> None:
    text = "## A\n\nold\n\n## B\n\nlast\n"
    assert core.set_section(text, "B", "new") == "## A\n\nold\n\n## B\n\nnew\n"
    assert core.set_section(text, "A", "") == "## A\n\n## B\n\nlast\n"
    assert core.get_section(core.set_section(text, "A", "  x  \n"), "A") == "x"


# ---- recall ---------------------------------------------------------------------------


LESSONS = {
    "Keep doing": "**CI**\n- Run the migration rehearsal before tagging. (#700)\n- Keep tests fast. (#700)",
    "What we learned": "- Postgres advisory locks outlive the session's transaction. (#700)\n- Fonts load late. (#700)",
}


def test_recall_ranks_the_snapshot_and_the_newer_events(repo: Path, cfg: Config) -> None:
    tagged_snapshot(repo, cfg, LESSONS)
    newer = GOOD.replace("700", "701").replace("- The cache is keyed by path, not by id.", "- Postgres locks need a timeout.")
    merge_pr(repo, 701, {"docs/trail/events/0701-locks.md": newer})
    out = recall.recall(cfg, "postgres locks")
    lines = out.splitlines()
    assert lines[0].startswith('trail recall: 2 of 2 matching lessons for "postgres locks"')
    assert "1 newer event(s)" in lines[0]
    assert any("[What we learned] Postgres advisory locks" in x for x in lines)
    assert any("[0701-locks: What we learned] Postgres locks need a timeout. (0701-locks)" in x for x in lines)
    # the event the snapshot already covers is searched only with everything=True
    assert "0700-a" not in recall.recall(cfg, "cache keyed path")
    assert "0700-a: What we learned" in recall.recall(cfg, "cache keyed path", everything=True)


def test_recall_keeps_groups_limits_and_says_when_nothing_matches(repo: Path, cfg: Config) -> None:
    tagged_snapshot(repo, cfg, LESSONS)
    assert "[Keep doing / CI] Run the migration rehearsal" in recall.recall(cfg, "rehearsal")
    assert "nothing in" in recall.recall(cfg, "kubernetes")
    limited = recall.recall(cfg, "postgres rehearsal tests fonts", limit=1)
    assert len([x for x in limited.splitlines() if x.startswith("- ")]) == 1 and "(more: --limit" in limited
    toc = recall.recall(cfg, "")
    assert "Keep doing: 2 item(s)" in toc and "What we learned: 2 item(s)" in toc


def test_recall_searches_every_event_before_the_first_snapshot(repo: Path, cfg: Config) -> None:
    merge_pr(repo, 700, {"docs/trail/events/0700-a.md": GOOD})
    assert "stale cache" in recall.recall(cfg, "stale cache")


def test_recall_from_the_command_line(repo: Path, cfg: Config, capsys: pytest.CaptureFixture[str]) -> None:
    tagged_snapshot(repo, cfg, LESSONS)
    assert main(["--root", str(repo), "recall", "advisory", "locks", "--limit", "3"]) == 0
    assert "Postgres advisory locks" in capsys.readouterr().out


def test_tokens_stem_and_drop_stopwords() -> None:
    assert recall.tokens("The migrations are running in `trail.toml`") == ["migration", "runn", "trail.toml"]
    assert recall.tokens("Migration ran") == ["migration", "ran"]


# ---- dupes ----------------------------------------------------------------------------


def test_dupes_groups_items_that_say_nearly_the_same_thing(repo: Path, cfg: Config, capsys: pytest.CaptureFixture[str]) -> None:
    body = {
        "Keep doing": "- Check the PR is mergeable after every push before arming a watcher. (#700)",
        "Stop doing": "- Arming a watcher after a push before checking the PR is mergeable. (#700)\n"
        "- Piping into head under pipefail. (#700)",
        "What we learned": "- Fonts load late on the TV. (#700)",
    }
    text = tagged_snapshot(repo, cfg, body)
    [group] = recall.dupes(recall.snapshot_items("s.md", text))
    assert {it.section for it in group} == {"Keep doing", "Stop doing"}
    assert main(["--root", str(repo), "dupes"]) == 0
    out = capsys.readouterr().out
    assert "1 group(s), 2 of 4 items" in out and "Fonts" not in out
    assert "no near-duplicates" in recall.dupes_report("s.md", text, threshold=0.99)


# ---- session-start digest -------------------------------------------------------------


def test_digest_uses_current_snapshot_most_cited_and_newest_first(repo: Path, cfg: Config) -> None:
    e1 = GOOD.replace("pr: 700", "pr: 700").replace("date: 2026-11-06", "date: 2026-11-01")
    e2 = GOOD.replace("pr: 700", "pr: 701").replace("date: 2026-11-06", "date: 2026-11-05")
    e3 = GOOD.replace("pr: 700", "pr: 702").replace("date: 2026-11-06", "date: 2026-11-10")
    merge_pr(repo, 700, {"a.txt": "a", "docs/trail/events/0700-old.md": e1})
    merge_pr(repo, 701, {"b.txt": "b", "docs/trail/events/0701-mid.md": e2})
    merge_pr(repo, 702, {"c.txt": "c", "docs/trail/events/0702-new.md": e3})
    g(repo, "tag", "v0.4.0")
    body = {
        "Keep doing": (
            "- Old single-cited lesson. (#700)\n"
            "- Newest single-cited lesson. (#702)\n"
            "- Recurring multi-cited lesson. (#700, #701)"
        ),
        "What we learned": "- Mid-age lesson. (#701)",
    }
    text = snapshot(cfg, "v0.4.0", body)
    write(repo, "docs/trail/snapshots/v0.4.0.md", text)
    write(repo, "docs/trail/current.md", text)
    out = recall.digest(cfg)
    assert out.startswith("Trail digest (docs/trail/current.md;")
    assert out.index("Recurring multi-cited") < out.index("Newest single-cited")
    assert out.index("Newest single-cited") < out.index("Mid-age lesson")
    assert out.index("Mid-age lesson") < out.index("Old single-cited")


def test_digest_before_first_snapshot_uses_newest_events_titles_and_first_lines(repo: Path, cfg: Config) -> None:
    e_old = (
        GOOD.replace("title: A change", "title: Older event")
        .replace("date: 2026-11-06", "date: 2026-11-01")
        .replace("Built the thing; the first guess (a race) was wrong, the cause was a stale cache.", "Old first line.")
    )
    e_new = (
        GOOD.replace("pr: 700", "pr: 705")
        .replace("title: A change", "title: Newer event")
        .replace("date: 2026-11-06", "date: 2026-11-12")
        .replace("Built the thing; the first guess (a race) was wrong, the cause was a stale cache.", "New first line.")
    )
    write(repo, "docs/trail/events/0700-old.md", e_old)
    write(repo, "docs/trail/events/0705-new.md", e_new)
    out = recall.digest(cfg)
    assert "0705-new: Newer event — New first line." in out
    assert "0700-old: Older event — Old first line." in out
    assert out.index("0705-new") < out.index("0700-old")


def test_digest_is_bounded_and_can_be_disabled(repo: Path, cfg: Config) -> None:
    for i in range(40):
        n = 700 + i
        ev = (
            GOOD.replace("pr: 700", f"pr: {n}")
            .replace("title: A change", f"title: Event number {n} with a descriptive title")
            .replace("date: 2026-11-06", f"date: 2026-11-{(i % 28) + 1:02d}")
            .replace(
                "Built the thing; the first guess (a race) was wrong, the cause was a stale cache.",
                f"Lesson {n}: " + "important detail " * 8,
            )
        )
        write(repo, f"docs/trail/events/{n:04d}-ev-{n}.md", ev)
    default_out = recall.digest(cfg)
    assert 0 < len(default_out) <= 3000
    assert "more; run `trail recall" in default_out
    small_out = recall.digest(cfg, max_chars=300)
    assert 0 < len(small_out) <= 300
    assert recall.digest(dataclasses.replace(cfg, digest_chars=0)) == ""


def test_digest_returns_empty_on_empty_trail(repo: Path, cfg: Config) -> None:
    assert recall.digest(cfg) == ""


def test_digest_scans_for_secrets_and_extra_secrets_and_drops_failing_docs(repo: Path, cfg: Config) -> None:
    """Regression (blocker 1): documents failing core.scan_text must never enter the digest."""
    secret_cfg = dataclasses.replace(cfg, extra_secrets=("ACME-[0-9]{6}",))
    clean_ev = GOOD.replace("Built the thing; the first guess (a race) was wrong, the cause was a stale cache.", "Clean lesson.")
    cred_ev = GOOD.replace("pr: 700", "pr: 701").replace(
        "Built the thing; the first guess (a race) was wrong, the cause was a stale cache.",
        "Leaked password: hunter2hunter2 in logs.",
    )
    extra_ev = GOOD.replace("pr: 700", "pr: 702").replace(
        "Built the thing; the first guess (a race) was wrong, the cause was a stale cache.",
        "Internal token ACME-123456 should never appear.",
    )
    write(repo, "docs/trail/events/0700-clean.md", clean_ev)
    write(repo, "docs/trail/events/0701-cred.md", cred_ev)
    write(repo, "docs/trail/events/0702-extra.md", extra_ev)
    out = recall.digest(secret_cfg)
    assert "Clean lesson." in out
    assert "hunter2hunter2" not in out and "0701-cred" not in out
    assert "ACME-123456" not in out and "0702-extra" not in out

    # Now put a secret inside current.md: the snapshot must be excluded completely.
    merge_pr(repo, 703, {"d.txt": "d", "docs/trail/events/0703-ok.md": clean_ev.replace("700", "703")})
    g(repo, "tag", "v0.4.0")
    tainted_snap = snapshot(
        secret_cfg,
        "v0.4.0",
        {"What we learned": "- Never commit ACME-654321 or password: hunter2hunter2. (#703)"},
    )
    write(repo, "docs/trail/snapshots/v0.4.0.md", tainted_snap)
    write(repo, "docs/trail/current.md", tainted_snap)
    out2 = recall.digest(secret_cfg)
    assert "ACME-654321" not in out2 and "hunter2hunter2" not in out2
    assert "docs/trail/current.md" not in out2


def test_digest_drops_oversized_items_instead_of_cutting_citations_or_code(repo: Path, cfg: Config) -> None:
    """Regression (blocker 6): never cut mid-item into broken citations like `(#12…` or unclosed backticks."""
    merge_pr(repo, 700, {"a.txt": "a", "docs/trail/events/0700-a.md": GOOD})
    g(repo, "tag", "v0.4.0")
    long_item = "- Never pass `--very-long-flag-name` to `some-command` when running `something-else` in CI. (#700)"
    short_item = "- Keep `tests` fast. (#700)"
    text = snapshot(cfg, "v0.4.0", {"Keep doing": f"{long_item}\n{short_item}"})
    write(repo, "docs/trail/snapshots/v0.4.0.md", text)
    write(repo, "docs/trail/current.md", text)
    # Limit is large enough for header + short_item + footer, too small for long_item.
    out = recall.digest(cfg, max_chars=140)
    assert 0 < len(out) <= 140
    assert short_item[2:] in out
    assert "…" not in out
    assert "(--very-long" not in out and "`--very-long" not in out
    assert out.count("`") % 2 == 0
    # When even the shortest item doesn't fit whole, return empty rather than cutting.
    assert recall.digest(cfg, max_chars=70) == ""


def test_digest_before_first_snapshot_reads_only_newest_n_events(
    repo: Path, cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression (item 10): before the first snapshot, read at most MAX_DIGEST_EVENTS newest files."""
    for i in range(1, 81):
        ev = (
            GOOD.replace("pr: 700", f"pr: {i}")
            .replace("title: A change", f"title: Event {i}")
            .replace("date: 2026-11-06", f"date: 2026-{(i % 12) + 1:02d}-{(i % 28) + 1:02d}")
            .replace("Built the thing; the first guess (a race) was wrong, the cause was a stale cache.", f"Line {i}.")
        )
        write(repo, f"docs/trail/events/{i:04d}-ev-{i}.md", ev)
    reads: list[str] = []
    real_read_text = Path.read_text

    def spy_read_text(self: Path, *args: object, **kwargs: object) -> str:
        if self.parent.name == "events":
            reads.append(self.name)
        return real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", spy_read_text)
    out = recall.digest(cfg)
    assert len(reads) <= recall.MAX_DIGEST_EVENTS
    assert "0080-ev-80.md" in reads and "0001-ev-1.md" not in reads
    assert "Event 80" in out


def test_digest_picks_newest_events_by_date_not_only_filename(repo: Path, cfg: Config) -> None:
    """Regression (round 2 follow-up 7): a low PR number with the newest date must not be skipped."""
    for i in range(10, 50):
        ev = (
            GOOD.replace("pr: 700", f"pr: {i}")
            .replace("title: A change", f"title: Old event {i}")
            .replace("date: 2026-11-06", "date: 2026-01-01")
            .replace("Built the thing; the first guess (a race) was wrong, the cause was a stale cache.", f"Old {i}.")
        )
        write(repo, f"docs/trail/events/{i:04d}-old-{i}.md", ev)
    newest_by_date = (
        GOOD.replace("pr: 700", "pr: 2")
        .replace("title: A change", "title: Late post-merge lesson")
        .replace("date: 2026-11-06", "date: 2026-12-15")
        .replace("Built the thing; the first guess (a race) was wrong, the cause was a stale cache.", "Newest by date.")
    )
    write(repo, "docs/trail/events/0002-late.md", newest_by_date)
    out = recall.digest(cfg)
    assert "0002-late: Late post-merge lesson — Newest by date." in out
    assert out.index("0002-late") < out.index("Old event")


def test_digest_drops_output_when_slow_read_exceeds_deadline(repo: Path, cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression (round 2 follow-up 7): if a read finishes after the deadline, digest returns empty."""
    write(repo, "docs/trail/events/0700-slow.md", GOOD)
    now = [100.0]
    monkeypatch.setattr(recall.time, "monotonic", lambda: now[0])
    real_read_text = Path.read_text

    def slow_read_text(self: Path, *args: object, **kwargs: object) -> str:
        if self.name == "0700-slow.md":
            now[0] += 1.25  # simulates a 1.25 s read past a 1.0 s deadline
        return real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", slow_read_text)
    assert recall.digest(cfg, deadline=101.0) == ""


def test_digest_reads_crlf_event_front_matter_date(repo: Path, cfg: Config) -> None:
    """Regression (round 3 bug 11): CRLF front matter date is parsed by the same reader as core.parse."""
    for i in range(10, 45):
        ev = GOOD.replace("pr: 700", f"pr: {i}").replace("date: 2026-11-06", "date: 2026-01-01")
        write(repo, f"docs/trail/events/{i:04d}-old-{i}.md", ev)
    crlf_ev = (
        GOOD.replace("pr: 700", "pr: 3")
        .replace("title: A change", "title: CRLF newest lesson")
        .replace("date: 2026-11-06", "date: 2026-12-20")
        .replace("\n", "\r\n")
    )
    (repo / "docs/trail/events/0003-crlf.md").write_bytes(crlf_ev.encode("utf-8"))
    out = recall.digest(cfg)
    assert "0003-crlf: CRLF newest lesson" in out
