"""Serialized, deterministic integration of one READY task. Deliberately dumb:
it never resolves conflicts or fixes failures; it sends the task back to NEEDS_FIX.

  rebase onto target -> undeclared-resource check -> test-first gate (tdd tasks) -> fold changelog fragment +
  append history record (one integrator commit) -> integration checks (skipped when
  every changed file matches documentation.docs_paths)
  -> fast-forward merge -> remove worktree + branches

Exit codes: 0 merged, 1 NEEDS_FIX, 2 not runnable, 3 merge blocked by the orchestrator's checkout.
"""
import json
import locale
import os
import re
import subprocess

import changelog
import dispatcher as d
import rules
import usage

OWN = {rules.COMMIT_ENV: "1"}  # the integrator's commits are already checked; the hook lets them through


def _fail(root, tid, msg, code=1, status="NEEDS_FIX"):
    cfg = d.load_config(root)
    with d.State(root) as st:
        t = st.get(tid)
        d.set_status(t, status, msg)
        follow = []
        if status == "NEEDS_FIX":
            d.note(t, "FIX: " + msg)
            follow = d.after_failure(cfg, t, msg, paused=bool(st.data.get("paused")))
    print(f"{status} {tid}: {msg}")
    if follow:
        print("\n".join(follow))
    d.print_next(root, tid, follow)
    return code


def local_exe(cmd, cwd):
    """Claude Code sets NoDefaultCurrentDirectoryInExePath=1, so cmd.exe won't run `gradlew.bat`
    from the working directory. Rewrite a bare first token that names a file in cwd to its
    absolute path (also fine on POSIX, where `gradlew` would need `./` anyway)."""
    first, sep, rest = cmd.strip().partition(" ")
    if first and not os.path.dirname(first) and os.path.isfile(os.path.join(cwd, first)):
        return f'"{os.path.join(cwd, first)}"{sep}{rest}'
    return cmd


def run_checks(base, checks, log_path, root):
    """Run configured check commands under `base` exactly as integration does. Shared with
    `dispatcher selftest` so setup problems surface at init, not at the first merge."""
    if not checks:
        return True, "no commands configured"
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "w", encoding="utf-8") as log:
        for c in checks:
            cwd = os.path.join(base, c.get("cwd", "."))
            cmd = local_exe(d.cmd_for_os(c, root), cwd)
            missing = d.missing_program(cmd)
            if missing:
                return False, (f"`{cmd}`: program not found: {missing}; create the venv / install the tool "
                               f"in {root} first (never copy a venv from another checkout)")
            log.write(f"$ ({c.get('cwd', '.')}) {cmd}\n")
            log.flush()
            try:
                r = subprocess.run(cmd, cwd=cwd, shell=True, stdout=log, stderr=subprocess.STDOUT,
                                   timeout=c.get("timeout", 1800))
                code = r.returncode
            except subprocess.TimeoutExpired:
                code = f"timeout after {c.get('timeout', 1800)}s"
            if code != 0:
                log.close()
                with open(log_path, "rb") as f:
                    raw = f.read()
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:  # tools write in the console code page (e.g. cp949)
                    text = raw.decode(locale.getpreferredencoding(False), errors="replace")
                tail = "".join(text.splitlines(keepends=True)[-25:])
                return False, f"`{cmd}` failed (exit {code}); log: {log_path}\n{tail}"
    return True, "checks passed"


def _run_checks(root, t, cfg, log_path):
    return run_checks(t["worktree"], cfg["commands"].get("integration_check", []), log_path, root)


def _ignored(wt, path):
    return d.git(["check-ignore", "-q", path], wt, check=False).returncode == 0


def _protected_edits(root, cfg, t):
    """Files only the integrator may write (workers use fragments instead)."""
    doc = cfg["documentation"]
    files = set(d.git(["diff", "--name-only", f"{t['target']}...{t['branch']}"], root).stdout.split())
    return sorted(f for f in (doc.get("changelog"), doc.get("history")) if f and f in files)


