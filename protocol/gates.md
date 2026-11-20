# Gates: approval, pause, test-first

## Approval (`integration: "confirm"` in dispatcher.json)
- Reviewed tasks stay READY until the user approves them. `next` prints one line per group:
  `APPROVE T004,T005 [B007,C1]: <titles> (+120 -30, 6 files)`. Tasks are grouped by shared backlog
  entry, `--depends`/`--after` link or main area. A group waits while a same-feature sibling (same
  backlog entry, or tied by `--after`) is still being worked on. A `[C1]` tag means the group
  includes a contract's signatures. `--after` tasks merge only after their upstream
  (`wait <ID>: merges after T00X`).
- Ask the user once per group, in one or two lines (titles + diff stats; offer
  `git diff <target>...dispatch/<ID>` if they want detail).
  - Yes: `dispatcher approve T004 T005`, then act on its `next:` block (INTEGRATE lines).
  - Changes wanted: `dispatcher reject <ID> "<what to change>"`, then act on the RESUME-WORKER /
    RESPAWN line it prints.
  - "Not now": leave the tasks READY; `next` asks again later.
- `integration: "auto"` (default when unset): READY tasks integrate without asking.

## Usage limits
- When a worker, reviewer or researcher fails with a usage-limit / rate-limit error (limit reached,
  429, overloaded), run `dispatcher pause --reason quota --interrupt <IDs of the tasks whose agents
  died>`. Don't retry or respawn; tell the user that work is paused.
- While paused, `next` prints `PAUSED` and no spawn lines. Integration (no model) still runs.
- When the user says the limits have reset: `dispatcher unpause`, then act on `next` (RESUME lines
  respawn the interrupted tasks from their branches).

## Test-first
- Fix tasks are test-first by default when dispatcher.json has a `tdd` section. Other code tasks opt in with
  `--tdd` (the user says "TDD", or uses `/dispatcher:tdd`). `--no-tdd` opts out (e.g. UI-only or
  trivial changes).
- A worker that can't write a meaningful failing test reports `BLOCKED`, `NEEDS: user`. Relay it;
  if the user agrees, `dispatcher set <ID> tdd=false` and SendMessage the worker to continue.
- The integrator checks the tests-only first commit fails before the fix; a failure there comes
  back as NEEDS_FIX like any other.
