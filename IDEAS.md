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
