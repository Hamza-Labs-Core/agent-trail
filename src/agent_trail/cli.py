"""trail: the agent trail's checker and tools.

Commands:
    check                     validate every event and snapshot (CI runs this)
    missing [--ref R] [--pr N]
                              merged pull requests with no event, up to R (default HEAD);
                              with --pr, exit 1 when N is one of them
    index [--ref R]           print the Index table for the events at R (default: the tree)
    skeleton --tag vX.Y.Z     print a new snapshot: the last snapshot's lessons carried
                              forward, the events since it to fold in, the computed tables
    unsnapshotted             print the tags that have no snapshot yet, oldest first
    recall [QUERY] [--limit N] [--all]
                              the lessons that bear on QUERY, best first: the current
                              snapshot's items and the events since it (--all: every
                              event); with no query, what the lessons cover
    dupes [PATH] [--threshold T]
                              groups of a snapshot's items that say nearly the same thing
    size [PATH]               the characters in each lesson section of a snapshot (default:
                              the current one) against snapshots.budget; exit 1 when over
    section PATH NAME [--set FILE]
                              print one section of a snapshot, or replace its body with
                              FILE's text (- for stdin), so a section can be compressed alone
    init [--agent A ...]      write .trail.toml and the trail's folders; with --agent, the
                              files that make an agent follow the trail (claude, codex,
                              cursor, gemini, antigravity, agents: a generic AGENTS.md block)
    remind [--pr N ...] [--days D] [--json] [--strict]
                              what the trail is missing now: the given merged pull requests
                              (or those merged in the last D days, default 14) with no
                              event on any branch, and the tags with no snapshot
    is-trail-only RANGE       exit 0 when RANGE (A..B, or one commit: its change from its
                              first parent) changes only trail paths, 1 when it changes others
    hook --agent A            a coding agent's session/tool hook (claude, codex, cursor,
                              gemini, antigravity); reads JSON on stdin, always exits 0

Settings come from .trail.toml at the repository root (`trail init` writes one).
Standard library only; git is the only outside program.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__, core, hook, integrations, recall
from . import config as config_mod
from . import remind as remind_mod
from .config import CONFIG_NAME, Config, ConfigError
from .core import TrailError


def _cfg(a: argparse.Namespace) -> Config:
    root = Path(a.root).resolve() if a.root else config_mod.find_root()
    return config_mod.load(root)


def cmd_init(cfg: Config, force: bool, agents: list[str]) -> int:
    path = cfg.root / CONFIG_NAME
    wrote = []
    if path.exists() and not force:
        if not agents:
            print(f"trail: {path} exists (pass --force to overwrite it)", file=sys.stderr)
            return 1
    else:
        path.write_text(config_mod.TEMPLATE, encoding="utf-8")
        wrote.append(CONFIG_NAME)
    fresh = config_mod.load(cfg.root)
    for d in (fresh.events, fresh.snapshots):
        p = cfg.root / d
        p.mkdir(parents=True, exist_ok=True)
        if not any(p.iterdir()):
            (p / ".gitkeep").write_text("", encoding="utf-8")
            wrote.append(f"{d}/")
    for agent in dict.fromkeys(agents):
        wrote += integrations.init_agent(fresh, agent)
    print(f"trail: wrote {', '.join(wrote) if wrote else 'nothing new'}")
    return 0


def cmd_size(cfg: Config, path: str | None) -> int:
    rel = path or cfg.current
    p = Path(rel) if Path(rel).is_absolute() else cfg.root / rel
    if not p.is_file():
        raise TrailError(f"{rel}: no such snapshot")
    text = p.read_text(encoding="utf-8")
    sizes = core.lesson_sizes(text, rel)
    total = sum(sizes.values())
    for name, n in sizes.items():
        print(f"{name:<16} {n:>8}")
    over = bool(cfg.budget) and total > cfg.budget
    budget = f" of {cfg.budget} (snapshots.budget)" if cfg.budget else " (no budget)"
    print(f"{'lessons':<16} {total:>8}{budget}{f', over by {total - cfg.budget}' if over else ''}")
    for name in ("Missing events", "Index"):
        try:
            print(f"{name:<16} {len(core.get_section(text, name)):>8}  (computed; not counted)")
        except TrailError:
            pass
    return 1 if over else 0


def cmd_section(cfg: Config, path: str, name: str, new: str | None) -> int:
    p = Path(path) if Path(path).is_absolute() else cfg.root / path
    if not p.is_file():
        raise TrailError(f"{path}: no such file")
    text = p.read_text(encoding="utf-8")
    if new is None:
        print(core.get_section(text, name))
        return 0
    body = sys.stdin.read() if new == "-" else Path(new).read_text(encoding="utf-8")
    p.write_text(core.set_section(text, name, body), encoding="utf-8")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="trail", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False
    )
    ap.add_argument("--version", action="version", version=f"agent-trail {__version__}")
    ap.add_argument("--root", help="the repository root (default: the nearest folder with a .trail.toml, else git's top level)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="validate every event and snapshot", allow_abbrev=False)
    c.add_argument("--no-git", action="store_true", help="skip the checks that need tags and history")
    m = sub.add_parser("missing", help="merged pull requests with no event", allow_abbrev=False)
    m.add_argument("--ref", default="HEAD")
    m.add_argument("--pr", type=int, help="exit 1 when this pull request is missing its event")
    i = sub.add_parser("index", help="print the Index table", allow_abbrev=False)
    i.add_argument("--ref", default=None)
    s = sub.add_parser("skeleton", help="print a new snapshot to finish", allow_abbrev=False)
    s.add_argument("--tag", required=True)
    sub.add_parser("unsnapshotted", help="tags with no snapshot yet", allow_abbrev=False)
    q = sub.add_parser("recall", help="the lessons that bear on a topic, best first", allow_abbrev=False)
    q.add_argument("query", nargs="*", help="a few words about the task")
    q.add_argument("--limit", type=int, default=12)
    q.add_argument("--all", action="store_true", help="search every event, not only those since the snapshot")
    d = sub.add_parser("dupes", help="a snapshot's items that say nearly the same thing", allow_abbrev=False)
    d.add_argument("path", nargs="?", help="the snapshot (default: the current one)")
    d.add_argument("--threshold", type=float, default=0.2, help="the share of words two items must have in common (0 to 1)")
    z = sub.add_parser("size", help="a snapshot's lesson sizes against snapshots.budget", allow_abbrev=False)
    z.add_argument("path", nargs="?", help="the snapshot (default: the current one)")
    x = sub.add_parser("section", help="print or replace one section of a snapshot", allow_abbrev=False)
    x.add_argument("path")
    x.add_argument("name", help='the section, e.g. "What we learned"')
    x.add_argument("--set", dest="new", metavar="FILE", help="replace its body with FILE's text (- for stdin)")
    n = sub.add_parser("init", help="write .trail.toml, the folders, and an agent's files", allow_abbrev=False)
    n.add_argument("--force", action="store_true", help="overwrite .trail.toml")
    n.add_argument("--agent", action="append", default=[], choices=integrations.AGENTS, help="repeatable")
    r = sub.add_parser("remind", help="merged pull requests with no event, tags with no snapshot", allow_abbrev=False)
    r.add_argument("--pr", type=int, action="append", default=[], help="a pull request this session merged (repeatable)")
    r.add_argument("--days", type=int, default=14, help="without --pr: those merged in the last D days")
    r.add_argument("--no-tags", action="store_true", help="leave out the tags with no snapshot")
    r.add_argument("--no-fetch", action="store_true", help="don't fetch the main branch and tags first")
    r.add_argument("--json", action="store_true")
    r.add_argument("--strict", action="store_true", help="exit 1 when anything is missing")
    t = sub.add_parser("is-trail-only", help="exit 0 when a range changes only the trail", allow_abbrev=False)
    t.add_argument("range")
    t.add_argument("--quiet", "-q", action="store_true")
    h = sub.add_parser("hook", help="a coding agent's session hook", allow_abbrev=False)
    h.add_argument("--agent", default="claude", choices=hook.AGENTS)
    a = ap.parse_args(argv)
    if a.cmd == "hook":
        return hook.main(a.agent)
    try:
        cfg = _cfg(a)
        if a.cmd == "init":
            return cmd_init(cfg, a.force, a.agent)
        if a.cmd == "remind":
            if not cfg.found:
                print(f"trail: no {CONFIG_NAME} here (trail init writes one)", file=sys.stderr)
                return 2
            rem = remind_mod.remind(cfg.root, cfg, set(a.pr), a.days, not a.no_tags, not a.no_fetch)
            if a.json:
                print(json.dumps(rem.as_json()))
            else:
                print(rem.text(cfg) if rem else "trail: nothing missing")
            return 1 if (a.strict and rem) else 0
        if a.cmd == "check":
            errs = core.check(cfg, verify_git=not a.no_git)
            for e in errs:
                print(e, file=sys.stderr)
            events, _ = core.load_events(None, cfg)
            print(f"trail: {'ok' if not errs else f'{len(errs)} problem(s)'} ({len(events)} events)")
            return 1 if errs else 0
        if a.cmd == "missing":
            events, _ = core.load_events(a.ref, cfg)
            rows = core.missing(a.ref, events, cfg)
            if a.pr is not None:
                gone = any(r[0] == a.pr for r in rows)
                print(f"#{a.pr}: {'no event' if gone else 'has an event, or needs none'}")
                return 1 if gone else 0
            print(core.missing_table(rows))
        elif a.cmd == "index":
            events, _ = core.load_events(a.ref, cfg)
            print(core.index_table(events))
        elif a.cmd == "skeleton":
            print(core.skeleton(a.tag, cfg))
        elif a.cmd == "recall":
            print(recall.recall(cfg, " ".join(a.query), a.limit, a.all))
        elif a.cmd == "dupes":
            rel = a.path or cfg.current
            p = Path(rel) if Path(rel).is_absolute() else cfg.root / rel
            if not p.is_file():
                raise TrailError(f"{rel}: no such snapshot")
            print(recall.dupes_report(rel, p.read_text(encoding="utf-8"), a.threshold))
        elif a.cmd == "size":
            return cmd_size(cfg, a.path)
        elif a.cmd == "section":
            return cmd_section(cfg, a.path, a.name, a.new)
        elif a.cmd == "unsnapshotted":
            for tag in core.tags_without_snapshot(cfg):
                print(tag)
        elif a.cmd == "is-trail-only":
            files = core.changed_files(a.range, cfg)
            others = [f for f in files if not cfg.is_trail_only(f)]
            if not a.quiet:
                if not files:
                    print(f"{a.range}: changes nothing")
                elif others:
                    print(f"{a.range}: changes more than the trail, e.g. {', '.join(others[:5])}")
                else:
                    print(f"{a.range}: changes only the trail ({len(files)} file(s))")
            return 1 if others else 0
    except (TrailError, ConfigError) as e:
        print(f"trail: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
