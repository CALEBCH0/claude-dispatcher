# Ideas

Approaches worth exploring later. Not committed work.

## Feature grouping: several tasks -> one commit
Tasks that belong to one feature collect on a local `feature/<name>` branch the dispatcher
creates and deletes. Feature tasks start from and merge into that branch (later tasks see
earlier ones); the feature holds its tasks' exclusive-resource locks until it ships. "Ship
<name>" (or the orchestrator offering it when the user moves to an unrelated request and the
feature has nothing running) rebases the branch onto the working branch, folds all changelog
fragments and history records at once, runs the full checks, and lands ONE
`feat(area): feature title` commit listing its tasks.

- Why it may help: commit log at feature granularity even when a feature takes several tasks.
- Concerns: unshipped work isn't on the working branch, so testing it means checking out the
  feature branch (the reason this was deferred); ship-time rebase conflicts; one more lifecycle
  (open/shipped features) to reconcile after restarts.
- Revisit when: per-task squash proves too fine-grained in practice, or testing from a feature
  branch becomes acceptable (e.g. a worktree per feature the user can build from).

## Task IDs unique across machines
`tasks.json` is per machine, so two machines both produce T001. Since v0.9.0 IDs are only
trailers, so this matters little. Options: machine-prefixed IDs (`D-014`, `L-003`) or
date-based IDs.

- Revisit when: history.jsonl lookups by task ID become common across machines.

## Local-only backlog and ideas
In a shared repo the user may not want dispatcher bookkeeping pushed: keep the backlog and
ideas in `.claude/backlog.md` / `.claude/ideas.md`, ignored through `.git/info/exclude` (not
`.gitignore`, which is itself a shared commit). Today that silently breaks: `--type backlog`/`idea`
workers write into a worktree where the ignored file doesn't exist, so the entry is lost; the
integrator looks for the backlog in the worktree (`scripts/integrate.py:205`), so "do B007" leaves
the entry; listing the file in `.worktreeinclude` makes it worse (removal in the copy, then
`git add` of an ignored path fails the merge). Fix when a doc path is `git check-ignore`d:
- Recording: the orchestrator writes directly in the main checkout instead of dispatching;
  `dispatcher backlog add "<entry>"` assigns the next B number in code.
- Merge: remove the B### line from the main checkout's file, outside the metadata commit.
- Commits: drop the `Backlog: B007` trailer, so pushed history has no IDs teammates can't resolve.
- Init: ask "shared or local?" for backlog and ideas, and check the chosen paths are ignored.

- Why it may help: no backlog churn, conflicts or B-number collisions in a team repo; recording
  costs a file edit instead of a worker spawn.
- Concerns: local files have no backup, history or cross-machine copy (a small private repo for
  `.claude/` notes covers it); committed docs that link to them (ADRs, plans) go dead, so ideas an
  ADR depends on belong in the ADR itself, or in a still-committed IDEAS.
- Revisit when: the dispatcher is used in a repo shared with people who don't use it.

## From the Ruflo study (deferred from v0.13.0)
Evidence and file references: `docs/research/ruflo-2026-10.md`.

- **ADR digest in briefs.** Give each worker the decisions whose named paths overlap its claims,
  capped (Ruflo: at most 8 ADRs, ~1.2 KB, framed as data, accepted ones first).
- **PreToolUse claims guard.** A command hook that refuses worker edits to paths of resources the
  task doesn't hold, plus Claude config and git hooks. It would enforce a rule that is prompt-only today.
- **Statusline helper.** Read `tasks.json` directly (no subprocess), cache for ~60 s, and show
  running/queued/ready counts next to context % and cost.
- **Scoped approval grants.** "Auto-approve area X for the next N tasks", with an expiry, so
  `integration: confirm` doesn't keep asking for routine work.
- **Spawn budget / rate cap.** A per-session cap on dispatches (or spawns per minute) that stops a
  runaway loop.
- **Fencing epochs.** Number each claim/agent assignment so a stale worker can't report DONE after a respawn.
- **Case-insensitive claim paths** on Windows/macOS, and a **writer cap** separate from researcher parallelism.
- **Outcome ledger.** Record whether each idea/backlog entry shipped or was dropped (Ruflo found
  only 5% of its proposals shipped).

- Revisit when: v0.13.0 has run on real projects, and `dispatcher usage` shows where tokens actually go.
