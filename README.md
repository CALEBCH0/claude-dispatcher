# claude-dispatcher

A Claude Code plugin that turns the main session into an always-responsive **dispatcher**:
you keep submitting work while background workers implement it in isolated git worktrees.

```
YOU -> ORCHESTRATOR (main session, dispatch only)
         |  dispatcher CLI: tasks.json, locks, queue
         +--> worker (background, own worktree, compile-only checks) x N
                 -> rebase -> reviewer (fresh context, read-only)
                 -> integration queue -> integrate script (serialized, deterministic)
                      rebase -> undeclared-resource check -> full checks -> ff-merge -> cleanup
```

## Pieces
| Path | Role |
|---|---|
| `hooks/hooks.json` + `scripts/session_start.py` | Injects `protocol.md` + the live task board into the **main** session on startup/resume/clear/compact, only in repos with `.claude/dispatcher.json`. Silent in subagents and worktree sessions. On startup/resume it reconciles state (dead workers -> `INTERRUPTED`). |
| `scripts/dispatcher.py` (`bin/dispatcher`) | State machine + lock scheduler. Atomic writes, file lock. |
| `scripts/integrate.py` | The integrator. Never resolves conflicts or fixes failures; sends the task back to `NEEDS_FIX`. |
| `agents/worker.md` | `isolation: worktree`, `background: true`, no Agent tool. |
| `agents/reviewer.md` | Read-only, fresh-context QC. PASS / REVISE / BLOCK. |
| `skills/init`, `status`, `recover` | `/dispatcher:init`, `/dispatcher:status`, `/dispatcher:recover`. |

## Task lifecycle
`QUEUED -> RUNNING -> REVIEW -> READY -> INTEGRATING -> DONE`, plus `BLOCKED`, `NEEDS_FIX`,
`INTERRUPTED`, `CANCELLED`. Exclusive-resource locks are held from `RUNNING` until `DONE`,
so a queued task always starts from the post-merge state (no duplicate DB migrations).

## Per-project files
| File | Tracked? | Content |
|---|---|---|
| `.claude/dispatcher.json` | yes (ideally) | commands, exclusive resources, `max_workers`, `target_branch` |
| `.claude/settings.json` | project choice | `{"worktree": {"baseRef": "head"}}` |
| `.worktreeinclude` | yes | gitignored files builds need (e.g. `local.properties`) |
| `.claude/runtime/` | **no** | `tasks.json`, logs (machine-local) |
| `.claude/worktrees/` | **no** | worker checkouts |

## Use
```
claude --plugin-dir C:/Users/user/code/claude-dispatcher   # development
/dispatcher:init                                            # once per repo
```
Requires `python` (3.8+, stdlib only) and `git` on PATH.

## Notes / limits
- Workers branch from the task's recorded base commit (`git checkout -B dispatch/<ID> <base>`),
  so correctness doesn't depend on `worktree.baseRef`; the setting just avoids a wasted checkout.
- Uncommitted changes in the main checkout are invisible to workers; `start` warns.
- Background agents die with the session. After a restart, `RUNNING` becomes `INTERRUPTED`;
  `salvage` commits WIP and frees the branch for a new worker.
- Lock discipline is by protocol plus a hard check at integration (a diff touching an
  unclaimed exclusive resource is rejected). A PreToolUse hook could enforce it earlier.
- Background workers' permission prompts surface in the main session; pre-allow the
  worker_check commands to keep things flowing.
