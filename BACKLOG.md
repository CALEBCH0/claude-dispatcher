# Backlog

Decided, not yet scheduled. Ideas still being weighed live in IDEAS.md.

- **B001** [dispatcher] Stacked starts: a task waiting on a lock or `--depends` starts from the upstream's branch tip once the upstream worker reports DONE, instead of waiting for the merge. It merges after the upstream (an implicit `--after`), and integration drops the upstream's commits with `git rebase --onto <target> <the tip it started from>`, the mechanism stub-based callers already use. A revised upstream rebases the stack; a cancelled one asks the user. - parallelism discussion 2026-11-19
- **B002** [integrate] Merge train: integrate several approved READY tasks as one stack with one integration-check run, fast-forward them all, and bisect on failure (about log2 K extra runs). Costs: middle commits are never checked on their own, flaky tests hurt more, and train/bisect state must survive recovery. Only if READY tasks pile up behind slow checks. - parallelism discussion 2026-11-19
