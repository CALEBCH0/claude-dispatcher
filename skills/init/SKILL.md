---
name: init
description: Set up dispatcher mode in the current repository (config, worktree settings, gitignore). Use when the user asks to initialize or enable the dispatcher for a project.
disable-model-invocation: true
---

Set up dispatcher mode for this repository. Propose, then write only after the user confirms.

To check whether a path is ignored, use `git check-ignore -q <path>` and its exit code
(0 = ignored, 1 = not ignored). `-v` also prints paths matched by a `!` re-include rule, so its
output alone does not mean "ignored".

0. **Already initialized?** If `.claude/dispatcher.json` exists, this is an UPDATE, not a fresh
   setup: read the existing config, keep everything the user tuned (resources, commands, doc
   paths), and propose only additions/corrections (new resources for paths that now exist,
   stale paths that no longer exist, missing keys from the template) as a diff of the JSON.
   Never regenerate it from the template. Leave `.claude/runtime/` (task state) untouched; if
   `dispatcher status` shows active tasks, warn that resource renames affect their claims.
   Also ask any step-3 settings question not yet answered (e.g. commit attribution when
   `.claude/settings.json` has no `attribution` key), the step-2 `versioning` and `commit_hook`
   questions when the config lacks that key (`null`/`false` means the user already declined; with
   `commit_hook: true`, run `dispatcher hook install` to refresh this clone's copy), the step-2
   co-change rules scan (propose only rules not already in `documentation.rules`), and run the nested-CLAUDE.md check from
   step 1 (new nested files missing from `design_docs`/resources; split suggestion if the root
   file has grown), and the CLAUDE.md conflicts check from step 1: offer to move dispatcher
   rules found in CLAUDE.md (workflow, delegation, commit/merge rules) into `.claude/dispatcher.md`,
   writing that file during init and removing them from CLAUDE.md through a `--type docs` task
   once confirmed. No pointer line is added to CLAUDE.md: the session-start hook loads the file
   in dispatcher sessions only. Then skip to step 5 (re-check) and step 6.

1. **Inspect the repo.** Find this checkout's root (`git rev-parse --show-toplevel`; it may be a
   worktree for another branch, which gets its own dispatcher), current branch, whether the tree
   is clean, the build system(s) and where they live (Gradle, npm/pnpm, Python, CMake, Cargo,
   Go...), and existing test/typecheck/lint commands. Read CLAUDE.md if present.

   **Python environment:** if a folder the commands use has `requirements*.txt` / `pyproject.toml`
   / `setup.py` but no virtualenv in this checkout, ask whether to create one (`uv venv && uv
   sync` / `uv pip install -r`, else `python -m venv .venv` + pip). Never point commands at
   another checkout's venv or copy one.

   **CLAUDE.md conflicts:** look for instructions that contradict dispatcher mode: telling the
   main session to implement directly, to delegate to specific subagents (check that any named
   agents exist in `.claude/agents/` or a plugin), to commit/push/merge on its own, or a workflow
   section describing a different orchestration scheme. Also note obviously stale facts you
   happen to confirm (e.g. a DB version that disagrees with the code). Never edit CLAUDE.md.
   Resolve each conflict with an override line in `.claude/dispatcher.md` (the project's
   dispatcher notes; loaded at every session start after the protocol, capped at 1500 chars, and
   taking precedence over CLAUDE.md for how the dispatcher works), e.g. "Ignore CLAUDE.md's 'commit
   after each change': the integrator commits." Lines for workers go under a `## Workers` heading;
   that section reaches task briefs capped at 800 chars. Project review rules go under
   `## Reviewers`, delivered uncapped in the same briefs to both workers (self-check) and reviewers
   (enforce), under `## Reviewer rules (workers self-check; reviewers enforce)`. Propose the file's
   content with the rest in step 5. In
   update mode, offer to move dispatcher-specific rules found in CLAUDE.md there (as a
   `--type docs` task for the CLAUDE.md side). Stale facts: offer a `--type docs` task.

   **Nested CLAUDE.md files:** Claude Code loads a subfolder's `CLAUDE.md` only when working in
   that folder, while the root file is loaded by every session and every dispatcher agent
   (orchestrator, each worker, reviewer, researcher). So:
   - List existing nested `CLAUDE.md` files (`git ls-files "*CLAUDE.md"`). Each one belongs in
     `documentation.design_docs` and gets its own exclusive resource (e.g. `doc_claude_ml` for
     `ml/CLAUDE.md`). Propose adding any that are missing.
   - Suggest a split only when it pays off: the root file is long (roughly 150+ lines) AND has
     sizable sections that apply to a single subsystem folder (e.g. `android-app/`, `ml/`,
     `backend/`, `apps/web/`). Split by folder boundary, not by language: nested files load by
     directory. The root keeps what must be known before touching any file: project purpose, a
     short map, cross-cutting flows, every "never do X" rule, and pointers to the nested files;
     the nested file gets folder-specific build gotchas, toolchain quirks and conventions. Small
     or single-module repos keep one file. Offer the split as a `--type docs` task; never do it
     during init.
   - Every nested CLAUDE.md needs a one-line pointer in the root (path + what it covers): nested
     files only load when an agent reads a file in that folder, so the orchestrator, or a reviewer
     reading only a diff, would otherwise never know they exist. Flag nested files without a
     pointer, and pointers to files that no longer exist.

