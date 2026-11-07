#!/usr/bin/env python3
"""claude-dispatcher commit-msg hook. `dispatcher hook install` copies this file and rules.py into
<git dir>/dispatcher-hook/ and points .git/hooks/commit-msg at it. Stdlib only.

Every commit: the subject must be `type(area): summary` (merges, reverts, fixup!/squash! pass).
Hand commits in the main checkout also: no direct changelog/history edits, and the project's
co-change rules (`Rule-skip: <rule>: <reason>` trailer turns one off). Worker checkouts get the
subject check only: their task is checked as a whole when it merges. Commits the dispatcher made
itself (record, release, integrator) carry DISPATCHER_COMMIT and pass straight through.
"""
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rules  # noqa: E402


def main(argv):
    if os.environ.get(rules.COMMIT_ENV) or len(argv) < 2:
        return 0
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True).stdout.strip()
    cfg = rules.load_config(top) if top else None
    if cfg is None:
        return 0  # not a dispatcher checkout (or its config isn't committed here)
    with open(argv[1], encoding="utf-8", errors="replace") as f:
        msg = f.read()
    problems = rules.subject_problems(msg, cfg.get("areas") or [])
    worker = "/.claude/worktrees/" in top.replace("\\", "/") + "/"
    hand = not worker and not rules.exempt(msg)
    if hand:
        doc = cfg.get("documentation") or {}
        owned = [p for p in (doc.get("changelog", "CHANGELOG.md"), doc.get("history", ".claude/history.jsonl")) if p]
        diff = rules.IndexDiff(top)
        hit = sorted(p for _, p in diff.changed() if p in owned)
        if hit:
            problems.append(f"{', '.join(hit)}: only the dispatcher writes these (changelog lines go in a "
                            "fragment; /dispatcher:commit writes it for you)")
        broken, _ = rules.evaluate(doc.get("rules") or [], diff, rules.trailer(msg, "Task"), rules.rule_skips(msg))
        problems += broken
    if problems:
        print("commit rejected by the dispatcher hook:", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        print("Fix it, add a `Rule-skip: <rule>: <reason>` trailer when a rule doesn't apply, or use "
              "/dispatcher:commit. (`git commit --no-verify` skips this check.)", file=sys.stderr)
        return 1
    if hand and not rules.trailer(msg, "Task"):
        print("dispatcher: committed without a task number, changelog line or history record; "
              "/dispatcher:commit records those.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
