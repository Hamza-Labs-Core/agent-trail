"""`trail recall` and `trail dupes`: the trail as a store a session queries, not a file it reads.

A session's context is the scarce thing. Reading the whole current snapshot costs every
session the same tokens, whatever its task (a 900-event trail's snapshot was ~110k tokens).
`recall` ranks the lessons against the task and prints only the best few, with their
citations; the rest stays on disk.

The lessons are the newest snapshot's items plus the events added since it (not folded in
yet), or every event with `everything=True`. The markdown in git stays the source of truth
(reviewable, mergeable, checked in CI); the index is built from it on each query (BM25, which
needs no model and takes well under a second for a thousand events), so it can never be stale
and nothing binary is committed.

`dupes` finds items in a snapshot that say nearly the same thing (word overlap), so the session
or agent compressing a snapshot merges them without reading every pair.
"""

from __future__ import annotations

import math
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from . import core
from .config import Config

WORD_RE = re.compile(r"[a-z0-9][a-z0-9_]*(?:[.\-/][a-z0-9_]+)*")
# words too common to tell lessons apart
STOP = set(
    """a about after again all also an and any are as at be because been before being but by can
    could did do does doing don't each for from had has have how if in into is it its itself just
    more most no not of on once only or other our out over own same should so some such than that
    the their them then there these they this those through to too under until up very was we
    were what when where which while who why will with would you your""".split()  # noqa: SIM905
)
EVENT_SECTIONS = ["What happened", "What we learned", "Keep doing", "Stop doing", "Open"]


def _stem(w: str) -> str:
    for suffix in ("ing", "ed", "es", "s"):
        if len(w) > len(suffix) + 3 and w.endswith(suffix) and not w.endswith("ss"):
            return w[: -len(suffix)]
    return w


def tokens(text: str) -> list[str]:
    return [_stem(w) for w in WORD_RE.findall(text.lower()) if w not in STOP and len(w) > 1]


@dataclass
class Item:
    text: str  # the lesson, one line
    section: str  # Keep doing, What we learned, ... (What happened for an event's summary)
    source: str  # the snapshot or event file it came from
    group: str = ""  # a snapshot's **Group** subheading, if any
    event: str = ""  # the event's name, for an item from an event (empty: from a snapshot)
    terms: list[str] = field(default_factory=list)

    def label(self) -> str:
        where = self.section + (f" / {self.group}" if self.group else "")
        return f"{self.event}: {where}" if self.event else where


def _bullets(body: str) -> list[tuple[str, str]]:
    """(group, item) for each `- ` item in a section body; a continuation line joins its item;
    a paragraph that isn't a list is one item."""
    out: list[tuple[str, str]] = []
    group = ""
    para: list[str] = []

    def flush() -> None:
        if para:
            out.append((group, " ".join(para)))
            para.clear()

    for raw in body.splitlines():
        line = raw.strip()
        m = re.fullmatch(r"\*\*(.+?)\*\*:?", line)
        if not line or line.startswith("<!--"):
            flush()
        elif m:
            flush()
            group = m.group(1)
        elif line.startswith(("- ", "* ")):
            flush()
            para.append(line[2:].strip())
        else:
            para.append(line)
    flush()
    return out


def snapshot_items(path: str, text: str) -> list[Item]:
    doc = core.parse(path, text)
    return [Item(t, name, path, g) for name in core.LESSON_SECTIONS for g, t in _bullets(doc.sections.get(name, ""))]


def event_items(path: str, text: str) -> list[Item]:
    try:
        doc = core.parse(path, text)
    except core.TrailError:
        return []
    stem = Path(path).stem
    return [
        Item(f"{t} ({stem})", name, path, g, stem) for name in EVENT_SECTIONS for g, t in _bullets(doc.sections.get(name, ""))
    ]


def _event_files(cfg: Config) -> dict[str, str]:
    return {p: t for p, t in core.files_at(None, cfg.events, cfg).items() if Path(p).name.lower() != "readme.md"}