def _tdd_gate(root, cfg, t, wt):
    """Test-first tasks: the first commit holds only tests, and they fail without the change (the
    pre-flight of Ruflo's tdd-repair, moved to merge time). Returns an error message or None."""
    pats = (cfg.get("tdd") or {}).get("test_paths", d.TEST_PATHS)
    commits = d.git(["rev-list", "--reverse", f"{t['target']}..HEAD"], wt).stdout.split()
    if commits and re.search(r"\bstubs for C\d+", d.git(["log", "-1", "--format=%s", commits[0]], wt).stdout):
        commits = commits[1:]  # an implementer of stub contracts: stubs, then the failing tests, then the change
    if not commits:
        return "TDD: the branch has no commits"
    red = commits[0]
    files = d.git(["diff-tree", "--no-commit-id", "--name-only", "-r", red], wt).stdout.splitlines()
    rebuild = ("rebuild the branch so its first commit holds only the new tests (e.g. `git reset --soft "
               f"{t['target']}`, commit the tests, then commit the rest)")
    if not files or not all(any(d.match_path(f, x) for x in pats) for f in files):
        return (f"TDD: the first commit ({red[:10]}: {', '.join(files[:5]) or 'no files'}) must contain only "
                f"the new failing tests (paths matching {', '.join(pats)}); {rebuild}")
    if len(commits) == 1:
        return "TDD: the branch holds only the tests commit; the change itself is missing"
    c = cfg["commands"].get("test_files")
    if not c:
        print("note: test-first run check skipped (no commands.test_files in dispatcher.json)")
        return None
    cwd = c.get("cwd", ".")
    rel = [os.path.relpath(os.path.join(wt, f), os.path.join(wt, cwd)).replace("\\", "/") for f in files]
    run = d.cmd_for_os(c, root).replace("{files}", " ".join(f'"{f}"' for f in rel))
    missing = d.missing_program(run)
    if missing:
        return f"TDD: test command program not found: {missing}"
    log = os.path.join(d.paths(root)["logs"], f"{t['id']}-tdd.log")
    d.git(["checkout", "-q", "--detach", red], wt)
    try:
        ok, _ = run_checks(wt, [{"cwd": cwd, "run": run, "timeout": c.get("timeout", 600)}], log, root)
    finally:
        # The test run may have edited tracked files or left new ones (outputs the change commit
        # adds), which would block switching back. The worktree was clean before it, so anything
        # here came from the run; ignored build output stays.
        d.git(["reset", "-q", "--hard"], wt, check=False)
        d.git(["clean", "-fdq"], wt, check=False)
        back = d.git(["checkout", "-q", t["branch"]], wt, check=False)
    if back.returncode != 0:
        return (f"TDD: could not switch the worktree back to {t['branch']} after the test run "
                f"({(back.stderr or back.stdout).strip()[:200]}); run `git checkout {t['branch']}` in it")
    if ok:
        return (f"TDD: the tests from the first commit ({', '.join(files)}) already pass without the change, "
                f"so they don't test it; make them fail for the reason the task describes; log: {log}")
    return None


