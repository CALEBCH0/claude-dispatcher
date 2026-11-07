---
name: submit
description: Hand the user's own (hand-made) changes to the dispatcher pipeline - they move to a task branch, a worker adds docs and changelog lines, then review, integration checks and merge run as for any task. Use for large or risky hand changes, or when the user asks to submit their changes.
argument-hint: "[files, or a hint about the change]"
---

Submit the user's uncommitted changes as dispatcher tasks. Unlike `/dispatcher:commit`, nothing
lands now: each group becomes a task that waits for its locks, gets a docs worker, a review and
the full integration checks, then merges.

CLI: `python "${CLAUDE_PLUGIN_ROOT}/scripts/dispatcher.py" <command>` (below: `dispatcher`).
Hint from the user: $ARGUMENTS

1. **Analyse exactly like /dispatcher:commit steps 1-4**: read
   `${CLAUDE_PLUGIN_ROOT}/skills/commit/SKILL.md` and do its Look, Group, Decide and Docs/rules
   steps (including the Why question for critical/major fixes). Skip its dry run and record steps.
2. **Description per group**: what the change does, plus everything the docs worker can't see in
   the diff: the user's Why / Missed-because answers, the changelog lines you'd suggest, the doc
   edits you identified, which co-change rules fire and how to satisfy them. The worker writes the
   docs and fragment from this.
3. **Preview** the groups (title, type, areas, files, description) and say what happens: the files
   leave this checkout now and come back through the merge. On the user's yes, per group:
   ```
   dispatcher submit "<description>" --files <files...> --title "<title>" --type <type> --areas <areas> [--claims ...] [--backlog B007] [--hard]
   ```
   Claims for the files' exclusive resources are added automatically. `--hard` for the same cases as
   any dispatch (schema/migrations, concurrency, cross-subsystem, performance).
4. It prints `SUBMITTED T052 ...`, then either `WAIT` (queued for a lock) or the `OK` + SPAWN block:
   act on that exactly as for a dispatched task (spawn the worker in the background, etc.).
   Reply in one line per task.

If the user changes their mind before a task runs, `git checkout dispatch/T052 -- <file>` brings a
file back; cancelling the task (`dispatcher set T052 status=CANCELLED`, on request) keeps its branch.
