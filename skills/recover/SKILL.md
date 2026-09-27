---
name: recover
description: Reconcile the dispatcher task board with reality after a crash, restart, or confusing state (dead workers, missing worktrees, already-merged branches).
disable-model-invocation: true
---

1. Reconcile. Use `--source startup` if the session that spawned the workers is gone
   (restart/crash: every RUNNING worker is dead); `--source manual` if workers may still be alive.
   ```
   python "${CLAUDE_PLUGIN_ROOT}/scripts/dispatcher.py" reconcile --source <startup|manual>
   git worktree list
   python "${CLAUDE_PLUGIN_ROOT}/scripts/dispatcher.py" status
   python "${CLAUDE_PLUGIN_ROOT}/scripts/dispatcher.py" next
   ```
2. Cross-check `git worktree list` against the board: report worktrees under
   `.claude/worktrees/` that no active task references (orphans). Do not delete them; offer to.
3. Present a short recovery plan: which tasks resume (salvage + new worker), which re-review,
   which integrate, which need the user. Execute it only after the user agrees.
