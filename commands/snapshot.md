---
description: Build the trail snapshot for each v* tag that has none, compressing the lessons to snapshots.budget, in one trail-only pull request
argument-hint: "[vX.Y.Z]"
---

Build Agent trail snapshots. Follow section 4 of the `trail` skill. The paths and the budget
come from `.trail.toml`:
- snapshots: `docs/trail/snapshots` by default;
- current: `docs/trail/current.md` by default;
- `snapshots.budget`: 40000 characters of lessons by default.

1. `git fetch -q --tags origin` and update the main branch. Work on a new branch from it.
2. Work out which tags to build:
   - $ARGUMENTS, if given;
   - otherwise, run `trail unsnapshotted`. It lists every tag newer than the oldest snapshot
     that has no snapshot, oldest first. Before the first snapshot exists, it lists only the
     newest tag.

   If the list is empty, say so and stop.
3. For each tag, oldest first:
   - Run `trail skeleton --tag <tag> > <snapshots>/<tag>.md`. Its comment lists the new events
     and the size of the lessons it carried forward.
   - Fold the new events into Keep doing, Stop doing, What we learned and Open:
     - every item cites an event (`#N`, `iN`, `dYYYYMMDD-slug`), and `issue #N` names an
       issue without citing it;
     - merge duplicates and keep their citations;
     - drop an item only when a newer event shows it's no longer true.

     If there are more than about 30 new events, hand them to `trail-compressor` agents in
     `fold` mode instead (see Fan out, below).
   - At a minor version (X.Y.0), rebuild instead:
     - set `built_from: full`;
     - write the four sections fresh from every event.

     With more than about 30 events, fan the rebuild out (below).
   - Delete the comment. Leave `Missing events` and `Index` exactly as printed.
   - **Compress.** Run `trail size <snapshots>/<tag>.md`. If the lessons are over the budget,
     compress them now (Fan out, below), down to about three quarters of the budget, so the
     next few tags have room to grow.
4. Copy the newest snapshot to the current path.
5. `trail check` must pass. It fails while the newest snapshot is over the budget.
6. Open one pull request that changes only the trail paths (a trail-only PR, which is never
   tagged), and merge it when its checks pass, following the repository's merge rules.

## Fan out: compress with `trail-compressor` agents

Let the agents read the long text, so this session's context holds only their summaries. Put
their output files in a scratch folder outside the repository (`mktemp -d`). Start every agent
in one message so they run in parallel, and wait for all of them.

**Compress an over-budget snapshot.**
1. Run `trail dupes <snapshots>/<tag>.md`. It groups the items that say nearly the same thing
   in different sections (a Keep doing that mirrors a Stop doing, say). Merge those groups
   yourself first: one agent per section can't see across sections.
2. Give each lesson section a target: its share of the current lessons, times three quarters
   of the budget. A section that's already small (under 2,000 characters) keeps its size.
3. Start one agent per section that needs compressing, in `compress` mode. Give each one:
   - the section's name and the command that prints it:
     `trail section <snapshots>/<tag>.md "<name>"`;
   - its target;
   - its output file.
4. A section over about 120,000 characters is too much for one agent. Split it:
   - `trail section … > all.md`, then `split -l <lines> all.md part-` into chunks of 60,000
     characters or less (items are one line each);
   - start one agent per chunk, each with a share of the target;
   - join their outputs. If the joined result is still over the target, start one more agent
     on it to merge the duplicates across chunks.
5. Put each result back with `trail section <snapshots>/<tag>.md "<name>" --set <file>`.
6. Run `trail size` again. If it's still over, compress again with lower targets for the
   largest sections.

**Rebuild, or fold, hundreds of events.**
1. Split the events into batches of about 30, oldest first.
2. Start one agent per batch, in `fold` mode. Give each one:
   - its event files;
   - a target of the budget divided by the number of batches;
   - its output file.
3. Join each section across the batch outputs:
   - for a fold, add the carried-forward section first;
   - for a rebuild, use only the batch outputs.
4. Compress the joined sections as above, and set them into the snapshot.

**Check the result.** Before you copy it to current, read the compressed sections once. Look
for a lesson that's plainly still true and costly to relearn but has disappeared, and put it
back from the agents' inputs. Then run `trail check`, which catches every bad citation.
