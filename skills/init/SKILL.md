---
name: init
description: Set up dispatcher mode in the current repository (config, worktree settings, gitignore). Use when the user asks to initialize or enable the dispatcher for a project.
disable-model-invocation: true
---

Set up dispatcher mode for this repository. Propose, then write only after the user confirms.

1. **Inspect the repo.** Find the main checkout root (`git rev-parse --show-toplevel`), current
   branch, whether the tree is clean, the build system(s) and where they live (Gradle,
   npm/pnpm, Python, CMake, Cargo, Go...), and existing test/typecheck/lint commands. Read
   CLAUDE.md if present.

2. **Draft `.claude/dispatcher.json`** from `${CLAUDE_PLUGIN_ROOT}/templates/dispatcher.json`:
   - `commands.worker_check`: the fastest meaningful check (compile/typecheck of the main module).
   - `commands.integration_check`: full build + unit tests. No device/emulator tests.
   - Each command is `{"cwd": "<dir relative to repo root>", "run": "...", "run_windows": "..."}`;
     add `run_windows` when the Windows form differs (e.g. `gradlew.bat` vs `./gradlew`).
   - `exclusive_resources`: only *semantic serialization points*, typically a handful:
     DB schema + migrations, app manifest, dependency/build config, global config/constants
     registries, generated schemas, public API registries. Use real paths from this repo.
     Add `{"capacity": 1, "note": "..."}` entries for non-file resources such as `device`.
     Do NOT try to lock ordinary source files.

   - `documentation`: `changelog` (default `CHANGELOG.md`; null to disable), `fragments_dir`
     (default `.changes`), `history` (tracked JSONL index, default `.claude/history.jsonl`; null to
     disable), `design_docs` (the project's real design/architecture docs, e.g. `CLAUDE.md`,
     `docs/*.md`), `adr_dir` (e.g. `docs/ADR`, or null for no ADRs), `readme`, `ideas` (e.g.
     `docs/IDEAS.md`), `roadmap` (if the project has one), and `docs_paths` (path patterns that are
     pure documentation; a diff touching only these skips build checks; path-based, never `*.json`
     or other extensions that also match code/config). Check each path with
     `git check-ignore -v`; if the history file or changelog would be ignored, propose a tracked
     location instead (e.g. `docs/history.jsonl`).
   - Design docs that several tasks may edit (CLAUDE.md, architecture docs) should also be
     exclusive resources, one per document; likewise the ideas doc and ADR dir. Never make the
     changelog a resource (only the integrator writes it).
   - Recommended minimal doc set: README, CHANGELOG (created on first fragment), design docs
     (reuse what exists, e.g. CLAUDE.md; don't create a duplicate DESIGN.md), IDEAS, ADR/. Do not
     create missing docs during init; offer a `--type docs` task to create them.

3. **Worktree setup:**
   - `.claude/settings.json`: merge in `{"worktree": {"baseRef": "head"}}` (keep existing keys).
   - `.worktreeinclude` at the repo root: gitignored files that builds need in a fresh checkout
     (e.g. `local.properties`, `gradle.properties` if ignored, `.env`). Check each candidate
     with `git check-ignore -v <file>`; only ignored files are copied.

4. **Gitignore:** ensure `.claude/runtime/` and `.claude/worktrees/` are ignored. Then check
   whether `.claude/dispatcher.json` itself is ignored (`git check-ignore -v .claude/dispatcher.json`).
   If it is, tell the user which rule ignores it and offer the minimal change to commit it; do
   not change broad ignore rules without their OK.

5. **Show the user** the proposed config (resources with their paths, commands) and the files
   you will create/modify. After confirmation, write them, then run
   `python "${CLAUDE_PLUGIN_ROOT}/scripts/dispatcher.py" status` to validate.

6. Tell the user dispatcher mode activates at the next session start (or after `/clear`), and
   that background workers' permission prompts will surface in the main session, so they may
   want to pre-allow the worker_check commands.