def corpus(cfg: Config, everything: bool = False) -> tuple[list[Item], str]:
    """The items to search, and a line saying what they are."""
    cur = cfg.root / cfg.current
    events = _event_files(cfg)
    items: list[Item] = []
    if everything or not cur.is_file():
        for p, t in events.items():
            items += event_items(p, t)
        what = f"{len(events)} events"
        if cur.is_file():
            items += snapshot_items(cfg.current, cur.read_text(encoding="utf-8"))
            what = f"{cfg.current} and {what}"
        return items, what
    text = cur.read_text(encoding="utf-8")
    items = snapshot_items(cfg.current, text)
    sha = str(core.parse(cfg.current, text).meta.get("up_to_commit", ""))
    try:
        seen = set(core.git(cfg, "ls-tree", "-r", "--name-only", sha, "--", cfg.events, timeout=20).split())
    except core.TrailError:
        seen = set()  # no history here: treat every event as new
    new = {p: t for p, t in events.items() if p not in seen}
    for p, t in new.items():
        items += event_items(p, t)
    return items, f"{cfg.current} and {len(new)} newer event(s)"


def rank(items: list[Item], query: str, k1: float = 1.5, b: float = 0.75) -> list[tuple[float, Item]]:
    """BM25: the items that share the query's rarer words score highest."""
    q = set(tokens(query))
    if not q or not items:
        return []
    for it in items:
        if not it.terms:
            it.terms = tokens(f"{it.group} {it.text}")
    n = len(items)
    avg = sum(len(it.terms) for it in items) / n or 1.0
    df: Counter[str] = Counter()
    for it in items:
        df.update(set(it.terms) & q)
    idf = {w: math.log(1 + (n - df[w] + 0.5) / (df[w] + 0.5)) for w in q}
    scored = []
    for it in items:
        tf = Counter(w for w in it.terms if w in q)
        if not tf:
            continue
        norm = k1 * (1 - b + b * len(it.terms) / avg)
        s = sum(idf[w] * c * (k1 + 1) / (c + norm) for w, c in tf.items())
        scored.append((s, it))
    scored.sort(key=lambda x: -x[0])
    return scored


def contents(items: list[Item]) -> str:
    """With no query: what's in the store, by section and group, so a session can pick a query."""
    by: dict[str, Counter[str]] = {}
    for it in items:
        if not it.event:
            by.setdefault(it.section, Counter())[it.group or "(no group)"] += 1
    lines = []
    for name in core.LESSON_SECTIONS:
        groups = by.get(name)
        if not groups:
            continue
        total = sum(groups.values())
        parts = ", ".join(f"{g} {c}" for g, c in groups.most_common()) if len(groups) > 1 else ""
        lines.append(f"{name}: {total} item(s){f' ({parts})' if parts else ''}")
    return "\n".join(lines)


def recall(cfg: Config, query: str, limit: int = 12, everything: bool = False) -> str:
    items, what = corpus(cfg, everything)
    if not query.strip():
        return f"trail recall: {len(items)} lessons in {what}. Ask with a few words about the task.\n" + contents(items)
    hits = rank(items, query)
    if not hits:
        return f'trail recall: nothing in {what} matches "{query}" ({len(items)} lessons searched)'
    out = [f'trail recall: {min(limit, len(hits))} of {len(hits)} matching lessons for "{query}" ({what})']
    out += [f"- [{it.label()}] {it.text}" for _, it in hits[:limit]]
    if len(hits) > limit:
        out.append(f"(more: --limit {min(len(hits), limit * 3)}; every event: --all; an event: {cfg.events}/<name>.md)")
    return "\n".join(out)


# ---- session-start digest -------------------------------------------------------------

MAX_DIGEST_EVENTS = 30  # before the first snapshot, read at most this many newest event files


def _index_dates(index_body: str, cfg: Config) -> dict[str, tuple[str, int]]:
    """Map each citation (`#N`, `iN`, event stem) found in a snapshot's Index table to (date, row)."""
    out: dict[str, tuple[str, int]] = {}
    file_re = cfg.file_re
    for row, line in enumerate(index_body.splitlines()):
        s = line.strip()
        if not s.startswith("|") or not s.endswith("|"):
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if len(cells) < 2 or cells[0] == "Event" or set(cells[0]) <= {"-", " "}:
            continue
        stem, date = cells[0], cells[1]
        if not core.DATE_RE.match(date):
            continue
        val = (date, row)
        if stem not in out or val > out[stem]:
            out[stem] = val
        m = file_re.match(f"{stem}.md")
        if m:
            if m.group("pr"):
                k = f"#{int(m.group('pr'))}"
                if k not in out or val > out[k]:
                    out[k] = val
            if m.group("issue"):
                k = f"{cfg.issue_prefix}{int(m.group('issue'))}"
                if k not in out or val > out[k]:
                    out[k] = val
    return out


