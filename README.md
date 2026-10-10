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
| `agents/researcher.md` | Read-only background code search (Sonnet). The orchestrator delegates any lookup beyond one known Read/Grep, so it stays free while research runs. Resumable for follow-ups. |
| `skills/init`, `status`, `recover` | `/dispatcher:init`, `/dispatcher:status`, `/dispatcher:recover`. |

## Task lifecycle
`QUEUED -> RUNNING -> REVIEW -> READY -> INTEGRATING -> DONE`, plus `BLOCKED`, `NEEDS_FIX`,
`INTERRUPTED`, `CANCELLED`. Exclusive-resource locks are held from `RUNNING` until `DONE`,
so a queued task always starts from the post-merge state (no duplicate DB migrations).

## Documentation
The worker owns the whole task artifact: code, the design docs it makes stale, and a changelog
fragment `.changes/<ID>.md` (`Added|Changed|Fixed|Removed: <text>` per line) when user-visible.
Code and docs go in separate commits (`feat(T024): ...`, `docs(T024): ...`). The reviewer checks docs
too. The integrator then deterministically folds the fragment into `CHANGELOG.md` (under
`## Unreleased`), appends one line to the history index (JSONL: task, title, type, areas, claims,
commits, mergedAt), and commits that as `chore(<ID>): ...`. Workers may not edit the changelog or
history directly. Confirmed design decisions from discussion become `--type decision` tasks, and
confirmed "maybe later" approaches become `--type idea` tasks (IDEAS.md, no review by default).

Concrete follow-ups (from worker/researcher reports or the user) become backlog entries
`- **B007** [area] action - why/source` via a `--type backlog` task, after the user confirms.
A task that works an entry is dispatched with `--backlog B007`; the integrator removes that
line in its metadata commit when the task merges (cancelled tasks leave it), and the history
record carries `"backlog": "B007"`.

Docs requirements are split: **required by type** (decision -> design docs/ADR, idea -> IDEAS,
setup -> README, roadmap -> ROADMAP) is in the brief; everything else is the **worker's judgment**
(it has seen the actual change), challenged by the reviewer. The orchestrator never predicts docs.
A diff touching only `documentation.docs_paths` (path patterns, not extensions) skips build checks.
The history record's `docs` field comes from the final diff.

| Layer | Answers |
|---|---|
| code | what the system does |
| design docs | how it works now |
| ADR | why a major choice was made |
| CHANGELOG | what changed |
| IDEAS | what might be worth exploring |
| BACKLOG | what is decided but not yet scheduled |
| ROADMAP | what we intend to do |
| dispatcher task | what is being done now |

## Per-project files
| File | Tracked? | Content |
|---|---|---|
| `.claude/dispatcher.json` | yes (ideally) | commands, exclusive resources, documentation paths, `max_workers`, `target_branch` |
| `CHANGELOG.md`, `.changes/`, history JSONL | yes | written only by the integrator / fragments by workers |
| `.claude/settings.json` | project choice | `{"worktree": {"baseRef": "head"}}`, optionally `attribution` (init asks) |
| `.worktreeinclude` | yes | gitignored files builds need (e.g. `local.properties`) |
| `.claude/dispatcher.local.json` | **no** | optional machine-specific overrides (dicts merge, lists replace) |
| `.claude/runtime/` | **no** | `tasks.json`, logs (machine-local) |
| `.claude/worktrees/` | **no** | worker checkouts |

## Commits
`merge_style: "squash"` (default): each task lands on the target branch as ONE commit. Workers
commit freely in their worktree (review and fix rounds work on those); at merge the integrator
folds the changelog/history and squashes everything into:
```
fix(tracker): end sessions at screen off

- <worker commit subjects>
- fold changelog fragment, record history

Task: T005
Backlog: B003
```
Subject = `type(area): title` (type from the task type, area = first `--areas`, validated
against `areas` in the config). Task/backlog IDs are trailers, not subjects: task numbers are
per machine. Find a task's commit with `git log --grep "Task: T005"`. `merge_style: "commits"`
keeps every worker commit and the integrator's `chore(changelog)` commit instead.

## Nested CLAUDE.md files
The root CLAUDE.md is loaded by every session and every dispatcher agent; a subfolder's
CLAUDE.md loads only when an agent works in that folder. Init suggests splitting
folder-specific detail (build gotchas, toolchain quirks) into `<subsystem>/CLAUDE.md` when the
root file is long and has single-subsystem sections (split by folder, not language), registers
every nested CLAUDE.md as a design doc with its own lock, and the brief/reviewer keep
folder-specific knowledge in the nearest nested file. Never-do rules stay in the root.

## Path patterns
Resource paths and `docs_paths` are relative to the repo root: `CLAUDE.md` is only the root
file, `ml/CLAUDE.md` only that one; `**/` = any folder, `*` = within one folder, `**` = across
folders. `dispatcher lint` (also run by `selftest`) warns when a bare-name pattern leaves
same-named files in subfolders uncovered.

## Portable commands
Commands never hardcode a user name or clone location. Placeholders are resolved at run time
(worker briefs, selftest, integrator): `${MAIN_ROOT}`, `${MAIN_ROOT_POSIX}`, `${MAIN_ROOT_WSL}`
(`/mnt/c/...`), `${HOME}`, `${env:NAME}`. `MAIN_ROOT` is always the main checkout, so untracked
things that live only there (e.g. a venv) work from worker worktrees. `run` is the POSIX form,
`run_windows` the Windows form. Unknown placeholders or unset env vars fail loudly.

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
