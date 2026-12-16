---
name: trail
description: The agent trail, a repository's record of what coding-agent sessions learned. Use it at the start of every session in a repository with a .trail.toml and whenever work moves into a new area (`trail recall <topic>` for the lessons that bear on it), whenever a pull request is about to merge or has merged (write its event), when the trail hook says a merged PR has no event, before a session ends or compacts, and after a v* tag (build the snapshot). It covers the events and snapshots folders and the `trail` command.
---

# The agent trail

The trail keeps what sessions learned, so the next session starts from it. It isn't a
changelog and it isn't a list of pull requests (git already has that). It holds what only the
session saw: the approach that failed, the root cause found after the wrong guesses, the rule
that was corrected partway through, the gotcha that cost an hour.

The repository's `.trail.toml` sets where things live. The defaults are below; read the file
when it changes them:

| | default |
| --- | --- |
| events | `docs/trail/events/` |
| snapshots | `docs/trail/snapshots/vX.Y.Z.md` |
| current snapshot | `docs/trail/current.md` |
| event names | `NNNN-slug.md` (PR, zero-padded to `events.pr_digits`), `iNNNN-slug.md` (issue), `dYYYYMMDD-slug.md` (day) |

## 0. Setup

**The `trail` command.** In Claude Code, this plugin puts `trail` on the Bash tool's PATH; it
runs with the machine's `python3` (3.9 or later), with nothing to install. Without the plugin:

```bash
uv tool install git+https://github.com/Hamza-Labs-Core/agent-trail@v0     # puts `trail` on PATH
uvx --from git+https://github.com/Hamza-Labs-Core/agent-trail@v0 trail check   # or run it once
pip install git+https://github.com/Hamza-Labs-Core/agent-trail@v0         # or with pip
```

`@v0` follows the newest 0.x release. There's no PyPI release yet.

**An old `trail`.** `trail --version` prints the version. If `trail recall`, `trail size`,
`trail section` or `trail dupes` is an unknown command, the installed copy predates them:
- `uv tool install --force git+https://github.com/Hamza-Labs-Core/agent-trail@v0`;
- in Claude Code, `/plugin update trail@agent-trail`.

**A repository with no trail.** When there's no `.trail.toml`, the trail isn't set up there,
and the hooks do nothing. Set it up only when the user asks:

```bash
trail init                       # .trail.toml, the events and snapshots folders
trail init --agent claude        # .claude/settings.json: this plugin for everyone in the repo
trail init --agent codex         # AGENTS.md block and .codex/hooks.json
trail init --agent cursor        # .cursor/rules/trail.mdc and .cursor/hooks.json
trail init --agent gemini        # AGENTS.md, GEMINI.md (@./AGENTS.md) and .gemini/settings.json
trail init --agent antigravity   # AGENTS.md block and .agents/hooks.json
trail init --agent agents        # AGENTS.md block (instruction-only: OpenCode, Kimi, z.ai, …)
```

For a pull-request check in CI, add the `Hamza-Labs-Core/agent-trail@v0` Action, with
`actions/checkout` at `fetch-depth: 0`. The repository's README has the setup:
https://github.com/Hamza-Labs-Core/agent-trail#the-github-action

## 1. At session start: recall, don't read it all

`/trail:read <topic>` does this. Don't read the whole snapshot: on a large trail it costs
every session tens of thousands of tokens, whatever the task. Ask the trail about the task
instead:

```bash
trail recall                                   # what the lessons cover, by section and group
trail recall "postgres migration rehearsal"    # the dozen lessons that bear on it, best first
trail recall --all "help topic arabic"         # search every event, not only the summary
```

`trail recall` ranks the current snapshot's items, plus the events added since it, against
your words, and prints only the best matches with their citations. Run it on an up-to-date
branch, since it reads the events in the working tree. Run it again whenever the work moves
into a new area: before touching migrations, CI, a release, a platform. A citation such as
`#634` leads to `events/0634-*.md` when you need the whole story.

Read the snapshot whole (`sed -n '/^## Index/q;p' docs/trail/current.md`, which leaves out
the Index) only when you're building a snapshot. Before the first snapshot exists,
`trail recall` searches every event. If `.trail.toml` names a `legacy` file (a frozen trail
from before the events), search it with `grep -n` when a topic needs history. Don't read the
whole file.

## 2. For each pull request you merge: write its event

`/trail:event` does this for the current branch's pull request.

Write the event **in the pull request itself**, before it merges, while you still remember the
work. Each event is its own file, so events never conflict. Name it `<events>/NNNN-slug.md`
with the PR's number. Open the PR first to get the number.

Write what only this session knows, not what the diff already shows:
- **What happened**: the change in two or three sentences, the root cause, the numbers.
- **What we learned**: the gotcha, the wrong first guess and why it was wrong, what a tool or
  the code really does, a rule that was corrected.
- **Keep doing / Stop doing**: only when the work showed one. Don't pad: leave the section out.
- **Open**: what's left, with its issue number. File the issue first.

