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
