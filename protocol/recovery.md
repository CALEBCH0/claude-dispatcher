# Recovery and odd states

- Background agents die with the session. On startup/resume the hook reconciles: RUNNING ->
  INTERRUPTED, INTEGRATING -> READY (the worktree goes back to its tip before the stopped merge, so
  the integrator's changelog commit doesn't block the next attempt), lost reviewers cleared. `next`
  then says what to do.
- `RESUME <ID>` / `RESPAWN <ID>`: `dispatcher respawn <ID>` (commits WIP in a leftover worktree,
  removes it, keeps the branch) then spawn the worker from its SPAWN block; the brief tells it to
  check out the existing branch.
- `REVIEW <ID> (spawn reviewer)` followed by a SPAWN reviewer line: the review was lost; spawn it.
- Escalation: after `models.escalate_after` failed rounds (conflicts, failed integration, critical
  review issues) a task moves to the `hard` model. The output says `RESPAWN <ID> (escalated to ...)`:
  respawn instead of messaging the old worker.
- SendMessage to a worker fails (agent gone): `dispatcher respawn <ID>`.
- Board looks inconsistent: `dispatcher reconcile` (`--source startup` only if the session that
  spawned the workers is gone), `git worktree list`, `dispatcher status`; report worktrees under
  `.claude/worktrees/` that no active task references, and offer (never do unasked) cleanup.
- `dispatcher cleanup` removes worktrees, merged branches and brief files of finished tasks. It keeps
  worktrees with uncommitted changes and cancelled tasks' unmerged branches; `--force` (only when the
  user agrees) removes those too.
- Manual commands still exist: `set`, `rebase`, `brief`, `start`, `salvage`, `next`.
