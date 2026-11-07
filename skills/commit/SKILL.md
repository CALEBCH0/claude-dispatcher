---
name: commit
description: Commit the user's own (hand-made) changes in the dispatcher's format - groups them into commits, writes changelog lines (asking for the Why on major/critical fixes), checks docs and co-change rules, and records each as a task with a T-number and history. Use when the user asks to commit their changes in a dispatcher project.
argument-hint: "[files, or a hint about the change]"
---

Commit the user's uncommitted changes as dispatcher-format commits. You do the judgment; the
`record` command does every write (changelog, history, backlog, commit) and every check.

CLI: `python "${CLAUDE_PLUGIN_ROOT}/scripts/dispatcher.py" <command>` (below: `dispatcher`).
Hint from the user: $ARGUMENTS

## 1. Look
- `git status --porcelain --untracked-files=all` and `git diff HEAD --stat`. Nothing changed: say
  so and stop. Limit yourself to the files the hint names, if it names any.
- Read the diff (`git diff HEAD -- <files>`; read new files) to understand each change.
- `dispatcher status` once: the `areas:`, the exclusive resources and which tasks hold them.
- `.claude/dispatcher.json` `documentation`: design docs, `rules`.

## 2. Group
Propose one commit per purpose (a fix, a feature, a docs tweak), then by area. Never split a
file across commits. Show the list (subject + files); the user may accept, merge groups ("1+3") or
move files ("README.md -> 1"). One obvious group: skip the question.

## 3. Decide each commit's fields
- `--type` (fix, feature, refactor, perf, docs, test, chore, setup), `--areas` (from `areas:`, first =
  commit scope), `--title`: the subject without `type(area):`, imperative, specific, < 60 chars.
- Changelog lines (only for user-meaningful changes), fragment format: `<Category> [tags]: <text>`,
  Category Added/Changed/Fixed/Removed, tags from breaking, perf, ux, config, schema, security, deps.
  Fix severity: `critical` = crash, data loss/corruption, security hole, silent failure; `major` =
  wrong results, regression, or a cause that took real investigation; trivial fixes get none.
  Each critical/major fix needs `  Why: <root cause>` and, when known, `  Missed because: <how it
  slipped through>`. You can't see the cause in a diff: ASK the user, one question per such fix:
  "What was the cause, and why wasn't it caught?" A `breaking` change adds `  Migrate: <...>`.
- `--backlog B007` if the change completes a backlog entry (read the backlog file once if the user
  mentions one).

## 4. Docs and rules
- Docs the change made stale (design docs, README, the nested CLAUDE.md of a folder it touches):
  propose the edits; they join that commit's files. Not for trivia.
- Co-change rules: for each rule whose `when` matches the group's files, the `update` files must be
  in the group and its checks must hold (version +1, a new row...). Propose the missing edits. A
  rule that doesn't apply (e.g. a comment-only edit): `--rule-skip "<rule>: <reason>"`, with the
  user's agreement.
- Run `dispatcher record --dry-run ...` per group (same arguments as below): it runs every check
  and commits nothing. Fix what it reports.

## 5. Heavy changes: offer submit
If a group touches an exclusive resource, is a `critical` fix, or is large (roughly 300+ changed
lines or 3+ areas), say: "This looks like a submit (review + integration checks); switch?" On a
yes, continue with `/dispatcher:submit` for that group. The user decides.

## 6. Preview, then record
Show every group once: subject, files, changelog lines, doc edits, rules (fired / skipped). On the
user's yes, make the doc edits, then per group, in order:
1. Write its changelog lines to `.claude/runtime/fragment-<n>.md` (skip if none).
2. `dispatcher record <files...> --title "<title>" --type <type> --areas <areas>
   [--fragment .claude/runtime/fragment-<n>.md] [--backlog B007] [--rule-skip "<rule>: <reason>"]
   [--allow-locked]`
3. It prints `RECORDED T052: <subject> (<sha>)`. On an error, report it and stop; nothing of that
   group was committed.
`--allow-locked` only after the user agreed to commit despite a running task holding the resource.

Never push. Never edit CHANGELOG.md or the history file yourself. Reply with the RECORDED lines.