2. **Draft `.claude/dispatcher.json`** from `${CLAUDE_PLUGIN_ROOT}/templates/dispatcher.json`:
   - `commands.worker_check`: the fastest meaningful check (compile/typecheck of the main module).
   - `commands.integration_check`: full build + unit tests. No device/emulator tests.
   - Each command is `{"cwd": "<dir relative to repo root>", "run": "...", "run_windows": "..."}`;
     add `run_windows` when the Windows form differs (e.g. `gradlew.bat` vs `./gradlew`).
   - **Never hardcode machine-specific absolute paths** (user names, clone locations) in the
     committed config. Commands run from a worker's worktree, so anything untracked that lives
     only in the orchestrator's checkout (its venv) must be referenced through a placeholder
     resolved at run time: `${MAIN_ROOT}` (native path of the orchestrator's checkout: the main
     one, or the worktree whose session runs this dispatcher), `${MAIN_ROOT_POSIX}` (forward
     slashes), `${MAIN_ROOT_WSL}` (`/mnt/c/...`, for `wsl -e` on Windows), `${PRIMARY_ROOT}` (+
     `_POSIX`/`_WSL`: the repo's original checkout, only for things that exist solely there, such
     as a local SDK copy), `${HOME}`, `${env:NAME}`. Quote them (paths may contain spaces), e.g.
     `"run": "\"${MAIN_ROOT_POSIX}/ml/.venv/bin/python\" -m pytest tests -q"` with
     `"run_windows": "wsl -e \"${MAIN_ROOT_WSL}/ml/.venv/bin/python\" -m pytest tests -q"`.
     `${...}` is reserved for these; shell variables in commands use `$VAR` / `%VAR%`.
   - Anything that genuinely differs per machine and can't be expressed that way goes in
     `.claude/dispatcher.local.json` (same shape; dicts merge, lists replace; must be
     gitignored), never in the committed file. In update mode, convert existing hardcoded
     absolute paths to placeholders.
   - `merge_style`: `"squash"` (default: each task lands as ONE commit on the target branch,
     `type(area): summary` with `Task:`/`Backlog:` trailers) or `"commits"` (keep every worker
     commit plus the integrator's changelog commit). Mention the choice; default squash.
   - `models`: subagent models (template defaults: workers/reviewer on sonnet, idea/backlog workers
     on haiku, `hard` = opus for `--hard` and escalated tasks; `null` = inherit the session's
     model). Mention it in one line; in update mode, note that a config without `models` now gets
     these defaults (workers no longer inherit the session model) and offer `null` to keep that.
   - `integration`: `"confirm"` (template: reviewed tasks wait as READY until the user approves them,
     asked once per feature group) or `"auto"` (merge as soon as checks pass; the default when the
     key is missing). Ask which they want in one line.
   - `tdd` + `commands.test_files`: test-first. `tdd.types` (template `["fix"]`) default to it,
     other tasks opt in with `--tdd` / `/dispatcher:tdd`. `tdd.test_paths`: where this repo's tests
     live (adapt the template's patterns). `test_files.run`: a command running ONLY the given test
     files, `{files}` = space-separated quoted paths relative to its `cwd` (e.g.
     `python -m pytest {files} -q`, `npx vitest run {files}`). Without it the integrator still
     checks the first commit is tests-only but can't check that they failed. Leave `tdd` out if the
     repo has no automated tests; update mode: propose it if missing.
   - `areas`: the allowed commit scopes, derived from the repo's subsystems/folders (e.g.
     `tracker, blocker, ml, build, ci, docs`); 5-12 short lowercase names. Tasks' `--areas`
     are validated against it, keeping `git log` scannable. Update mode: propose it if missing.
   - **Path patterns** (resources, `docs_paths`) are relative to the repo root: `CLAUDE.md` is
     only the root file, `ml/CLAUDE.md` only that one; `**/` means any folder (`**/CLAUDE.md`),
     `*` stays within one folder, `**` crosses folders. Never rely on a bare name matching
     subfolders. Default `docs_paths`: `**/README.md`, `**/CLAUDE.md`, `CHANGELOG.md`,
     `docs/**`, `.changes/**`. In update mode, run `dispatcher lint` and fix what it reports.
   - `exclusive_resources`: only *semantic serialization points*, typically a handful:
     DB schema + migrations, app manifest, dependency/build config, global config/constants
     registries, generated schemas, public API registries. Use real paths from this repo.
     Add `{"capacity": 1, "note": "..."}` entries for non-file resources such as `device`.
     Do NOT try to lock ordinary source files.

   - `documentation`: `changelog` (default `CHANGELOG.md`; null to disable), `fragments_dir`
     (default `.changes`), `history` (tracked JSONL index, default `.claude/history.jsonl`; null to
     disable), `design_docs` (the project's real design/architecture docs, e.g. `CLAUDE.md`,
     `docs/*.md`), `adr_dir` (e.g. `docs/ADR`, or null for no ADRs), `readme`, `ideas` (e.g.
     `docs/IDEAS.md`), `roadmap` (if the project has one), `backlog` (e.g. `docs/BACKLOG.md`: decided but unscheduled work), and `docs_paths` (path patterns that are
     pure documentation; a diff touching only these skips build checks; path-based, never `*.json`
     or other extensions that also match code/config). Check each path with
     `git check-ignore -q`; if the history file or changelog would be ignored, propose a tracked
     location instead (e.g. `docs/history.jsonl`).
   - `documentation.rules` (co-change rules): look in CLAUDE.md (root and nested), `.claude/dispatcher.md`
     and the design docs for instructions of the form "when you change X, also update Y" (schema ->
     version constant + version table, API -> API docs, a registry -> its docs). Offer each as a rule:
     `{"name", "when": [patterns], "update": [patterns], "why", "checks": [...]}`; checks: `increment`
     (a regex with a (group) around a number that must go up by exactly 1, `as` names it),
     `added_line` (a new line in `file` must match; `{name}` = an `as` value, `{task}` = the task
     ID), `immutable` (existing files under a pattern never change, e.g. exported DB schemas). Read a
     few lines of the real files to write the regexes, show the rule with an example of what passes,
     and keep the prose in CLAUDE.md (people and other tools read it). Run `dispatcher lint` after.
     Version files and version tables are also exclusive resources (two tasks must not bump at once).
   - `commit_hook` (ask once, `true`/`false`): install the commit-msg hook in this clone? It checks
     every commit, including IDE/terminal ones: `type(area): summary` subjects, no direct changelog
     edits, the co-change rules. On a yes, set `"commit_hook": true` and run `dispatcher hook install`;
     if it reports an existing hook or core.hooksPath (husky, pre-commit), show the user the line it
     printed to add there. Mention that hooks are per clone (`.git/hooks`); session start reminds
     other clones of a project with `commit_hook: true` to install it.
   - `versioning` (optional; ask once, write `"versioning": null` on a no so update mode doesn't
     ask again): does the user want
     `dispatcher release` to cut versioned releases from the changelog? If so: `scheme` `semver`
     (default) or `calver` (`YYYY.M.N`), `files` holding the project's version string (look for
     `pyproject.toml`, `package.json`, `__version__`; only files whose first such line is
     `version = "..."`, `"version": "..."` or `__version__ = "..."`; Gradle's `versionName` /
     `versionCode` are not supported, so Android apps bump those by hand), and `tag` (git tag `v<version>`). Mention
     that the current version comes from the newest `## [x.y.z]` changelog heading, else that file.
   - Design docs that several tasks may edit (CLAUDE.md, architecture docs) should also be
     exclusive resources, one per document; likewise the ideas doc, the backlog doc and the ADR dir. Never make the
     changelog a resource (only the integrator writes it).
   - Recommended minimal doc set: README, CHANGELOG (created on first fragment), design docs
     (reuse what exists, e.g. CLAUDE.md; don't create a duplicate DESIGN.md), IDEAS, BACKLOG, ADR/. Do not
     create missing docs during init; offer a `--type docs` task to create them.

3. **Worktree setup:**
   - `.claude/settings.json`: merge in `{"worktree": {"baseRef": "head"}}` (keep existing keys).
   - **Commit attribution (ask, don't assume):** Claude Code adds a `Co-Authored-By: Claude`
     trailer to commits Claude makes (orchestrator, workers) and a line to PR descriptions.
     Ask the user once: keep it, or hide it for this repo? If hide, merge
     `{"attribution": {"commit": "", "pr": ""}}` into `.claude/settings.json`. Mention that this
     file is committed, so it applies on every machine and to anyone else working in the repo,
     and that it doesn't rewrite existing commits. Skip the question if `attribution` is
     already set there.
   - `.worktreeinclude` at the repo root: gitignored files that builds need in a fresh checkout
     (e.g. `local.properties`, `.env`). Check each candidate with `git check-ignore -q <file>`;
     only ignored files are copied (tracked files are already in every worktree).

4. **Gitignore:** ensure `.claude/runtime/`, `.claude/worktrees/` and `.claude/dispatcher.local.json` are ignored. Then check
   whether `.claude/dispatcher.json` (and `.claude/dispatcher.md`, if proposed) itself is ignored (`git check-ignore -q`; `-v` shows which
   rule). If it is, tell the user which rule ignores it and offer the minimal change to commit
   it. A directory rule like `.claude/` must become `.claude/*` (git can't re-include a file
   inside an excluded directory), and `!` re-include lines must come after any later rule that
   matches (e.g. `*.json`). Do not change broad ignore rules without their OK.

5. **Show the user** the proposed config (resources with their paths, commands), the CLAUDE.md
   conflicts from step 1, and the files you will create/modify. After confirmation, write them,
   then validate:
   - `python "${CLAUDE_PLUGIN_ROOT}/scripts/dispatcher.py" status` (config parses).
   - `python "${CLAUDE_PLUGIN_ROOT}/scripts/dispatcher.py" selftest`, run with the Bash tool and
     `run_in_background: true` since a full build can take minutes. It runs `worker_check` and
     `integration_check` in this checkout exactly as the integrator does. Report PASS/FAIL per
     check. On FAIL, read the log tail and diagnose: missing toolchain on PATH (e.g. `JAVA_HOME`
     unset while Android Studio's bundled JDK exists, `node`/`python` not found), a build that is
     already broken on the current branch, or a wrong command. Every code task's integration
     will fail the same way until it's fixed, so say so plainly. Machine setup (env vars,
     installs) is the user's to do; repo problems can become the first dispatcher tasks.
   - A selftest pass with uncommitted changes in this checkout reflects those changes, not
     the last commit the workers will start from; mention that if the tree is dirty.

6. Tell the user: commit the new/changed files (workers start from the last commit and can't
   see uncommitted work); dispatcher mode activates at the next session start (or after
   `/clear`); background workers' permission prompts surface in the main session, so they may
   want to pre-allow the worker_check commands; and the first sensible tasks (fix CLAUDE.md
   conflicts, fix a broken build, create missing docs).