def _item_rank(item: Item, idx: int, index_dates: dict[str, tuple[str, int]], cfg: Config) -> tuple[int, str, int, int]:
    """Sort key for snapshot digest items: most-cited first, then newest, then earlier in the file."""
    cites = {f"#{n}" if n else (i or d) for n, i, d in cfg.cite_re.findall(item.text)}
    newest_date = ""
    newest_num = 0
    for c in cites:
        d = index_dates[c][0] if c in index_dates else ""
        if not d and c.startswith(cfg.day_prefix):
            raw = c[len(cfg.day_prefix) : len(cfg.day_prefix) + 8]
            if len(raw) == 8 and raw.isdigit():
                d = f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
        if d > newest_date:
            newest_date = d
        num = 0
        if c.startswith("#") and c[1:].isdigit():
            num = int(c[1:])
        elif c.startswith(cfg.issue_prefix) and c[len(cfg.issue_prefix) :].isdigit():
            num = int(c[len(cfg.issue_prefix) :])
        if num > newest_num:
            newest_num = num
    return (len(cites), newest_date, newest_num, -idx)


def _event_first_line(doc: core.Doc) -> str:
    """First non-empty line of an event's body (`What happened` first, else the first non-empty section)."""
    names = ["What happened", *[s for s in doc.order if s != "What happened"]]
    for name in names:
        body = doc.sections.get(name, "")
        for raw in body.splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.startswith(("- ", "* ")):
                line = line[2:].strip()
            if line:
                return line
    return ""


def _pack_digest(header: str, entries: list[str], limit: int) -> str:
    """Join header + whole entries that fit in `limit` characters, never cutting an entry."""
    if limit <= 0 or not entries or len(header) > limit:
        return ""
    lines = [header]
    used = len(header)
    included = 0
    total = len(entries)
    for entry in entries:
        remaining_after = total - included - 1
        footer = f'\n({remaining_after} more; run `trail recall "<topic>"`)' if remaining_after > 0 else ""
        if used + 1 + len(entry) + len(footer) <= limit:
            lines.append(entry)
            used += 1 + len(entry)
            included += 1
    if included == 0:
        return ""
    omitted = total - included
    if omitted > 0:
        footer_line = f'({omitted} more; run `trail recall "<topic>"`)'
        if used + 1 + len(footer_line) <= limit:
            lines.append(footer_line)
    return "\n".join(lines)


_HEADER_DATE_RE = re.compile(r"^date:\s*['\"]?(\d{4}-\d{2}-\d{2})['\"]?\s*$", re.M)


def _expired(deadline: float | None) -> bool:
    return deadline is not None and time.monotonic() >= deadline


def _peek_event_date(path: Path) -> str:
    """Read only the front-matter header (first 512 bytes) to extract `date: YYYY-MM-DD`."""
    try:
        with path.open("rb") as f:
            head = f.read(512).decode("utf-8", errors="ignore")
    except OSError:
        return ""
    if not head.startswith("---\n"):
        return ""
    end = head.find("\n---", 4)
    fm = head[4:end] if end >= 0 else head[4:]
    m = _HEADER_DATE_RE.search(fm)
    return m.group(1) if m else ""


def _newest_event_paths(cfg: Config, max_events: int = MAX_DIGEST_EVENTS, *, deadline: float | None = None) -> list[Path] | None:
    """Select at most `max_events` newest event files by front-matter date (then number/name).

    Returns None if `deadline` expires while scanning.
    """
    base = cfg.root / cfg.events
    if not base.is_dir() or max_events <= 0:
        return []
    file_re = cfg.file_re
    candidates: list[tuple[str, int, str, Path]] = []
    for p in base.rglob("*.md"):
        if _expired(deadline):
            return None
        if p.name.lower() == "readme.md":
            continue
        date = _peek_event_date(p)
        if _expired(deadline):
            return None
        num = 0
        m = file_re.match(p.name)
        if m:
            if m.group("pr"):
                num = int(m.group("pr"))
            elif m.group("issue"):
                num = int(m.group("issue"))
            elif not date and m.group("day"):
                raw = m.group("day")
                date = f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
        candidates.append((date, num, p.stem, p))
    candidates.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    return [p for _, _, _, p in candidates[:max_events]]


