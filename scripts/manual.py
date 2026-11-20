"""The user's own (hand-made) changes, in the dispatcher's format.

  record: commit them now, as a task that is DONE on arrival: T-number, `type(area): title` +
          trailers, changelog lines, history record, backlog entry, co-change rules.
          (/dispatcher:commit decides the fields with the user, then calls this.)
  submit: move them onto a task branch and run that task through the normal pipeline
          (docs worker -> reviewer -> integrator). (/dispatcher:submit)
"""
import contextlib
import io
import os

import changelog
import dispatcher as d
import rules

OWN = {rules.COMMIT_ENV: "1"}  # already checked here; the commit-msg hook lets it through


def _files(root, names):
    """Paths relative to the checkout. A folder becomes its changed files (modified, deleted and
    new ones git doesn't ignore): the steps below move single files in and out of the checkout."""
    out = []
    for n in names:
        rel = os.path.relpath(os.path.abspath(n), root).replace("\\", "/")
        if rel.startswith("../"):
            raise SystemExit(f"error: {n} is outside {root}")
        if os.path.isdir(os.path.join(root, rel)):
            listed = d.git(["ls-files", "-z", "-m", "-d", "-o", "--exclude-standard", "--", rel], root).stdout
            out += [f for f in listed.split("\0") if f]
        else:
            out.append(rel)
    return sorted(set(out))


def _common(root, cfg, st, files):
    """Shared refusals. -> the target branch."""
    doc = cfg["documentation"]
    own = [f for f in files if f in (doc.get("changelog"), doc.get("history"))]
    if own:
        raise SystemExit(f"error: {', '.join(own)}: only the dispatcher writes these; put changelog lines in "
                         "--fragment instead")
    busy = [t["id"] for t in st.tasks.values() if t["status"] == "INTEGRATING"]
    if busy:
        raise SystemExit(f"error: {busy[0]} is integrating; try again when it finishes")
    target = d.resolve_target(root, cfg)
    if d.current_branch(root) != target:
        raise SystemExit(f"error: this checkout is on {d.current_branch(root)}, its dispatcher targets {target}")
    if not d.git(["status", "--porcelain", "--untracked-files=all", "--"] + files, root).stdout.strip():
        raise SystemExit(f"error: no changes in {', '.join(files)}")
    return target


def _skips(values):
    out = {}
    for v in values or []:
        name, _, reason = v.partition(":")
        if not name.strip() or not reason.strip():
            raise SystemExit(f"error: --rule-skip must be `<rule>: <reason>`, got {v!r}")
        out[name.strip()] = reason.strip()
    return out


def _snapshot(root, rels):
    snap = {}
    for rel in rels:
        p = os.path.join(root, rel)
        if os.path.exists(p):
            with open(p, "rb") as f:
                snap[rel] = f.read()
        else:
            snap[rel] = None
    return snap


def _restore(root, snap):
    for rel, raw in snap.items():
        p = os.path.join(root, rel)
        if raw is None:
            if os.path.exists(p):
                os.remove(p)
        else:
            with open(p, "wb") as f:
                f.write(raw)


def record(a, root):
    cfg = d.load_config(root)
    _, types, areas, backlog = d.task_fields(cfg, a)
    files, doc = _files(root, a.files), cfg["documentation"]
    entries = []
    if a.fragment:
        entries, bad = changelog.parse_fragment(changelog.read_text(a.fragment)[0])
        if bad:
            raise SystemExit("error: changelog lines: " + "; ".join(bad))
    skips = _skips(a.rule_skip)
    with d.State(root) as st:
        target = _common(root, cfg, st, files)
        other = sorted(set(d.git(["diff", "--cached", "--name-only"], root).stdout.splitlines()) - set(files))
        if other:
            raise SystemExit(f"error: other files are staged ({', '.join(other)}); unstage them or add them to "
                             "this commit")
        held = [f"{r} held by {', '.join(h)}" for r in d.resources_for(cfg, files) for h in [d.holders(st, r)] if h]
        if held and not a.allow_locked:
            raise SystemExit("error: " + "; ".join(held) + ". That task will likely conflict when it merges: commit "
                             "anyway with --allow-locked, or `dispatcher submit` to wait for the lock.")
        d.git(["add", "-A", "--"] + files, root)
        broken, fired = rules.evaluate(doc["rules"], rules.IndexDiff(root), None, skips)
        subject = d.commit_subject({"type": types, "areas": areas, "title": a.title, "desc": a.desc or a.title})
        if broken or a.dry_run:
            d.git(["reset", "-q", "--"] + files, root, check=False)  # leave the index as it was
            if broken:
                raise SystemExit("error: co-change rules:\n- " + "\n- ".join(broken) + "\nFix them, or pass "
                                 "--rule-skip '<rule>: <reason>' when a rule doesn't apply to this change.")
            print(f"OK {subject}: {len(files)} file(s); rules fired: {', '.join(fired) or 'none'}"
                  + "".join(f"\nWARNING: {h}" for h in held))
            return
        n = d.next_task_id(root, st.data["next_id"])
        tid = f"T{n:03d}"
        st.data["next_id"] = n + 1
        head = d.git(["rev-parse", "HEAD"], root).stdout.strip()
        t = d.new_task(tid, a.desc or a.title, a.title, types, areas, [], backlog, origin="commit", qc=False,
                       target=target, base_commit=head, rule_skips={k: v for k, v in skips.items() if k in fired})
        meta = [x for x in (doc.get("changelog") if entries else None, doc.get("backlog") if backlog else None,
                            doc.get("history")) if x]
        snap, add = _snapshot(root, meta), []
        if entries and doc.get("changelog"):
            p = os.path.join(root, doc["changelog"])
            text, eol = changelog.read_text(p)
            changelog.write_text(p, changelog.fold_changelog(text, entries, tid, areas, d.now()[:10]), eol)
            add.append(doc["changelog"])
        if backlog and doc.get("backlog"):
            if d.remove_backlog_entry(os.path.join(root, doc["backlog"]), backlog):
                add.append(doc["backlog"])
            else:
                print(f"note: backlog entry {backlog} not found in {doc['backlog']}; nothing removed")
        rec = {"task": tid, "title": t["title"], "type": types, "areas": areas, "claims": [], "commits": None,
               "docs": sorted({f for f in files if d.is_doc_path(cfg, f)} | ({doc["changelog"]} if entries and
                                                                              doc.get("changelog") else set())),
               "backlog": backlog, "mergedAt": d.now(), "target": target, "origin": "commit"}
        if t["rule_skips"]:
            rec["rule_skips"] = t["rule_skips"]
        hist = d.append_history(cfg, root, rec)
        if hist:
            add.append(hist)
        if add:
            d.git(["add", "--"] + add, root)
        r = d.git(["commit", "-q", "-m", f"{subject}\n\n{d.commit_trailers(t)}"], root, check=False, env=OWN)
        if r.returncode != 0:
            _restore(root, snap)
            d.git(["reset", "-q", "--"] + files + add, root, check=False)
            raise SystemExit(f"error: commit failed; nothing recorded, your changes are still in the working "
                             f"tree:\n{(r.stderr or r.stdout).strip()}")
        sha = d.git(["rev-parse", "HEAD"], root).stdout.strip()
        d.set_status(t, "DONE", f"committed by hand as {sha[:10]}")
        st.tasks[tid] = t
    print(f"RECORDED {tid}: {subject} ({sha[:10]})")
    for h in held:
        print(f"WARNING: {h}; that task will likely come back with a conflict")


