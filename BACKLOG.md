# Backlog

Decided, not yet scheduled. Ideas still being weighed live in IDEAS.md.

- **B001** [dispatcher] Stacked starts past a lock: a task waiting on a lock that an upstream holds starts from that upstream's branch tip once its worker reports DONE, as a `--depends` task already does (stacking). Today it waits for the merge, because locks are held until DONE; it would need to take the lock over, merge after the upstream, and move when the upstream is revised. - parallelism discussion 2026-11-19
- **B002** [integrate] Merge train: integrate several approved READY tasks as one stack with one integration-check run, fast-forward them all, and bisect on failure (about log2 K extra runs). Costs: middle commits are never checked on their own, flaky tests hurt more, and train/bisect state must survive recovery. Only if READY tasks pile up behind slow checks. - parallelism discussion 2026-11-19