def _write_metadata(root, cfg, t):
    """Fold the changelog fragment and append the history record as one integrator commit.
    Returns (committed, error)."""
    wt, tid, doc = t["worktree"], t["id"], cfg["documentation"]
    commits = d.git(["log", "--reverse", "--format=%h", f"{t['target']}..HEAD"], wt).stdout.split()
    changed = d.git(["diff", "--name-only", f"{t['target']}...HEAD"], wt).stdout.split()
    frag_prefix = doc["fragments_dir"].rstrip("/") + "/"
    docs = [f for f in changed if d.is_doc_path(cfg, f) and not f.startswith(frag_prefix)]
    touched, notes, did = [], [], []

    frag_rel = f"{doc['fragments_dir']}/{tid}.md"
    frag = os.path.join(wt, frag_rel)
    if doc.get("changelog") and os.path.exists(frag):
        with open(frag, encoding="utf-8") as f:
            entries, bad = changelog.parse_fragment(f.read())
        if bad:
            return False, f"malformed changelog fragment {frag_rel}: " + "; ".join(bad)
        cl = os.path.join(wt, doc["changelog"])
        old, eol = changelog.read_text(cl)
        changelog.write_text(cl, changelog.fold_changelog(old, entries, tid, t.get("areas") or [], d.now()[:10]), eol)
        d.git(["rm", "-q", frag_rel], wt)
        touched.append(doc["changelog"])
        docs.append(doc["changelog"])
        did.append("fold changelog fragment")

    bid = t.get("backlog_item")
    if bid and doc.get("backlog"):
        if d.remove_backlog_entry(os.path.join(wt, doc["backlog"]), bid):
            touched.append(doc["backlog"])
            docs.append(doc["backlog"])
            did.append(f"remove backlog {bid}")
        else:
            notes.append(f"backlog entry {bid} not found in {doc['backlog']}; nothing removed")

    if doc.get("history"):
        if _ignored(wt, doc["history"]):
            notes.append(f"history file {doc['history']} is gitignored; not recorded")
        else:
            hp = os.path.join(wt, doc["history"])
            os.makedirs(os.path.dirname(hp) or wt, exist_ok=True)
            rec = {"task": tid, "title": t.get("title") or t["desc"][:80], "type": t.get("type", []),
                   "areas": t.get("areas", []), "claims": t["claims"],
                   # squashed commits get new hashes; find the task's commit via `git log --grep "Task: <ID>"`
                   "commits": commits if cfg["merge_style"] == "commits" else None,
                   "docs": sorted(set(docs)), "backlog": bid,
                   "mergedAt": d.now(), "target": t["target"], "origin": t.get("origin", "dispatch")}
            if t.get("rule_skips"):
                rec["rule_skips"] = t["rule_skips"]
            try:  # transcripts expire; the history keeps what the task cost
                rec["usage"] = usage.task_summary(root, tid)
            except Exception as e:  # a transcript format change must never block a merge
                notes.append(f"usage not recorded: {e}")
            with open(hp, "a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(rec) + "\n")
            touched.append(doc["history"])
            did.append("record history")

    for n in notes:
        print(f"note: {n}")
    if not touched:
        return False, None
    d.git(["add", "--"] + touched, wt)
    d.git(["commit", "-q", "-m", f"chore(changelog): {', '.join(did)}\n\n{d.commit_trailers(t)}"], wt, env=OWN)
    t["_did"] = did  # summarized in the squashed commit body
    return True, None


def _squash(wt, t, target, meta):
    """Replace the task's commits (worker commits + integrator metadata commit) with ONE commit:
    `type(area): title`, a body listing what went in, and Task/Backlog trailers."""
    # Squash onto the commit the task was rebased onto, NOT the target branch's current tip: if the
    # target moved during checks, a soft reset to its tip would make this commit's snapshot silently
    # revert the newer work. The fast-forward then fails and the normal retry rebases properly.
    onto = d.git(["merge-base", "HEAD", target], wt).stdout.strip()
    worker_tip = "HEAD~1" if meta else "HEAD"
    subjects = d.git(["log", "--reverse", "--format=%s", f"{onto}..{worker_tip}"], wt).stdout.splitlines()
    body = [f"- {s}" for s in subjects if s.strip()]
    if t.get("_did"):
        body.append(f"- {', '.join(t['_did'])}")
    msg = d.commit_subject(t) + "\n\n" + ("\n".join(body) + "\n\n" if body else "") + d.commit_trailers(t)
    d.git(["reset", "-q", "--soft", onto], wt)
    d.git(["commit", "-q", "-m", msg], wt, env=OWN)


def _fast_forward(root, branch, target):
    """ff-only merge into target, whether or not target is checked out in this checkout
    (`run` refuses targets checked out in another one: git won't move those from here)."""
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
        pending = d.after_pending(st, t)
        if pending:
            print(f"WAIT {tid}: merges after {', '.join(pending)}")
            return 2
        if cfg["integration"] == "confirm" and not t.get("approved"):
            print(f"error: {tid} is waiting for the user's approval (`dispatcher approve {tid}`)")
            return 2
        elsewhere = d.checked_out_elsewhere(root, t["target"])
        if elsewhere:
            print(f"error: {tid} targets {t['target']}, which is checked out in {elsewhere}; "
                  "integrate from the dispatcher in that checkout")
            return 2
        d.set_status(t, "INTEGRATING")
        t = dict(t)

    try:
        return _integrate(root, cfg, tid, t)
    except RuntimeError as e:  # a git step failed unexpectedly: never leave the task INTEGRATING
        return _fail(root, tid, f"integration stopped: {str(e)[:300]}")


def _save_tip(root, tid, sha):
    with d.State(root) as st:
        st.get(tid)["integrate_tip"] = sha


def _integrate(root, cfg, tid, t):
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
        prot = _protected_edits(root, cfg, t)
        if prot:
            return _fail(root, tid, f"edited integrator-owned files {prot}; use the changelog fragment instead")
        skips = rules.rule_skips(d.git(["log", "--format=%B", f"{target}..HEAD"], wt).stdout)
        broken, fired = rules.evaluate(cfg["documentation"]["rules"], rules.RangeDiff(wt, target), tid, skips)
        if broken:
            return _fail(root, tid, "co-change rules: " + "; ".join(broken))
        t["rule_skips"] = {k: v for k, v in skips.items() if k in fired}
        # From here on the integrator changes the worktree (test-first checkout, changelog commit,
        # squash). If it stops before a merge or a handled failure, the task leaves INTEGRATING
        # (reconcile, `set`, the RuntimeError handler) and set_status resets the worktree to this.
        _save_tip(root, tid, d.git(["rev-parse", "HEAD"], wt).stdout.strip())
        if t.get("tdd"):
            err = _tdd_gate(root, cfg, t, wt)
            if err:
                return _fail(root, tid, err)

        meta, err = _write_metadata(root, cfg, t)
        if err:
            return _fail(root, tid, err)

        changed = d.git(["diff", "--name-only", f"{target}...HEAD"], wt).stdout.split()
        if changed and all(d.is_doc_path(cfg, f) for f in changed):
            ok, msg = True, "docs-only change; build checks skipped"
            print(f"note: {msg}")
        else:
            ok, msg = _run_checks(root, t, cfg, os.path.join(d.paths(root)["logs"], f"{tid}-integrate.log"))
        if not ok:
            if meta:
                d.git(["reset", "-q", "--hard", "HEAD~1"], wt)  # hand the worker back its own commits only
            return _fail(root, tid, msg)

        pre = d.git(["rev-parse", "HEAD"], wt).stdout.strip()
        if cfg["merge_style"] == "squash":
            _squash(wt, t, target, meta)

        r = _fast_forward(root, branch, target)
        if r.returncode == 0:
            break
        d.git(["reset", "-q", "--hard", pre], wt)  # undo the squash: worker commits (+ metadata) again
        if meta:
            d.git(["reset", "-q", "--hard", "HEAD~1"], wt)  # regenerate metadata after the next rebase
        err = (r.stderr or r.stdout).strip()
        if "overwritten" in err or "uncommitted" in err or "local changes" in err:
            return _fail(root, tid, f"{root} has uncommitted changes that block the merge; "
                                    "commit/stash them, then integrate again", code=3, status="READY")
        if attempt == 2:
            return _fail(root, tid, f"fast-forward into {target} failed twice: {err}")
        print(f"{target} moved during integration; rebasing again")

    # Merged. Clean up; failures here don't undo the merge.
    cleanup = []
    wt_gone, err = d.remove_worktree(root, wt, force=True)  # merged: leftovers are build output
    if not wt_gone:
        cleanup.append(f"worktree remove failed ({err}); run `dispatcher cleanup` later")
    if wt_gone:
        for b in (branch, t.get("orig_branch")):
            if b and d.merged(root, b, target):
                d.git(["branch", "-D", b], root, check=False)

    with d.State(root) as st:
        t2 = st.get(tid)
        if wt_gone:
            t2["worktree"] = None
        t2["merged_commit"] = d.git(["rev-parse", target], root).stdout.strip()
        d.set_status(t2, "DONE", f"merged into {target}" + (f"; {'; '.join(cleanup)}" if cleanup else ""))
        st.data["merged_since_mark"] = st.data.get("merged_since_mark", 0) + 1
    d.remove_brief(root, tid)
    print(f"DONE {tid}: merged {branch} into {target}")
    for c in cleanup:
        print(f"note: {c}")
    d.print_next(root)
    return 0
