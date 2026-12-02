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
