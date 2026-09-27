"""Serialized, deterministic integration of one READY task. Deliberately dumb:
it never resolves conflicts or fixes failures; it sends the task back to NEEDS_FIX.

  rebase onto target -> undeclared-resource check -> integration checks
  -> fast-forward merge -> remove worktree + branches

Exit codes: 0 merged, 1 NEEDS_FIX, 2 not runnable, 3 merge blocked by the main checkout.
"""
import os
import subprocess

import dispatcher as d


def _fail(root, tid, msg, code=1, status="NEEDS_FIX"):
    with d.State(root) as st:
        t = st.get(tid)
        d.set_status(t, status, msg)
        if status == "NEEDS_FIX":
            d.note(t, "FIX: " + msg)
    print(f"{status} {tid}: {msg}")
    return code


def _run_checks(root, t, cfg, log_path):
    checks = cfg["commands"].get("integration_check", [])
    if not checks:
        return True, "no integration_check commands configured"
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "w", encoding="utf-8") as log:
        for c in checks:
            cwd = os.path.join(t["worktree"], c.get("cwd", "."))
            cmd = d.cmd_for_os(c)
            log.write(f"$ ({c.get('cwd', '.')}) {cmd}\n")
            log.flush()
            r = subprocess.run(cmd, cwd=cwd, shell=True, stdout=log, stderr=subprocess.STDOUT,
                               timeout=c.get("timeout", 1800))
            if r.returncode != 0:
                log.close()
                with open(log_path, encoding="utf-8", errors="replace") as f:
                    tail = "".join(f.readlines()[-25:])
                return False, f"`{cmd}` failed (exit {r.returncode}); log: {log_path}\n{tail}"
    return True, "checks passed"


def _fast_forward(root, branch, target):
    """ff-only merge into target, whether or not target is checked out in the main checkout."""
    cur = d.git(["rev-parse", "--abbrev-ref", "HEAD"], root).stdout.strip()
    if cur == target:
        # Touches the user's checkout; git refuses if uncommitted changes would be overwritten.
        return d.git(["merge", "--ff-only", branch], root, check=False)
    return d.git(["fetch", ".", f"{branch}:{target}"], root, check=False)


def run(root, tid):
    cfg = d.load_config(root)
    with d.State(root) as st:
        t = st.get(tid)
        busy = [x["id"] for x in st.tasks.values() if x["status"] == "INTEGRATING" and x["id"] != tid]
        if busy:
            print(f"WAIT {tid}: {busy[0]} is integrating")
            return 2
        if t["status"] != "READY":
            print(f"error: {tid} is {t['status']}, expected READY")
            return 2
        d.set_status(t, "INTEGRATING")
        t = dict(t)

    wt, branch, target = t.get("worktree"), t["branch"], t["target"]
    if not wt or not os.path.isdir(wt):
        return _fail(root, tid, "worktree missing; salvage/resume needed")

    for attempt in (1, 2):
        ok, msg = d.rebase_task(root, t)
        if not ok:
            return _fail(root, tid, msg)

        bad = d.undeclared(root, cfg, t, branch)
        if bad:
            detail = "; ".join(f"{r} ({', '.join(f)})" for r, f in bad.items())
            return _fail(root, tid, f"modified exclusive resources it never claimed: {detail}")

        ok, msg = _run_checks(root, t, cfg, os.path.join(d.paths(root)["logs"], f"{tid}-integrate.log"))
        if not ok:
            return _fail(root, tid, msg)

        r = _fast_forward(root, branch, target)
        if r.returncode == 0:
            break
        err = (r.stderr or r.stdout).strip()
        if "overwritten" in err or "uncommitted" in err or "local changes" in err:
            return _fail(root, tid, "main checkout has uncommitted changes that block the merge; "
                                    "commit/stash them, then integrate again", code=3, status="READY")
        if attempt == 2:
            return _fail(root, tid, f"fast-forward into {target} failed twice: {err}")
        print(f"{target} moved during integration; rebasing again")

    # Merged. Clean up; failures here don't undo the merge.
    cleanup = []
    d.git(["worktree", "unlock", wt], root, check=False)
    r = d.git(["worktree", "remove", "--force", wt], root, check=False)
    wt_gone = r.returncode == 0
    if not wt_gone:
        cleanup.append(f"worktree remove failed ({r.stderr.strip()[:120]}); run `dispatcher cleanup` later")
    if wt_gone:
        for b in (branch, t.get("orig_branch")):
            if b and d.merged(root, b, target):
                d.git(["branch", "-D", b], root, check=False)

    with d.State(root) as st:
        t2 = st.get(tid)
        if wt_gone:
            t2["worktree"] = None
        d.set_status(t2, "DONE", f"merged into {target}" + (f"; {'; '.join(cleanup)}" if cleanup else ""))
    print(f"DONE {tid}: merged {branch} into {target}")
    for c in cleanup:
        print(f"note: {c}")
    return 0