def submit(a, root):
    cfg = d.load_config(root)
    claims, types, areas, backlog = d.task_fields(cfg, a)
    files = _files(root, a.files)
    with d.State(root) as st:
        target = _common(root, cfg, st, files)
        claims = sorted(set(claims) | set(d.resources_for(cfg, files)))  # its files decide what it must hold
        n = d.next_task_id(root, st.data["next_id"])
        tid = f"T{n:03d}"
        st.data["next_id"] = n + 1
        head = d.git(["rev-parse", "HEAD"], root).stdout.strip()
        t = d.new_task(tid, a.desc, a.title, types, areas, claims, backlog, origin="submit", qc=True, tdd=False,
                       hard=bool(a.hard), resume=True)
        # Commit the files onto the task branch through a temporary index: this checkout's own
        # staging stays as it is, and no hook runs (the pipeline checks the result).
        idx = os.path.join(d.paths(root)["runtime"], f"submit-{tid}.index")
        env = {"GIT_INDEX_FILE": idx}
        try:
            d.git(["read-tree", head], root, env=env)
            d.git(["add", "-A", "--"] + files, root, env=env)
            tree = d.git(["write-tree"], root, env=env).stdout.strip()
        finally:
            if os.path.exists(idx):
                os.remove(idx)
        msg = f"{d.commit_subject(t)}\n\nWritten by hand, submitted from {target}.\n\n{d.commit_trailers(t)}"
        sha = d.git(["commit-tree", tree, "-p", head, "-m", msg], root).stdout.strip()
        d.git(["branch", t["branch"], sha], root)
        # The change lives on the task branch now: take it out of this checkout.
        try:
            tracked = [f for f in files if d.git(["cat-file", "-e", f"{head}:{f}"], root, check=False).returncode == 0]
            if tracked:
                d.git(["checkout", head, "--"] + tracked, root)
            for f in files:
                if f not in tracked:
                    d.git(["rm", "-q", "--cached", "--ignore-unmatch", "--", f], root)
                    if os.path.isfile(os.path.join(root, f)):
                        os.remove(os.path.join(root, f))
        except (OSError, RuntimeError) as e:
            # The branch may now hold the only copy of the change: keep it, and say how to get it back.
            raise SystemExit(f"error: moving the change out of this checkout failed ({e}). It is saved on "
                             f"{t['branch']} ({sha[:10]}): `git checkout {t['branch']} -- <file>` restores a "
                             f"file; delete the branch once you have what you need. Nothing was added to the board.")
        t["submitted"] = sha
        d.note(t, f"submitted by hand: {sha[:10]} ({len(files)} file(s))")
        st.tasks[tid] = t
    print(f"SUBMITTED {tid}: {len(files)} file(s) moved from this checkout to {t['branch']} ({sha[:10]}); "
          f"`git checkout {t['branch']} -- <file>` brings one back")
    a.id = tid
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        d.cmd_start(a, root)
    out = buf.getvalue().strip()
    print(f"{out}\n{tid} stays QUEUED; `dispatcher next` will say START when it can run." if out.startswith("WAIT")
          else out)
