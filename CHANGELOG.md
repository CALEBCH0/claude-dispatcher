# Changelog

Notable changes to the dispatcher plugin. Versions match `.claude-plugin/plugin.json`.

## Unreleased

### Added
- `dispatcher` A `--depends T012` task no longer waits for T012 to merge: once T012's worker is done, it starts from T012's branch and merges after it, and the integrator moves only its own commits onto the target once T012 merges. When T012 is fixed after that (review, reject, contract change), the task moves onto T012's new tip right away: its worker is told to rebase, or a finished branch is rebased for it and reviewed again. `"stacking": false` turns this off.
- `dispatcher` The orchestrator links a task to an unmerged one by default instead of queueing it: `--depends` when it needs that task's code, `--after` when it only has to land after it.

### Fixed
- `dispatcher` A merge stopped partway (session ended, process killed, git error) no longer leaves its changelog commit on the task branch, so the next `integrate` no longer refuses the task as a worker edit of CHANGELOG.md. The worktree goes back to its tip from before the stopped merge when the task leaves INTEGRATING.

## [0.14.0] - 2026-11-20

### Added
- `review` Project ## Reviewers rules from .claude/dispatcher.md reach both workers and reviewers uncapped in task briefs; workers self-check them before DONE and reviewers check each rule.
- `dispatcher` `--after T012` starts a task right away and merges it only after T012; cycles over `--depends` and `--after` are refused, a cancelled upstream asks the user, and tasks linked by `--after` are approved as one group. A task never takes a lock an unmerged prerequisite still needs; when a link already makes two tasks wait on each other's lock, the user is asked and `claim`/`start --force` breaks it.
- `dispatcher` Contracts (`dispatcher contract add|set|show`): signatures one task implements and others call while both run, written into each side's brief; a change reaches running workers and sends finished ones back with a rewritten brief. A contract keeps its callers merging after the implementer by itself (`contract detach` drops that), and a verdict from an older review round is refused. Splits are shown to the user before dispatch (`dispatcher protocol contracts`).
- `dispatcher` `--stubs` contracts for typed code: the implementer commits empty stubs first (`STATUS: STUBS`, `dispatcher stubs-done`), callers start from that commit, and the integrator drops it with `git rebase --onto` once the real code is merged. Callers wait for stubs of the current contract version, start from the target once the implementer has merged, and are moved onto new stubs only when their branch has them; a conflict names the exact `--onto` command, and a test-first implementer goes stubs, failing tests, change.

### Changed
- `review` Workers and reviewers search for existing implementations and compare significant additions for reuse, with severity based on divergence risk, impact and upkeep cost. Reviewer reports include REUSE evidence.
