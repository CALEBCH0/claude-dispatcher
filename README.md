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
| `hooks/hooks.json` + `scripts/session_start.py` | Injects `protocol.md` + the live task board + recent work into the **main** session on startup/resume/clear/compact, only in repos with `.claude/dispatcher.json`, kept under Claude Code's 10,000-char hook limit (beyond it the text is replaced by a 2KB preview). Silent in subagents and worker checkouts. On startup/resume it reconciles state (dead workers -> `INTERRUPTED`). |
| `protocol/*.md` | Reference topics the orchestrator reads on demand (`dispatcher protocol knowledge|mail|recovery|gates|contracts`), keeping the always-loaded protocol small. |
| `scripts/dispatcher.py` (`bin/dispatcher`) | State machine + lock scheduler. Atomic writes, file lock. |
| `scripts/integrate.py` | The integrator. Never resolves conflicts or fixes failures; sends the task back to `NEEDS_FIX`. |
| `scripts/changelog.py` | Changelog text: fragment parsing/validation, folding, release cutting, version bumps, `recap --why`. |
| `scripts/rules.py` | Path patterns, commit subject format, trailers, co-change rules. Standalone: the commit-msg hook runs a copy. |
| `scripts/manual.py` | `dispatcher record` / `submit`: the user's own changes, as tasks. |
| `scripts/hook.py` + `scripts/commit_msg.py` | `dispatcher hook install|uninstall|status`, and the hook itself. |
| `agents/worker.md` | `isolation: worktree`, `background: true`, tool allowlist (Read, Edit, Write, Glob, Grep, Bash, NotebookEdit): no Agent tool and none of the user's MCP tools, whose names and instructions would otherwise ride along in every worker's context. A project whose workers need an MCP tool can override the agent in `.claude/agents/`. |
| `agents/reviewer.md` | Read-only, fresh-context QC. PASS / REVISE / BLOCK. |
| `agents/researcher.md` | Read-only background code search (Sonnet). The orchestrator delegates any lookup beyond one known Read/Grep, so it stays free while research runs. Resumable for follow-ups. |
| `skills/init`, `status`, `recover`, `enable`, `disable`, `tdd` | `/dispatcher:init`, `/dispatcher:status`, `/dispatcher:recover`, `/dispatcher:enable`, `/dispatcher:disable`, `/dispatcher:tdd "<request>"` (dispatch test-first). |
| `skills/commit`, `submit` | `/dispatcher:commit` / `/dispatcher:submit`: your own edits, in the dispatcher's format (below). |

## Task lifecycle
`QUEUED -> RUNNING -> REVIEW -> READY -> INTEGRATING -> DONE`, plus `BLOCKED`, `NEEDS_FIX`,
`INTERRUPTED`, `CANCELLED`. Exclusive-resource locks are held from `RUNNING` until `DONE`,
so a queued task always starts from the post-merge state (no duplicate DB migrations).

## Documentation
The worker owns the whole task artifact: code, the design docs it makes stale, and a changelog
fragment `.changes/<ID>.md` when user-visible.
Code and docs go in separate commits (`feat(T024): ...`, `docs(T024): ...`). The reviewer checks docs
too. The integrator then deterministically folds the fragment into `CHANGELOG.md` (under
`## Unreleased`), appends one line to the history index (JSONL: task, title, type, areas, claims,
commits, mergedAt), and commits that as `chore(<ID>): ...`. Workers may not edit the changelog or
history directly. Confirmed design decisions from discussion become `--type decision` tasks, and
confirmed "maybe later" approaches become `--type idea` tasks (IDEAS.md, no review by default).

### Changelog entries
One entry per fragment line, `<Category> [tags]: <text>` (Added, Changed, Fixed, Removed), with
optional indented detail lines. The integrator prefixes the task's areas as tags and appends the
task ID and merge date:
```
# .changes/T005.md (worker)
Fixed [major]: Lane confidences are 0-1 probabilities
  Why: lane_exist outputs logits and the sigmoid was missing
  Missed because: values were never range-checked

# CHANGELOG.md (integrator)
### Fixed
- `models` `major` Lane confidences are 0-1 probabilities (T005, 2026-05-03)
  - Why: lane_exist outputs logits and the sigmoid was missing
  - Missed because: values were never range-checked
```
- Kind tags (optional): `breaking`, `perf`, `ux`, `config`, `schema`, `security`, `deps`.
- Severity, on fixes that matter: `critical` (crash, data loss/corruption, security hole, silent
  failure) or `major` (wrong results, regression, cause that took real investigation). Both require
  `Why:` (root cause); `Missed because:` (how it slipped through) is optional. Trivial fixes get
  neither, so the Why lines stay worth reading.
