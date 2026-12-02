---
description: Recall the trail's lessons that bear on a topic, without loading the whole snapshot
argument-hint: "[topic to focus on]"
---

Recall what the agent trail knows about $ARGUMENTS (or, with no topic, the work at hand).
Don't read the whole snapshot: `trail recall` returns only the lessons that match.

1. Bring the branch up to date with the main branch (`git fetch -q origin main`, then pull or
   rebase), so the events merged since the last snapshot are in the working tree.
2. If there's no topic yet, run `trail recall` to see what the lessons cover, and pick a few
   words from the task.
3. Run `trail recall "<a few words about the topic>"`. Then run it again with one or two other
   phrasings or nearby areas: the files, tools or systems the work will touch. Recall matches
   words, not meaning, so a second phrasing finds what the first missed.
4. If a lesson matters and its one line isn't enough, read the event it cites
   (`#634` is `<events>/0634-*.md`). `trail recall --all "<words>"` searches every event, not
   only the summary.
5. If `.trail.toml` names a `legacy` file and the topic needs history, search that file with
   `grep -n`. Don't read it whole.

Then summarize, in a few lines, what bears on the work:
- what to keep doing;
- what to avoid;
- what's still open, with its issue number.