def digest(
    cfg: Config,
    max_chars: int | None = None,
    *,
    deadline: float | None = None,
    max_events: int = MAX_DIGEST_EVENTS,
) -> str:
    """A short, bounded digest of the trail's lessons for SessionStart hooks.

    Uses the current snapshot's lesson items when a current snapshot exists (most-cited and
    newest first); before the first snapshot, picks the newest `max_events` events by date
    and uses their titles and first lines. Every source document is scanned with
    `core.scan_text`; any document that fails secret or policy checks is left out of the
    digest. Returns "" when disabled (`max_chars <= 0`), when the deadline expires, or when
    the trail has no clean lessons yet.
    """
    limit = cfg.digest_chars if max_chars is None else max_chars
    if limit <= 0 or _expired(deadline):
        return ""
    cur = cfg.root / cfg.current
    if cur.is_file():
        items: list[Item] = []
        doc: core.Doc | None = None
        try:
            text = cur.read_text(encoding="utf-8")
            if _expired(deadline):
                return ""
            if not core.scan_text(cfg.current, text, cfg):
                if _expired(deadline):
                    return ""
                doc = core.parse(cfg.current, text)
                items = snapshot_items(cfg.current, text)
        except (OSError, UnicodeError, core.TrailError):
            items = []
            doc = None
        if _expired(deadline):
            return ""
        if items and doc is not None:
            idx_dates = _index_dates(doc.sections.get("Index", ""), cfg)
            ranked = sorted(
                enumerate(items),
                key=lambda pair: _item_rank(pair[1], pair[0], idx_dates, cfg),
                reverse=True,
            )
            if _expired(deadline):
                return ""
            entries = [f"- [{it.label()}] {it.text}" for _, it in ranked]
            return _pack_digest(f"Trail digest ({cfg.current}; newest & most-cited):", entries, limit)
    paths = _newest_event_paths(cfg, max_events=max_events, deadline=deadline)
    if not paths:
        return ""
    parsed: list[tuple[tuple[str, int, str], str]] = []
    for p in paths:
        if _expired(deadline):
            return ""
        rel = p.relative_to(cfg.root).as_posix()
        try:
            text = p.read_text(encoding="utf-8")
            if _expired(deadline):
                return ""
            if core.scan_text(rel, text, cfg):
                continue
            doc = core.parse(rel, text)
        except (OSError, UnicodeError, core.TrailError):
            continue
        stem = p.stem
        date = str(doc.meta.get("date", ""))
        pr = doc.meta.get("pr")
        issue = doc.meta.get("issue")
        num = pr if isinstance(pr, int) else (issue if isinstance(issue, int) else 0)
        title = str(doc.meta.get("title", "")).strip() or stem
        first = _event_first_line(doc)
        line = f"- {stem}: {title} — {first}" if first and first != title else f"- {stem}: {title}"
        parsed.append(((date, num, stem), line))
    if not parsed or _expired(deadline):
        return ""
    parsed.sort(key=lambda pair: pair[0], reverse=True)
    entries = [line for _, line in parsed]
    return _pack_digest(f"Trail digest ({len(parsed)} event(s), newest first):", entries, limit)


# ---- duplicates -----------------------------------------------------------------------


def dupes(items: list[Item], threshold: float = 0.2) -> list[list[Item]]:
    """Groups of items whose word sets overlap by at least threshold (Jaccard), largest first."""
    sets = [set(it.terms or tokens(it.text)) for it in items]
    rare: dict[str, list[int]] = {}
    for i, s in enumerate(sets):
        for w in s:
            rare.setdefault(w, []).append(i)
    common = len(items) // 10 + 5  # words in this many items prove nothing
    parent = list(range(len(items)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    checked: set[tuple[int, int]] = set()
    for idx in rare.values():
        if len(idx) > common:
            continue
        for x in range(len(idx)):
            for y in range(x + 1, len(idx)):
                pair = (idx[x], idx[y])
                if pair in checked:
                    continue
                checked.add(pair)
                a, c = sets[pair[0]], sets[pair[1]]
                if a and c and len(a & c) / len(a | c) >= threshold:
                    parent[find(pair[0])] = find(pair[1])
    groups: dict[int, list[Item]] = {}
    for i, it in enumerate(items):
        groups.setdefault(find(i), []).append(it)
    return sorted((g for g in groups.values() if len(g) > 1), key=len, reverse=True)


def dupes_report(path: str, text: str, threshold: float = 0.2) -> str:
    items = snapshot_items(path, text)
    found = dupes(items, threshold)
    if not found:
        return f"trail dupes: no near-duplicates among {len(items)} items in {path} (threshold {threshold})"
    n = sum(len(g) for g in found)
    out = [f"trail dupes: {len(found)} group(s), {n} of {len(items)} items in {path}, say nearly the same thing:"]
    for k, g in enumerate(found, 1):
        out.append(f"\n{k}.")
        out += [f"   - [{it.label()}] {it.text}" for it in g]
    return "\n".join(out)