```markdown
---
schema: 1
kind: pr                # pr | incident | decision | correction | release | migration
pr: 634
title: YouTube sources from linked videos
date: 2026-11-04        # the day the work happened (or merged)
session: <your session id>   # the name of your transcript file
agent: claude-code      # optional: the agent that wrote it
prs: [628]              # optional: other pull requests this event is also about
---

## What happened
...

## What we learned
...
```

Something learned **after** the merge (CI on main, the release, the live update) goes in a
second event for the same PR, `NNNN-after-merge.md`, in a trail-only pull request. A
trail-only pull request changes only the `trail_only` paths. Work with no PR is named for its
issue (`iNNNN-slug.md`) or its day (`dYYYYMMDD-slug.md`), with the right `kind`.

Check before you push, and before you finish:

```bash
trail check    # every event and snapshot is valid
trail remind   # merged PRs with no event (any branch), tags with no snapshot
```

Rules: use real PR, issue and sha numbers only (from `gh` and `git`); never write secrets
(`trail check` refuses the common shapes); state requirements and decisions neutrally;
never edit an event after it merges. Write a `kind: correction` event with `corrects:`
instead.

## 3. When the hook speaks

The plugin's hook runs at PreToolUse, PostToolUse, Stop, PreCompact, SessionStart and SessionEnd
in a repository with a `.trail.toml`. On PreToolUse (when `hooks.require_recall` is true, the
default), it acts as a guard against forgetting to read the trail (not a security boundary
against evasion): it blocks file-changing tools (`Edit`, `Write`, `MultiEdit`, `NotebookEdit`)
and unclassified `Bash`/`PowerShell` commands until this session completes a plain, single,
successful topical `trail recall "<words>"` (optionally with leading `cd <path> &&`, `--root <path>`,
and trailing `2>&1` or `| head`) for the repository being edited (a successful
search with zero matches counts; overview-only `trail recall` / `trail recall ""`, failed,
and cancelled recalls do not; test runners remain allowed and may write build output/caches). On
SessionStart, it reminds you to run `trail recall` before changing anything, injects a short
secret-scanned digest of the newest and most-cited lessons on `startup` and `compact`
(`hooks.digest_chars`, default 3000 characters; `0` turns it off; omitted on `resume`), and
lists any unwritten PRs (capped by `hooks.reminder_chars`). It also lists pull requests this
session merged (`gh pr merge N` in the transcript, merged on the main branch) that have no event
on any branch or worktree. When it blocks a Stop or reminds you after a compact, write those
events now. At startup it may list PRs that earlier sessions left without one: write them if you
have the context.

## 4. After a v* tag: build the snapshot

`/trail:snapshot` builds every missing one. `trail unsnapshotted` lists the tags that have no
snapshot (set `snapshots.after_tag` in `.trail.toml` when starting a trail in a repo with older
release tags so they aren't demanded). For each tag, oldest first:

```bash
trail skeleton --tag vX.Y.Z > docs/trail/snapshots/vX.Y.Z.md
```

The skeleton carries the newest snapshot older than the tag forward (its sections) and lists
the new events in a comment. Fold each new event in:
- Add its lessons to the right section with its citation (`#634`, `i649`, `d20261104-slug`).
  An issue that is only mentioned is written `issue #649`, which cites nothing.
- Merge items that say the same thing, and keep all their citations.
- Drop an item only when a newer event shows it's no longer true.

Then:
1. Delete the comment.
2. Leave `Missing events` and `Index` exactly as printed.
3. Copy the snapshot to the current path.
4. Run `trail check`.
5. Merge it as a trail-only pull request.

At a minor version (v0.4.0, v0.5.0 …), rebuild from every event instead (`built_from: full`):
read all the events and write the sections fresh, so the summary doesn't drift. If a tag was
skipped, the next snapshot covers every event since the last one.

### Compress to the budget

Every session reads the newest snapshot, so its four lesson sections must fit
`snapshots.budget`. The default is 40000 characters, about 10k tokens. Carrying every lesson
forward would grow the snapshot without limit: a trail with 900 events reached 330,000
characters. `trail check` fails while the newest snapshot is over the budget. The skeleton's
comment gives the size it carried forward, and `trail size <file>` shows each section.

When the snapshot is over the budget, compress it to about three quarters of the budget.
Start with `trail dupes <file>`, which groups the items that share most of their words: they
are the first to merge. Then:
- merge items that say the same thing, keeping one to three citations: the first event and
  the newest;
- generalize several specific items into the rule and its best example;
- cut each item to one or two concrete sentences (names, commands, numbers, the cause);
- drop what a newer event made untrue, Open items that are done, and anything the code or its
  docs already make plain.

Dropping is safe: the events stay, and `grep` finds a dropped lesson in them.

With a large snapshot, or hundreds of events to fold or rebuild from, don't read it all in one
context. `/trail:snapshot` fans the work out to `trail-compressor` agents, one per section (or
per chunk of a large one, or per batch of about 30 events), and puts each result back with
`trail section <file> "<name>" --set <out>`.

A session builds snapshots, never a model in CI. Trail-only commits are never tagged
(`trail is-trail-only` tells tag automation which commits those are).