- `breaking` changes add `Migrate:`.
- An unknown tag, a severity fix without `Why:`, or severity on a non-fix sends the task back
  (`NEEDS_FIX`). Old `Fixed: <text>` lines still work.
- `dispatcher recap --why` lists every critical/major fix with its Why, grouped by release: the
  mistakes worth looking back on.

### Releases (optional)
```json
"versioning": {"scheme": "semver", "files": ["pyproject.toml"], "tag": true}
```
`scheme` is `semver` or `calver` (`YYYY.M.N`); `files` get their first `version = "..."` /
`"version": "..."` / `__version__ = "..."` bumped; `tag` adds an annotated `v<version>` tag. The
changelog is the version record: the newest `## [x.y.z]` heading is the current version (before
the first release, the first version file's).
- `dispatcher release` prints the suggested version and the Unreleased entries, changing nothing.
  Semver: any `breaking` -> major (minor while 0.x), any Added/Changed/Removed -> minor, fixes only
  -> patch. Calver: this month's next number.
- `dispatcher release minor` / `dispatcher release 1.0.0` overrides it (must be newer).
- `dispatcher release <version> --yes` moves the entries under `## [<version>] - <date>`, bumps the
  files, commits `chore(release): <version>` on the target branch and tags it. Refused while a task
  is integrating, with uncommitted changes in those files, or on another branch. Never automatic:
  the orchestrator shows the preview and runs `--yes` only on the user's yes.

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
| ADR | why a major choice was made (immutable; superseded or deprecated, never rewritten) |
| CHANGELOG | what changed |
| IDEAS | what might be worth exploring |
| BACKLOG | what is decided but not yet scheduled |
| ROADMAP | what we intend to do |
| dispatcher task | what is being done now |

## Your own changes: commit or submit
Edits you make by hand get the same records as dispatched work. Both skills read your diff,
suggest how to group it into commits (by purpose, then area; a file is never split), pick type,
areas, title and changelog lines, ask you for the Why of a `critical`/`major` fix, propose the doc
edits the change needs, and check the co-change rules. They differ in who finishes the work:

| | `/dispatcher:commit` | `/dispatcher:submit` |
|---|---|---|
| Lands | now, one commit per group | through the pipeline, as a task |
| Docs + changelog lines | written in your session | a worker writes them on the task branch |
| Review / integration checks | no | yes |
| Locks | refuses on a resource a running task holds (`--allow-locked` overrides) | claims them, waits its turn |
| Your checkout | committed in place | the files move to `dispatch/T0xx` and come back with the merge |
| For | small fixes, docs, config | large or risky changes |

`commit` suggests `submit` for a group that touches an exclusive resource, is a `critical` fix,
or is large. Both get the next T-number from the shared counter; afterwards a committed change and
a submitted one look the same in `git log --grep "Task: T052"`, the changelog, `status` and `recap`
(the history record's `origin` is `commit`, `submit` or `dispatch`). The commands under them:
`dispatcher record <files> --title ... [--fragment f] [--rule-skip "..."] [--dry-run]` (checks,
then one commit with the changelog/history/backlog updates) and
`dispatcher submit "<desc>" --files ... --title ...` (commits the files onto the task branch through
a temporary index, takes them out of your checkout, starts the task with a brief that says the
code is done).

## Co-change rules
"When X changes, Y must change too", checked by code instead of remembered:
```json
"documentation": {"rules": [{
  "name": "schema-version",
  "when": ["**/*Entity.kt", "**/db/schema/**"],
  "update": ["**/Versions.kt", "docs/VERSIONS.md"],
  "checks": [
    {"file": "**/Versions.kt", "increment": "SCHEMA_VERSION\\s*=\\s*(\\d+)", "as": "v"},
    {"file": "docs/VERSIONS.md", "added_line": "^\\|\\s*{v}\\s*\\|.+"}
  ],
  "why": "a schema change needs a version bump and a VERSIONS.md row"
}]}
```
- A rule fires when a changed file matches `when`; every `update` pattern must then match a
  changed file. Checks: `increment` (the captured number goes up by exactly 1 against the base),
  `added_line` (a newly added line matches; `{v}` = a value captured with `as`, `{task}` = the task
  ID, skipped for hand commits that don't have one yet), `immutable` (existing files under a
  pattern never change, e.g. exported Room schemas).
- Checked by the integrator (`NEEDS_FIX` with the rule's `why`), `record`, and the hook. Worker
  briefs list the rules; the reviewer judges what code can't: that the new row describes this change.
- A rule that doesn't apply (a comment-only edit): commit trailer `Rule-skip: <rule>: <reason>`
  (`--rule-skip` for `record`). The reviewer judges the reason; the trailer survives the squash and
  lands in the history record.
- Make the version files an exclusive resource too, so two tasks never bump at once.
- `/dispatcher:init` looks for "when you change X, update Y" instructions in CLAUDE.md and offers them as rules.

## Commit hook (optional)
`dispatcher hook install` (init asks; `"commit_hook": true` records the choice, and session start
reminds clones that lack it) adds a `commit-msg` hook that checks commits made anywhere, IDE
included: the subject is `type(area): summary` with a known area; and for hand commits in the main
checkout, no direct changelog/history edits and the co-change rules. Merges, reverts and
`fixup!`/`squash!` pass; commits the dispatcher made itself (record, release, integrator) pass;
worker checkouts get the subject check only (their task is checked as a whole at merge). A commit
without a `Task:` trailer gets a reminder, not a block. The code is copied to
`.git/dispatcher-hook/` (works after plugin updates; `install` refreshes it), an existing hook or
`core.hooksPath` is never overwritten (install prints the line to add there), and
`git commit --no-verify` skips it.

## Per-project files
| File | Tracked? | Content |
|---|---|---|
| `.claude/dispatcher.json` | yes (ideally) | commands, exclusive resources, documentation paths, `max_workers`, `target_branch` |
| `CHANGELOG.md`, `.changes/`, history JSONL | yes | written only by the integrator / fragments by workers |
| `.claude/settings.json` | project choice | `{"worktree": {"baseRef": "head"}}`, optionally `attribution` (init asks) |
| `.worktreeinclude` | yes | gitignored files builds need (e.g. `local.properties`) |
| `.claude/dispatcher.md` | yes | optional project notes for the dispatcher (below) |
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
(`/mnt/c/...`), `${PRIMARY_ROOT}` (+ `_POSIX`/`_WSL`), `${HOME}`, `${env:NAME}`. `MAIN_ROOT` is
the orchestrator's own checkout, so untracked things that live there (its venv) work from worker
worktrees; `PRIMARY_ROOT` is the repo's original checkout, for things that exist only there (e.g.
a local SDK copy). `run` is the POSIX form, `run_windows` the Windows form. Unknown placeholders
or unset env vars fail loudly, and so does a command whose absolute program path doesn't exist
(e.g. a venv not created yet): `start` refuses, checks fail with the path, instead of silently
running another Python.

## Several dispatchers (one per checkout)
Each checkout of the repo (the main one or a worktree you made for a long-lived branch) is its own
dispatcher, with its own board and locks (`<checkout>/.claude/runtime/`), config and
`dispatcher.local.json`, target branch (`"current"` = that checkout's branch), merges and venv.
```
git worktree add ../proj-ml v1-ml     # then start Claude in ../proj-ml
```
- Create the new checkout's venv there (session start reminds you when `requirements*.txt` /
  `pyproject.toml` exist without one). Never copy a venv: it holds absolute paths.
- A checkout without its own `dispatcher.local.json` uses the primary checkout's, minus `target_branch`.
- Task IDs stay unique across checkouts (counter in `.git/dispatcher/next_id`), since task branches
  share the repo's refs. `status` lists the other dispatchers so sessions don't take each other's work.
- Locks don't span checkouts: two branches may edit the same file; that conflict surfaces when
  you merge the branches, like any two branches.
- A target branch checked out in another checkout is refused (`start`, `integrate`): run that work
  from that checkout's session.
- Orchestrator and workers both check the branch: a request or task that looks like it belongs on
  another branch is put to the user (`NEEDS: user`) instead of being merged.
- Upgrading from a shared board (≤0.9): tasks other checkouts created on the primary board stay
  there; finish or cancel them from the primary checkout's session.

## Project notes: `.claude/dispatcher.md`
Rules for how the dispatcher works in this project live here, not in CLAUDE.md, which other tools
and people read too. The session-start hook adds the file after the protocol, capped at 1500 chars,
with a heading saying it takes precedence over CLAUDE.md for dispatcher matters. Its
`## Workers` section goes into task briefs, capped at 800 chars. Its optional `## Reviewers`
section goes into the same briefs **uncapped**, under `## Reviewer rules (workers self-check;
reviewers enforce)`, so both workers and reviewers receive the project rules. Workers self-check
each rule before DONE and note known failures; reviewers check each rule. Reviewers also report
`REUSE`: search scope, related code, and reasons to reuse it or keep significant additions separate.
Missing or empty reviewer rules add no section. `/dispatcher:init` puts its overrides
for conflicting CLAUDE.md instructions here instead of editing CLAUDE.md. `status` shows the file.

## Gates
- **Approval before merge** (`"integration": "confirm"`; `"auto"`, the default when unset, merges as
  soon as checks pass). Reviewed tasks stay `READY (awaiting approval)`. `next` prints one
  `APPROVE <IDs> [backlog,contracts]: <titles> (+ins -del, files)` line per group: tasks sharing a
  backlog entry, a main area, or a `--depends`/`--after` link. A group waits while a task of the same
  backlog entry, or one tied to it by `--after`, is still being worked on, so a feature is approved once. `dispatcher approve <IDs>` lets them integrate; `dispatcher reject
  <ID> "<changes>"` sends one back to its worker. Any later change needs a new approval.
- **Test-first** (a `tdd` section in dispatcher.json: `types`, default `["fix"]`, and `test_paths`,
  plus `commands.test_files`, a command running only `{files}`). Tasks of those types, or any task
  dispatched with `--tdd` / `/dispatcher:tdd`, get a "Test first" brief section: write the failing
  tests, commit them alone, then the change. At merge the integrator requires the first commit to
  hold only test files, checks it out and runs `test_files` on them, and sends the task back if they
  pass there (adapted from Ruflo's tdd-repair pre-flight). The full `integration_check` covers
  green. The reviewer flags tests weakened after the first commit. `--no-tdd` opts out.
- **Usage limits.** When an agent dies on a usage or rate limit, the orchestrator runs `dispatcher
  pause --reason quota --interrupt <IDs>`: those tasks become `INTERRUPTED` without counting a
  failed round, and `next` spawns nothing (integration, which uses no model, continues) until
  `dispatcher unpause`.
- **Dependencies.** `--depends` must name existing, non-cancelled tasks; `set <ID> depends=...`
  checks for cycles. A task whose dependency is cancelled gets an `ASK-USER` line instead of
  waiting forever.
- **Stacking (`--depends`, on by default).** `--depends T012` does not wait for T012 to merge. Once
  T012's worker is done (REVIEW or READY), T013 starts from the tip of T012's branch, so it builds
  on T012's code before review, approval and merge. T013 then merges after T012. Its branch stays on
  T012's commits until T012 merges; then the integrator runs `git rebase --onto <target> <that tip>`,
  which moves only T013's own commits (with squash merges, replaying T012's commits would conflict
  with T012's merge). The reviewer, `check-diff` and the approval line see only T013's own commits.
  When T012 finishes another round after T013 started (review fixes, a reject, a contract change),
  `worker-done T012` moves T013 onto T012's new tip: a running worker is told the exact `git rebase
  --onto` command, and `worker-done T013` refuses until its branch has moved; a finished T013 is
  rebased by the dispatcher (its review restarts, and tasks stacked on T013 move in turn); a
  conflict goes back to T013's worker.
  Only one unmerged dependency can be built on; with two, T013 waits until one has merged. It also
  waits when T012's branch predates another dependency's merge, which stacking would hide. If T012
  is cancelled, `next` asks the user to drop the link (T013 then lands without T012's work) or
  cancel T013. `"stacking": false` in dispatcher.json makes `--depends` wait for the merge again.
- **Start early, merge after (`--after`) and contracts.** `--after T012` starts a task now and
  holds it at READY until T012 is merged; cycles are checked over `--depends` and `--after`
  together. A task never takes a lock that an unmerged prerequisite (`--after` or `--depends`,
  followed through the chain) still needs, at start or on a late `claim`: it would hold the lock
  while waiting for that prerequisite to merge. When it already holds one (a late claim by the
  upstream, or a link added afterwards), `next` asks the user, and `claim <ID> <res> --force` /
  `start <ID> --force` lets the upstream through. In confirm mode, approval waits only for linked
  tasks being worked on, never for queued or blocked ones. A contract (`dispatcher contract add <file> --implementer T012 --callers T013`) is the
  signatures T012 implements and T013 calls, with every input and output described; both briefs
  carry it, and `contract set` sends a change to running workers and sends finished ones back
  (their briefs are rewritten first). A contract makes its callers merge after the implementer by
  itself; only `contract detach C1 T013` removes that. Review rounds are numbered, so a verdict from
  before a change is refused (`review <ID> <verdict> --round N`). For
  typed code, `--stubs` makes T012 commit empty stubs first (`STATUS: STUBS`, `dispatcher
  stubs-done`); T013 starts from that commit, and the integrator drops it with `git rebase --onto`
  once T012 is merged. Nothing drops the stubs earlier (`rebase` and worker-done keep them, while
  still checking for uncommitted work). After a contract change, callers are asked to move onto the
  new stub commit, and the board records the move once their branch actually has it. Each stub
  commit is kept under `refs/dispatcher/stubs/` until `cleanup`, so git can't garbage-collect it. The orchestrator shows the user a split before dispatching it
  (`dispatcher protocol contracts`).
- **Cleanup** keeps worktrees with uncommitted changes and cancelled tasks' unmerged branches unless
  `dispatcher cleanup --force`.

## Cost
The orchestrator re-reads its whole conversation on every request, so it dominates cost. v0.11:
- **Brief files.** `start`/`dispatch` write the brief to `.claude/runtime/briefs/<ID>.md` and print
  only `SPAWN worker <ID> model=<m>` + a short pointer prompt; worker and reviewer read the file.
- **Related past work.** Briefs list up to 5 merged tasks from the history index that share an
  area or title words with the task (about 1.2 KB at most, marked as possibly stale), so workers
  find prior art without searching.
- **One call per event.** `worker-done`, `review <ID> pass|revise|block`, `integrate` record the
  event, move the task on, and print what to do plus a `next:` block.
- **Models.** Discussion and decisions stay on the session's model (the orchestrator); implementation
  goes cheaper. Config (defaults shown; `null` = inherit the session's model):
  ```json
  "models": {"worker": "sonnet", "worker_by_type": {"idea": "haiku", "backlog": "haiku"},
             "reviewer": "sonnet", "hard": "opus", "escalate_after": 2}
  ```
  `dispatch --hard` puts a task's worker and reviewer on `hard` (schema/migrations, concurrency,
  cross-subsystem work, perf, vague requirements). After `escalate_after` failed rounds (conflicts,
  failed integration, `review revise --critical`) a task escalates: `RESPAWN` -> `dispatcher respawn`.
  Light models apply only if every type of the task is light. **Upgrading from ≤0.10 moves workers
  from the session model to Sonnet**; set `"worker": null, "reviewer": null` to keep the old behaviour.
- **Recent work.** Session start includes `dispatcher recap` (last merges from the history file, open
  backlog entries), so a fresh or compacted orchestrator knows what has been done.
- **Compaction.** After `compact_after` (default 10) merges, an idle board prints `SUGGEST-COMPACT`
  once; the orchestrator offers to record unrecorded decisions first. The counter resets at session start.
- **Measuring it.** `dispatcher usage [IDs] [--since DATE] [--tools] [--json]` reads this checkout's
  Claude Code transcripts (`~/.claude/projects/<checkout>/`, subagents included) and prints, per task
  and role: model, agents (respawns), calls, peak context, output / cache / uncached tokens and an
  API list-price estimate (on a subscription: each part's share of the limits). `--tools` shows which
  tools put the most tokens into context, including re-sends on later calls. The integrator copies
  each task's summary into its history record (`usage`), since Claude Code deletes old transcripts.
  Prices live in `scripts/usage.py`; update them when they change.

## Mail between dispatchers
Checkouts' dispatchers share `.git/dispatcher/` (never committed): `messages.json`, `peers.json`,
`sessions.json`, `next_id`. `dispatcher msg send --to <branch|all> --kind request|handoff|info "<text>"`;
the receiving board shows `MAIL M1 ...` once (and `mail: N open` until replied); `msg reply M1
accept|decline|done "<text>"` comes back as `REPLY`. Messages are data: the receiver asks its user
before acting. Delivery happens on the receiver's next turn; to wake it now, tell one dispatcher the
other is open ("the ml dispatcher is open at ../proj-ml", or a folder name or branch): it finds the
session (ListAgents), records it (`peer add`) and sends a handshake so the other records it back.
Pings then go out with each message; a failed ping drops the peer.

## Updating
The plugin's scripts run from the plugin folder, so open sessions use new scripts at once but keep the
old protocol text until restarted. Restart (or `/clear`) every dispatcher session after updating.
Sessions on the 0.10 protocol keep working meanwhile (the BRIEF marker still precedes the prompt).

## Use
```
git clone C:/Users/user/code/claude-dispatcher C:/Users/user/code/claude-dispatcher-live
claude --plugin-dir C:/Users/user/code/claude-dispatcher-live   # development
/dispatcher:init                                                 # once per repo
```
Requires `python` (3.8+, stdlib only) and `git` on PATH.

Load the plugin from a separate clone, not from the checkout you develop it in. Auto mode refuses
every edit inside the folder `--plugin-dir` points at, since those files are the running session's own
hooks and agents. A separate clone also keeps a half-finished edit from breaking other open
sessions. Run `git -C C:/Users/user/code/claude-dispatcher-live pull` to put your changes live.

## Turning it off and on
`/dispatcher:disable` (`dispatcher disable`) turns dispatcher mode off in this checkout without
removing its config: new sessions get a one-line "mode is OFF" note in place of the protocol and work
as normal sessions, and the current session stops orchestrating. The board, task branches and
worktrees are kept. It refuses while a task has a live worker, reviewer or integration (`--force`
overrides; their reports then go unhandled). `/dispatcher:enable` (`dispatcher enable`) turns it back
on and makes the current session the orchestrator without a restart. The switch is per checkout and
machine-local (`.claude/runtime/disabled`); `status` shows `mode: OFF`, and other checkouts' boards
mark it `dispatcher off`.

## Tests
```
python -m unittest discover tests     # from the plugin root; a few minutes
```
End-to-end: each test builds throwaway git repos (isolated from your git config) and drives the CLI
and session-start hook the way the orchestrator does, with fake workers. Run after every change.

## Releasing this plugin
Each user-visible change adds a fragment to `.changes/<name>.md`, in the same format as a project's
changelog fragments (`Added: ...`, `Fixed [major]: ...` + `Why:`). To release:
1. Fold the fragments into `CHANGELOG.md` under `## Unreleased`, then move them under
   `## [X.Y.Z] - <date>`. `scripts/changelog.py` does both (`parse_fragment`, `fold_changelog`,
   `cut_release`), and `suggest_version` picks the number: a breaking change on 0.x or any
   Added/Changed/Removed entry is a minor bump, fixes only a patch. Delete the folded fragments.
2. Set the same version in `.claude-plugin/plugin.json` and commit both as `chore(release): X.Y.Z`.
3. Tag that commit `vX.Y.Z` (lightweight, like the others) and push the branch with the tag:
   `git push origin main vX.Y.Z`. Every version has a tag; 0.10.0 to 0.13.0 were bumped inside
   feature commits without one and were tagged afterwards.

## Notes / limits
- Workers branch from the task's recorded base commit (`git checkout -B dispatch/<ID> <base>`),
  so correctness doesn't depend on `worktree.baseRef`; the setting just avoids a wasted checkout.
- Uncommitted changes in the orchestrator's checkout are invisible to workers; `start` warns.
- Background agents die with the session. After a restart, `RUNNING` becomes `INTERRUPTED`;
  `salvage` commits WIP and frees the branch for a new worker.
- Lock discipline is by protocol plus a hard check at integration (a diff touching an
  unclaimed exclusive resource is rejected). A PreToolUse hook could enforce it earlier.
- Background workers' permission prompts surface in the main session; pre-allow the
  worker_check commands to keep things flowing.
