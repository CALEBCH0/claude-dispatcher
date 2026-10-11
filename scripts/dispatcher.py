#!/usr/bin/env python3
"""Dispatcher state CLI. Stdlib only.

Project config:  <repo>/.claude/dispatcher.json   (policy, may be committed)
Runtime state:   <repo>/.claude/runtime/tasks.json (machine-local, gitignored)

All state transitions go through this script so they are atomic and survive
context compaction / session restarts.
"""
import argparse
import datetime as _dt
import json
import os
import re
import subprocess
import sys
import time

STATUSES = [
    "QUEUED",       # waiting for locks / worker slot / dependencies
    "RUNNING",      # worker agent implementing
    "BLOCKED",      # worker needs a resource another task holds
    "REVIEW",       # rebased, waiting on / under fresh-context review
    "READY",        # passed review, in the integration queue
    "INTEGRATING",  # integrate script running (capacity 1)
    "NEEDS_FIX",    # conflict, failed checks, or review asked for changes
    "INTERRUPTED",  # worker died (session ended); branch may hold partial work
    "DONE",
    "CANCELLED",
]
# Statuses that keep exclusive-resource locks. Locks are held until the change
# is merged (DONE) so a queued task always starts from the post-merge state.
HOLDING = {"RUNNING", "BLOCKED", "REVIEW", "READY", "INTEGRATING", "NEEDS_FIX", "INTERRUPTED"}
TERMINAL = {"DONE", "CANCELLED"}


# --------------------------------------------------------------------------- paths / git

def git(args, cwd, check=True):
    r = subprocess.run(["git"] + args, cwd=cwd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed in {cwd}:\n{r.stderr.strip()}")
    return r


WORKER_DIR = "/.claude/worktrees/"  # where Claude Code puts worker checkouts (isolation: worktree)


def current_branch(root):
    return git(["rev-parse", "--abbrev-ref", "HEAD"], root, check=False).stdout.strip()


def is_worker_checkout(top):
    """A dispatcher worker's checkout, as opposed to an orchestrator's (the main checkout or a
    long-lived worktree the user made for another branch)."""
    return WORKER_DIR in top.replace("\\", "/") + "/" or current_branch(top).startswith("dispatch/")


def orchestrator_root(start=None):
    """Root of the checkout this dispatcher runs in. Every checkout of the repo (the main one or a
    long-lived worktree such as `proj-ml` on another branch) is its own dispatcher: own board,
    config, target branch and venv. Worker checkouts are refused."""
    start = start or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    r = git(["rev-parse", "--show-toplevel"], start, check=False)
    if r.returncode != 0:
        raise SystemExit(f"error: {start} is not inside a git repository")
    top = os.path.normpath(r.stdout.strip())
    if is_worker_checkout(top):
        raise SystemExit(f"error: {top} is a dispatcher worker checkout; run from the orchestrator's "
                         "checkout or pass --root")
    return top


def git_common_dir(root):
    return os.path.normpath(git(["rev-parse", "--path-format=absolute", "--git-common-dir"], root).stdout.strip())


def primary_root(root):
    """The repo's original checkout (the one holding the real .git), whichever checkout `root` is."""
    return os.path.dirname(git_common_dir(root))


def worktrees(root):
    """[(path, branch)] for every checkout of this repo; branch is '' when detached."""
    out, cur = [], {}
    for line in git(["worktree", "list", "--porcelain"], root).stdout.splitlines() + [""]:
        if line.strip():
            k, _, v = line.partition(" ")
            cur[k] = v
            continue
        if cur.get("worktree"):
            out.append((os.path.normpath(cur["worktree"]), cur.get("branch", "").replace("refs/heads/", "", 1)))
        cur = {}
    return out


def same_path(a, b):
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def checked_out_elsewhere(root, branch):
    """Path of another checkout that has `branch` checked out (git won't move it from here)."""
    return next((p for p, b in worktrees(root) if b == branch and not same_path(p, root)), None)


def other_dispatchers(root):
    """[(path, branch, active task count)] for the other checkouts that run a dispatcher."""
    out = []
    for p, b in worktrees(root):
        if same_path(p, root) or not os.path.isdir(p) or is_worker_checkout(p):
            continue
        try:
            with open(paths(p)["tasks"], encoding="utf-8") as f:
                tasks = json.load(f)["tasks"].values()
        except (OSError, ValueError, KeyError):
            continue
        out.append((p, b or "(detached)", sum(t["status"] not in TERMINAL for t in tasks)))
    return out


def acquire_lock(path, what):
    """O_EXCL lock file; one older than 60s is from a killed process and is broken."""
    deadline = time.time() + 15
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(path) > 60:
                    os.remove(path)
                    continue
            except FileNotFoundError:
                continue
            if time.time() > deadline:
                raise SystemExit(f"error: {what} is locked by another dispatcher process")
            time.sleep(0.2)


def release_lock(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def next_task_id(root, board_next):
    """Allocate a task number unique across every checkout's board: task branches
    (`dispatch/T031`) live in the repo's shared refs, so two boards must never reuse a number.
    The counter lives in the shared git dir, seeded from all existing boards and task branches."""
    d = os.path.join(git_common_dir(root), "dispatcher")
    os.makedirs(d, exist_ok=True)
    p, lock = os.path.join(d, "next_id"), os.path.join(d, "next_id.lock")
    acquire_lock(lock, "the task id counter")
    try:
        try:
            with open(p, encoding="utf-8") as f:
                n = int(f.read().strip())
        except (OSError, ValueError):
            n = 1
            for wt, _ in worktrees(root):
                try:
                    with open(paths(wt)["tasks"], encoding="utf-8") as f:
                        n = max(n, int(json.load(f)["next_id"]))
                except (OSError, ValueError, KeyError):
                    pass
            for ref in git(["for-each-ref", "--format=%(refname:short)", "refs/heads/dispatch/"], root).stdout.split():
                m = re.match(r"dispatch/T(\d+)$", ref)
                if m:
                    n = max(n, int(m.group(1)) + 1)
        n = max(n, board_next)
        with open(p, "w", encoding="utf-8") as f:
            f.write(str(n + 1))
        return n
    finally:
        release_lock(lock)


def paths(root):
    rt = os.path.join(root, ".claude", "runtime")
    return {
        "config": os.path.join(root, ".claude", "dispatcher.json"),
        "runtime": rt,
        "tasks": os.path.join(rt, "tasks.json"),
        "lock": os.path.join(rt, "tasks.lock"),
        "logs": os.path.join(rt, "logs"),
    }


def now():
    return _dt.datetime.now().isoformat(timespec="seconds")


# --------------------------------------------------------------------------- state

def load_config(root):
    p = paths(root)["config"]
    if not os.path.exists(p):
        raise SystemExit(f"error: no dispatcher config at {p} (run /dispatcher:init)")
    with open(p, encoding="utf-8") as f:
        cfg = json.load(f)
    local = os.path.join(root, ".claude", "dispatcher.local.json")  # gitignored, machine-specific
    inherited = not os.path.exists(local)
    if inherited:  # a new worktree uses the primary checkout's machine settings until it has its own
        local = os.path.join(primary_root(root), ".claude", "dispatcher.local.json")
    if os.path.exists(local):
        with open(local, encoding="utf-8") as f:
            over = json.load(f)
        if inherited:
            over.pop("target_branch", None)  # the target is per checkout, never inherited
        cfg = deep_merge(cfg, over)
    cfg.setdefault("max_workers", 4)
    cfg.setdefault("target_branch", "current")
    cfg.setdefault("commands", {})
    cfg.setdefault("exclusive_resources", {})
    cfg.setdefault("merge_style", "squash")  # squash: one commit per task; commits: keep worker commits
    cfg.setdefault("areas", [])              # allowed commit scopes; empty = any
    if cfg["merge_style"] not in ("squash", "commits"):
        raise SystemExit(f"error: merge_style must be squash or commits, got {cfg['merge_style']!r}")
    doc = cfg.setdefault("documentation", {})
    doc.setdefault("changelog", "CHANGELOG.md")        # null disables changelog folding
    doc.setdefault("fragments_dir", ".changes")
    doc.setdefault("history", ".claude/history.jsonl")  # null disables the history index
    doc.setdefault("design_docs", [])
    doc.setdefault("adr_dir", None)
    doc.setdefault("readme", "README.md")
    doc.setdefault("ideas", None)       # e.g. docs/IDEAS.md
    doc.setdefault("roadmap", None)     # e.g. docs/ROADMAP.md
    doc.setdefault("backlog", None)     # e.g. docs/BACKLOG.md (decided, not yet scheduled)
    # Path patterns that count as documentation. A diff touching only these skips build checks.
    # Root-anchored; `**/` = any folder (see match_path).
    doc.setdefault("docs_paths", ["**/README.md", "**/CLAUDE.md", "CHANGELOG.md", "docs/**",
                                  doc["fragments_dir"] + "/**"])
    return cfg


TASK_TYPES = ["feature", "fix", "refactor", "perf", "decision", "idea", "setup", "roadmap",
              "backlog", "docs", "test", "chore"]
NO_QC_BY_DEFAULT = {"idea", "backlog"}  # user-confirmed notes; review on request with --qc
BACKLOG_ID = re.compile(r"^B\d{3,}$")


def is_doc_path(cfg, path):
    doc = cfg["documentation"]
    pats = list(doc["docs_paths"]) + [p for p in (doc.get("changelog"), doc.get("history")) if p]
    return any(match_path(path, p) for p in pats)
CHANGELOG_CATEGORIES = ["Added", "Changed", "Fixed", "Removed"]


class State:
    """Context manager: lock, load, (mutate), atomically save."""

    def __init__(self, root, write=True):
        self.root, self.write = root, write
        self.p = paths(root)

    def __enter__(self):
        os.makedirs(self.p["runtime"], exist_ok=True)
        if self.write:
            self._lock()
        if os.path.exists(self.p["tasks"]):
            with open(self.p["tasks"], encoding="utf-8") as f:
                self.data = json.load(f)
        else:
            self.data = {"next_id": 1, "tasks": {}}
        return self

    def __exit__(self, exc_type, *_):
        try:
            if self.write and exc_type is None:
                tmp = self.p["tasks"] + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self.data, f, indent=2)
                os.replace(tmp, self.p["tasks"])
        finally:
            if self.write:
                release_lock(self.p["lock"])

    def _lock(self):
        acquire_lock(self.p["lock"], "tasks.json")

    @property
    def tasks(self):
        return self.data["tasks"]

    def get(self, tid):
        tid = tid.upper()
        if tid not in self.tasks:
            raise SystemExit(f"error: unknown task {tid}")
        return self.tasks[tid]


def note(task, text):
    task.setdefault("notes", []).append(f"{now()} {text}")
    task["updated"] = now()


def set_status(task, status, why=None):
    if status not in STATUSES:
        raise SystemExit(f"error: bad status {status}")
    old = task["status"]
    task["status"] = status
    note(task, f"{old} -> {status}" + (f": {why}" if why else ""))


# --------------------------------------------------------------------------- resources

_GLOB_CACHE = {}


def _glob_regex(pattern):
    """Repo-root-anchored glob: `*`/`?` stay within one path segment, `**/` = any folders
    (including none), `**` = anything. A leading `/` is allowed and means the same as none."""
    rx = _GLOB_CACHE.get(pattern)
    if rx is None:
        p, out, i = pattern.replace("\\", "/").lstrip("/"), [], 0
        while i < len(p):
            if p.startswith("**/", i):
                out.append("(?:.*/)?"); i += 3
            elif p.startswith("**", i):
                out.append(".*"); i += 2
            elif p[i] == "*":
                out.append("[^/]*"); i += 1
            elif p[i] == "?":
                out.append("[^/]"); i += 1
            else:
                out.append(re.escape(p[i])); i += 1
        rx = _GLOB_CACHE[pattern] = re.compile("".join(out) + r"\Z")
    return rx


def match_path(path, pattern):
    """Patterns are relative to the repo root: `CLAUDE.md` is only the root file and
    `ml/CLAUDE.md` only that one; write `**/CLAUDE.md` to mean every folder. (No gitignore-style
    "bare name matches anywhere": that made a root-file lock also lock every nested namesake.)"""
    return bool(_glob_regex(pattern).match(path.replace("\\", "/").lstrip("/")))


def lint_patterns(cfg, root):
    """Warn about bare-name patterns (no `/`, no `**/`) that match only the root file while
    same-named tracked files exist in subfolders that nothing else covers. Generic: works for
    any file name, nothing is special-cased."""
    files = git(["ls-files"], root).stdout.splitlines()
    sections = [(f"resource {n}", r.get("paths", [])) for n, r in cfg["exclusive_resources"].items()]
    sections.append(("documentation.docs_paths", cfg["documentation"]["docs_paths"]))
    all_res = [p for _, r in cfg["exclusive_resources"].items() for p in r.get("paths", [])]
    warnings = []
    for where, pats in sections:
        covering = cfg["documentation"]["docs_paths"] if where.startswith("documentation") else all_res
        for pat in pats:
            bare = pat.replace("\\", "/").lstrip("/")
            if "/" in bare:
                continue
            nested = [f for f in files if f.rsplit("/", 1)[-1] != f and match_path(f.rsplit("/", 1)[-1], bare)]
            uncovered = [f for f in nested if not any(match_path(f, p) for p in covering)]
            if uncovered:
                warnings.append(f"{where}: '{pat}' matches only the repo-root file; not covered by any "
                                f"{'docs path' if where.startswith('documentation') else 'resource'}: "
                                f"{', '.join(uncovered[:5])}{' ...' if len(uncovered) > 5 else ''} "
                                f"(use '**/{bare}' for every folder, or add those paths explicitly)")
    return warnings


def cmd_lint(a, root):
    w = lint_patterns(load_config(root), root)
    print("\n".join(f"WARN {x}" for x in w) if w else "OK patterns look consistent")


def resources_for(cfg, files):
    hit = {}
    for name, res in cfg["exclusive_resources"].items():
        for f in files:
            if any(match_path(f, pat) for pat in res.get("paths", [])):
                hit.setdefault(name, []).append(f)
    return hit


def holders(st, resource, exclude=None):
    return [t["id"] for t in st.tasks.values()
            if t["id"] != exclude and t["status"] in HOLDING and resource in t["claims"]]


def capacity(cfg, resource):
    return int(cfg["exclusive_resources"].get(resource, {}).get("capacity", 1))


def blockers(st, cfg, task):
    """Reasons the task cannot start right now (empty list = can start)."""
    why = []
    for dep in task.get("depends_on", []):
        d = st.tasks.get(dep)
        if not d or d["status"] != "DONE":
            why.append(f"depends on {dep} ({d['status'] if d else 'missing'})")
    for res in task["claims"]:
        h = holders(st, res, exclude=task["id"])
        if len(h) >= capacity(cfg, res):
            why.append(f"{res} held by {', '.join(h)}")
    running = [t for t in st.tasks.values() if t["status"] == "RUNNING"]
    if len(running) >= cfg["max_workers"]:
        why.append(f"max_workers ({cfg['max_workers']}) reached")
    return why


def resolve_target(root, cfg):
    tb = cfg["target_branch"]
    if tb == "current":
        tb = current_branch(root)
        if tb == "HEAD":
            raise SystemExit(f"error: {root} is on a detached HEAD; check out a branch first")
    elsewhere = checked_out_elsewhere(root, tb)
    if elsewhere:
        raise SystemExit(f"error: target branch {tb} is checked out in {elsewhere}; tasks for it must "
                         "run from the dispatcher in that checkout")
    return tb


def main_dirty(root):
    return [l for l in git(["status", "--porcelain"], root).stdout.splitlines() if l.strip()]


# --------------------------------------------------------------------------- commands

def cmd_new(a, root):
    cfg = load_config(root)
    claims = [c.strip() for c in (a.claims or "").split(",") if c.strip()]
    unknown = [c for c in claims if c not in cfg["exclusive_resources"]]
    if unknown:
        raise SystemExit(f"error: unknown resources {unknown}; known: {list(cfg['exclusive_resources'])}")
    types = [x.strip() for x in a.type.split(",") if x.strip()]
    bad = [x for x in types if x not in TASK_TYPES]
    if bad:
        raise SystemExit(f"error: unknown type {bad}; known: {TASK_TYPES}")
    areas = [x.strip() for x in (a.areas or "").split(",") if x.strip()]
    off = [x for x in areas if cfg["areas"] and x not in cfg["areas"]]
    if off:
        raise SystemExit(f"error: unknown area {off}; allowed: {cfg['areas']}")
    backlog = (a.backlog or "").strip().upper() or None
    if backlog and not BACKLOG_ID.match(backlog):
        raise SystemExit(f"error: --backlog must look like B007, got {a.backlog!r}")
    with State(root) as st:
        n = next_task_id(root, st.data["next_id"])
        tid = f"T{n:03d}"
        st.data["next_id"] = n + 1
        st.tasks[tid] = {
            "id": tid, "title": a.title or a.desc.splitlines()[0][:80], "desc": a.desc,
            "type": types, "areas": areas,
            "status": "QUEUED", "claims": claims,
            "qc": a.qc or (not a.no_qc and not NO_QC_BY_DEFAULT.intersection(types)), "depends_on": [d.upper() for d in (a.depends or "").split(",") if d],
            "target": None, "base_commit": None, "branch": f"dispatch/{tid}",
            "worktree": None, "agent": None, "reviewer": None, "orig_branch": None,
            "resume": False, "created": now(), "updated": now(), "notes": [],
            "backlog_item": backlog,
        }
        print(f"{tid} created (QUEUED) type={','.join(types)} claims={claims or '-'} "
              f"qc={'yes' if st.tasks[tid]['qc'] else 'no'}")


def cmd_start(a, root):
    cfg = load_config(root)
    with State(root) as st:
        t = st.get(a.id)
        if t["status"] not in ("QUEUED", "INTERRUPTED", "NEEDS_FIX", "BLOCKED"):
            raise SystemExit(f"error: {t['id']} is {t['status']}, cannot start")
        why = blockers(st, cfg, t) if t["status"] == "QUEUED" else []
        if why:
            print(f"WAIT {t['id']}: " + "; ".join(why))
            return
        target = resolve_target(root, cfg)
        for c in cfg["commands"].get("worker_check", []):
            missing = missing_program(cmd_for_os(c, root))
            if missing:
                raise SystemExit(f"error: worker_check program not found: {missing}; create the venv / "
                                 f"install the tool in {root} first (never copy a venv from another checkout)")
        if t["status"] == "QUEUED":
            t["target"] = target
            t["base_commit"] = git(["rev-parse", target], root).stdout.strip()
        set_status(t, "RUNNING")
        branch = current_branch(root)
        print(f"OK {t['id']} RUNNING checkout={root} branch={branch} target={t['target']} "
              f"base={t['base_commit'][:10]}")
        if t["target"] != branch:
            print(f"WARNING: target {t['target']} is not this checkout's branch {branch}; "
                  "confirm with the user that the task belongs there.")
        dirty = main_dirty(root)
        if dirty:
            print(f"WARNING: this checkout has {len(dirty)} uncommitted change(s); "
                  "the worker starts from the last commit and will NOT see them.")


def cmd_brief(a, root):
    cfg = load_config(root)
    with State(root, write=False) as st:
        t = st.get(a.id)
    res = cfg["exclusive_resources"]
    others = {k: v for k, v in res.items() if k not in t["claims"] and v.get("paths")}
    L = [f"# Dispatcher task {t['id']}", "", "## Task", t["desc"], "", "## Setup (do this first)"]
    if t.get("resume"):
        L.append(f"This task already has work on branch `{t['branch']}`. Run:\n"
                 f"    git checkout {t['branch']}\nthen review `git log {t['base_commit'][:10]}..HEAD` "
                 "to see what was already done before continuing.")
    else:
        L.append(f"Put your worktree on the task branch at the correct base commit. Run:\n"
                 f"    git checkout -B {t['branch']} {t['base_commit']}")
    L.append("Report the branch name Claude Code originally created for this worktree as ORIG_BRANCH.")
    L += ["", f"Target branch: `{t['target']}` (never commit to it or touch the orchestrator's checkout `{root}`)",
          "", "## Branch check (ALWAYS, after setup and before editing anything)",
          f"Confirm `git rev-parse --abbrev-ref HEAD` prints `{t['branch']}`. This task merges into "
          f"`{t['target']}`. If the task looks like it belongs on a different branch (it is about code or "
          "folders that don't exist here, or its wording names another branch, worktree or subsystem that "
          "this branch isn't for), do not edit anything: report `STATUS: BLOCKED` with `NEEDS: user` and "
          "your question in NOTES. Never work around it.", "",
          "Paths below are relative to the repo root: `CLAUDE.md` means only the root file, "
          "`ml/CLAUDE.md` only that one, `**/` means any folder.", "",
          "## Exclusive resources you hold"]
    L += [f"- {c}: {', '.join(res[c].get('paths', [])) or res[c].get('note', '(non-file resource)')}"
          for c in t["claims"]] or ["- (none)"]
    L += ["", "## Exclusive resources you do NOT hold (do not modify these paths)"]
    L += [f"- {k}: {', '.join(v['paths'])}" for k, v in others.items()] or ["- (none)"]
    L += ["If the task turns out to need one of these, stop and report `STATUS: BLOCKED` with "
          "`NEEDS: <resource>` instead of editing it.", "", "## Validation budget"]
    wc = cfg["commands"].get("worker_check", [])
    if wc:
        L.append("Run only these checks (plus narrowly targeted tests for code you changed):")
        L += [f"- in `{c.get('cwd', '.')}`: `{bash_form(cmd_for_os(c, root), os.path.join(root, c.get('cwd', '.')))}`"
              for c in wc]
    L.append("Do NOT run full builds, full test suites, lint-all, device/emulator tests, or release builds. "
             "The integrator does that.")
    L += ["", doc_policy(cfg, t)]
    if t.get("notes"):
        fixes = [n for n in t["notes"] if "FIX:" in n]
        if fixes:
            L += ["", "## Fix requests from earlier rounds"] + [f"- {n}" for n in fixes[-5:]]
    print("\n".join(L))


def doc_policy(cfg, t):
    doc, tid = cfg["documentation"], t["id"]
    types = set(t.get("type") or ["feature"])
    design = ", ".join(doc.get("design_docs") or []) or "the design docs"
    adr = (f" and, only if it is a significant hard-to-reverse choice, an ADR in `{doc['adr_dir']}/` "
           "(Context / Decision / Alternatives considered / Consequences; next free number)"
           if doc.get("adr_dir") else "")
    required = []
    if "decision" in types:
        required.append(f"Record the decision in {design}{adr}. Capture the reason and the rejected "
                        "alternatives as given in the task. Change no code.")
    if "idea" in types and doc.get("ideas"):
        required.append(f"Add the idea to `{doc['ideas']}` under a fitting section heading: what to try, why it "
                        "may help, concerns/costs, and the trigger for revisiting it. Change no code. This is not "
                        "a task list: never phrase entries as TODOs.")
    if "setup" in types and doc.get("readme"):
        required.append(f"Update `{doc['readme']}` for the setup/build/workflow change.")
    if "backlog" in types and doc.get("backlog"):
        required.append(f"Add the confirmed entries to `{doc['backlog']}`, one line each: "
                        "`- **B<next free number>** [area] <concrete action> - <why / source, e.g. from T005 review>`. "
                        "Read the file for the highest number ever used (including any noted as removed); numbers are "
                        "never reused. Entries must be concrete and actionable; anything speculative belongs in IDEAS, "
                        "multi-step plans in the roadmap. Change no code.")
    if t.get("backlog_item") and doc.get("backlog"):
        required.append(f"This task implements backlog item {t['backlog_item']}. Do NOT edit `{doc['backlog']}`: the "
                        "integrator removes the entry when this task merges.")
    if "roadmap" in types and doc.get("roadmap"):
        required.append(f"Update `{doc['roadmap']}` (committed plans only; speculative items belong in IDEAS).")
    L = [f"## Documentation and commits (task type: {'/'.join(sorted(types))})",
         "You own the complete task artifact: code AND the docs it makes stale."]
    if required:
        L += ["Required for this task type:"] + [f"- {r}" for r in required]
    L += ["Your judgment (you have seen the actual change; the reviewer will check the call):",
          "- user-meaningful new behaviour, fix, or removal: changelog fragment. Internal-only work: none",
          f"- architecture, data model, API/contract, invariant, or component-interaction change: update {design}",
          "- setup / build / developer-workflow change: README or developer docs",
          f"- durable design decision made while implementing: {design}{adr}",
          "- internal refactor / tiny fix: usually no docs"]
    if doc.get("ideas"):
        L.append("- follow-up work or a promising approach you noticed but did not do: list it under NOTES in your "
                 "report (concrete or speculative, say which); the user decides whether it goes in the backlog or "
                 "IDEAS. Do not edit those files yourself unless required above")
    if doc.get("design_docs"):
        L.append(f"Design docs in this project: {', '.join(doc['design_docs'])}. Editing one that is an exclusive "
                 "resource you do not hold means reporting BLOCKED like any other resource.")
        if any(p.replace("\\", "/").count("/") and p.endswith("CLAUDE.md") for p in doc["design_docs"]):
            L.append("Folder-specific knowledge goes in the nearest nested CLAUDE.md of the folder you changed "
                     "(e.g. ml/CLAUDE.md for ml/ code), not the root CLAUDE.md; the root holds only "
                     "cross-cutting facts and never-do rules.")
    L.append("If you create, move or rename a nested CLAUDE.md, keep its one-line pointer in the root CLAUDE.md "
             "(path + what it covers) in sync; agents that never open files in that folder rely on it. The root "
             "CLAUDE.md is usually an exclusive resource: report BLOCKED if you don't hold it.")
    if doc.get("changelog"):
        L += [f"Changelog: never edit `{doc['changelog']}` directly. Write `{doc['fragments_dir']}/{tid}.md` with one "
              f"line per entry, each `<Category>: <user-facing text>`, Category one of "
              f"{'/'.join(CHANGELOG_CATEGORIES)}. The integrator folds it into the changelog."]
    fmt = (f"Commit messages: `<type>(<area>): <summary>` (type: feat/fix/refactor/perf/test/docs/chore; "
           f"area: {', '.join(t.get('areas') or []) or 'the subsystem you changed'}), imperative, under ~72 chars, "
           f"no task ID in the subject; end each message with a trailer line `Task: {tid}`.")
    if cfg.get("merge_style", "squash") == "squash":
        L += [fmt + " Your commits are combined into ONE commit when the task merges, so commit as often as is "
              "useful and don't split docs into a separate commit."]
    else:
        L += [fmt + " Put docs and the changelog fragment in a separate `docs(<area>): ...` commit."]
    L += [
          "Do not document trivia. Accurate and short beats complete. Docs describe the current truth, "
          "not the history of the discussion."]
    return "\n".join(L)


def bash_form(cmd, cwd):
    """Workers run checks through the Bash tool, which never searches the current directory:
    `gradlew.bat ...` must be `./gradlew.bat ...`."""
    first, sep, rest = cmd.strip().partition(" ")
    if first and not os.path.dirname(first) and os.path.isfile(os.path.join(cwd, first)):
        return f"./{first}{sep}{rest}"
    return cmd


def deep_merge(base, over):
    """Dicts merge recursively; anything else (lists, strings) in `over` replaces `base`."""
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for k, v in over.items():
            out[k] = deep_merge(base.get(k), v) if k in base else v
        return out
    return over


def wsl_path(p):
    r"""C:\Users\x -> /mnt/c/Users/x (WSL's default automount)."""
    drive, rest = os.path.splitdrive(os.path.abspath(p))
    if len(drive) == 2 and drive[1] == ":":
        return f"/mnt/{drive[0].lower()}" + rest.replace("\\", "/")
    return p.replace("\\", "/")


def missing_program(cmd):
    """The command's program when it is an absolute path that doesn't exist (typically a venv not
    created in this checkout yet), else None. Otherwise the shell fails cryptically or a bare
    `python` elsewhere silently runs against system packages. `wsl -e /mnt/c/...` is followed."""
    toks = [t.strip('"') for t in re.findall(r'"[^"]*"|\S+', cmd.strip())]
    if len(toks) >= 3 and toks[0].lower() in ("wsl", "wsl.exe") and toks[1] in ("-e", "--exec"):
        prog = toks[2]
        m = re.match(r"/mnt/([a-zA-Z])(/.*)?$", prog)
        if os.name == "nt":
            if not m:
                return None  # a path inside the WSL filesystem; can't check from Windows
            prog = f"{m.group(1).upper()}:" + (m.group(2) or "/").replace("/", "\\")
    elif toks:
        prog = toks[0]
    else:
        return None
    drive_abs = re.match(r"^[A-Za-z]:[\\/]", prog)
    if not (drive_abs or (os.name != "nt" and prog.startswith("/"))):
        return None
    exts = [""] + (os.environ.get("PATHEXT", ".EXE;.BAT;.CMD").lower().split(";") if os.name == "nt" else [])
    return None if any(os.path.exists(prog + e) for e in exts) else prog


PY_MARKERS = re.compile(r"^(pyproject\.toml|setup\.py|requirements.*\.txt)$")


def venv_hints(root, cfg):
    """One line per folder (root + every configured command's cwd) that has Python dependency
    files but no virtualenv. The orchestrator asks the user; nothing is created automatically."""
    dirs = {"."} | {c.get("cwd", ".") for cs in cfg["commands"].values() for c in cs}
    out = []
    for rel in sorted(dirs):
        d = os.path.normpath(os.path.join(root, rel))
        if not os.path.isdir(d):
            continue
        names = sorted(os.listdir(d))
        marker = next((n for n in names if PY_MARKERS.match(n)), None)
        if marker and not any(os.path.isfile(os.path.join(d, n, "pyvenv.cfg")) for n in names):
            out.append(f"No virtualenv in {d} but {marker} exists. Ask the user whether to create one "
                       "(`uv venv && uv sync` or `uv pip install -r <file>`; else `python -m venv .venv` + pip). "
                       "Never copy a venv from another checkout.")
    return out


PLACEHOLDER = re.compile(r"\$\{(env:)?([A-Za-z_][A-Za-z0-9_]*)\}")


def expand(cmd, root):
    """Resolve machine-specific parts of a configured command at run time, so the committed
    config never hardcodes a user name or clone location."""
    root = os.path.normpath(root)
    values = {"MAIN_ROOT": root, "MAIN_ROOT_POSIX": root.replace("\\", "/"),
              "MAIN_ROOT_WSL": wsl_path(root), "HOME": os.path.expanduser("~")}

    def sub(m):
        if m.group(1):
            v = os.environ.get(m.group(2))
            if v is None:
                raise SystemExit(f"error: command uses ${{env:{m.group(2)}}} but it is not set: {cmd}")
            return v
        # MAIN_ROOT = this orchestrator's checkout (own venv); PRIMARY_ROOT = the repo's original
        # checkout, for untracked things that exist only there (e.g. a local SDK copy).
        if m.group(2).startswith("PRIMARY_ROOT") and "PRIMARY_ROOT" not in values:
            pr = primary_root(root)
            values.update({"PRIMARY_ROOT": pr, "PRIMARY_ROOT_POSIX": pr.replace("\\", "/"),
                           "PRIMARY_ROOT_WSL": wsl_path(pr)})
        if m.group(2) not in values:
            raise SystemExit(f"error: unknown placeholder ${{{m.group(2)}}} in: {cmd} "
                             f"(known: {', '.join(values)}, env:NAME)")
        return values[m.group(2)]
    return PLACEHOLDER.sub(sub, cmd)


COMMIT_TYPE = {"feature": "feat", "fix": "fix", "refactor": "refactor", "perf": "perf", "test": "test",
               "docs": "docs", "idea": "docs", "decision": "docs", "backlog": "docs", "roadmap": "docs",
               "setup": "chore", "chore": "chore"}


def commit_subject(t):
    """`type(area): title` - no task ID; IDs go in trailers."""
    ctype = COMMIT_TYPE.get((t.get("type") or ["feature"])[0], "chore")
    scope = f"({t['areas'][0]})" if t.get("areas") else ""
    title = (t.get("title") or t["desc"].splitlines()[0]).strip().rstrip(".")
    title = re.sub(r"^\s*(feat|fix|refactor|perf|test|docs|chore)(\([^)]*\))?:\s*", "", title)  # no double prefix
    subject = f"{ctype}{scope}: {title}"
    return subject if len(subject) <= 72 else subject[:71].rstrip() + "..."


def commit_trailers(t):
    lines = [f"Task: {t['id']}"]
    if t.get("backlog_item"):
        lines.append(f"Backlog: {t['backlog_item']}")
    return "\n".join(lines)


def cmd_for_os(c, root):
    """The command for this platform (`run_windows` on Windows, else `run`), placeholders resolved.
    `root` is the orchestrator's checkout (where untracked things like its venv live), not a worker's."""
    return expand(c.get("run_windows", c["run"]) if os.name == "nt" else c["run"], root)


def cmd_set(a, root):
    with State(root) as st:
        t = st.get(a.id)
        for kv in a.pairs:
            if "=" not in kv:
                raise SystemExit(f"error: expected key=value, got {kv}")
            k, v = kv.split("=", 1)
            if k == "status":
                set_status(t, v.upper())
            elif k == "note":
                note(t, v)
            elif k == "fix":
                note(t, "FIX: " + v)
            elif k in ("agent", "reviewer", "branch", "worktree", "orig_branch"):
                t[k] = os.path.normpath(v) if k == "worktree" and v else (v or None)
                note(t, f"{k}={v}")
            elif k == "resume":
                t["resume"] = v.lower() in ("1", "true", "yes")
            else:
                raise SystemExit(f"error: cannot set {k}")
        print(f"{t['id']} {t['status']}")


def cmd_claim(a, root):
    cfg = load_config(root)
    with State(root) as st:
        t = st.get(a.id)
        if a.resource not in cfg["exclusive_resources"]:
            raise SystemExit(f"error: unknown resource {a.resource}")
        if a.resource in t["claims"]:
            print(f"OK {t['id']} already holds {a.resource}")
            return
        h = holders(st, a.resource, exclude=t["id"])
        if len(h) >= capacity(cfg, a.resource):
            if t["status"] == "RUNNING":
                set_status(t, "BLOCKED", f"needs {a.resource} (held by {', '.join(h)})")
            t["waiting_for"] = a.resource
            print(f"WAIT {t['id']}: {a.resource} held by {', '.join(h)} -> BLOCKED")
            return
        t["claims"].append(a.resource)
        t.pop("waiting_for", None)
        note(t, f"claimed {a.resource}")
        if t["status"] == "BLOCKED":
            set_status(t, "RUNNING", f"got {a.resource}")
        print(f"OK {t['id']} now holds {a.resource}")


def cmd_rebase(a, root):
    """Rebase a finished worker branch onto the current target (run before review)."""
    with State(root) as st:
        t = st.get(a.id)
        ok, msg = rebase_task(root, t)
        if not ok:
            set_status(t, "NEEDS_FIX", msg)
            note(t, "FIX: " + msg)
        print(("OK " if ok else "CONFLICT ") + f"{t['id']}: {msg}")


def rebase_task(root, t):
    wt = t.get("worktree")
    if not wt or not os.path.isdir(wt):
        return False, "worktree missing"
    dirty = [l for l in git(["status", "--porcelain"], wt).stdout.splitlines() if l.strip()]
    if dirty:
        return False, f"worktree has {len(dirty)} uncommitted change(s); worker must commit everything"
    cur = git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip()
    if cur != t["branch"]:
        return False, f"worktree is on {cur}, expected {t['branch']}"
    r = git(["rebase", t["target"]], wt, check=False)
    if r.returncode != 0:
        files = git(["diff", "--name-only", "--diff-filter=U"], wt, check=False).stdout.split()
        git(["rebase", "--abort"], wt, check=False)
        return False, f"rebase onto {t['target']} conflicts in: {', '.join(files) or '(see git)'}"
    return True, f"rebased onto {t['target']}"


def cmd_resources(a, root):
    cfg = load_config(root)
    for res, files in resources_for(cfg, a.files).items():
        print(f"{res}: {', '.join(files)}")


def undeclared(root, cfg, t, ref):
    files = git(["diff", "--name-only", f"{t['target']}...{ref}"], root).stdout.split()
    return {r: f for r, f in resources_for(cfg, files).items() if r not in t["claims"]}


def cmd_check_diff(a, root):
    cfg = load_config(root)
    with State(root, write=False) as st:
        t = st.get(a.id)
    bad = undeclared(root, cfg, t, t["branch"])
    if bad:
        for r, f in bad.items():
            print(f"UNDECLARED {r}: {', '.join(f)}")
        sys.exit(1)
    print("OK no undeclared exclusive resources")


def remove_worktree(root, wt):
    """git worktree remove, falling back to a long-path-safe delete: Gradle/npm build output
    inside a worktree often exceeds Windows MAX_PATH, which makes git's own removal fail."""
    git(["worktree", "unlock", wt], root, check=False)
    r = git(["worktree", "remove", "--force", wt], root, check=False)
    if r.returncode != 0 and os.path.isdir(wt):
        import shutil
        import stat

        def _chmod_retry(func, path, _exc):
            os.chmod(path, stat.S_IWRITE)
            func(path)
        target = wt
        if os.name == "nt":
            target = "\\\\?\\" + os.path.abspath(wt).replace("/", "\\")
        try:
            shutil.rmtree(target, onexc=_chmod_retry) if sys.version_info >= (3, 12) \
                else shutil.rmtree(target, onerror=_chmod_retry)
        except OSError as e:
            return False, f"{r.stderr.strip()[:120]} / delete failed: {e}"
    git(["worktree", "prune"], root, check=False)
    return not os.path.isdir(wt), ""


def branch_exists(root, b):
    return git(["rev-parse", "--verify", "--quiet", f"refs/heads/{b}"], root, check=False).returncode == 0


def merged(root, branch, target):
    return (branch_exists(root, branch) and branch_exists(root, target)
            and git(["merge-base", "--is-ancestor", branch, target], root, check=False).returncode == 0)


def cmd_reconcile(a, root):
    """Repair state after a restart. Background agents never survive the session that spawned them."""
    fresh_process = a.source in ("startup", "resume")
    out = []
    with State(root) as st:
        for t in st.tasks.values():
            if t["status"] in TERMINAL or t["status"] == "QUEUED":
                continue
            has_commits = (t.get("base_commit") and branch_exists(root, t["branch"]) and
                           git(["rev-list", "--count", f"{t['base_commit']}..{t['branch']}"], root,
                               check=False).stdout.strip() not in ("", "0"))
            if t["status"] in ("READY", "INTEGRATING", "REVIEW") and t.get("target") and \
                    has_commits and merged(root, t["branch"], t["target"]):
                set_status(t, "DONE", "branch already merged into target")
                out.append(f"{t['id']}: already merged -> DONE")
                continue
            if fresh_process:
                if t["status"] == "RUNNING":
                    set_status(t, "INTERRUPTED", "session ended while worker was running")
                    t["agent"] = None
                elif t["status"] == "INTEGRATING":
                    set_status(t, "READY", "integrate script died with the session")
                elif t["status"] == "REVIEW" and t.get("reviewer"):
                    t["reviewer"] = None
                    note(t, "reviewer lost with the session; needs a new review")
                elif t["status"] in ("BLOCKED", "NEEDS_FIX"):
                    t["agent"] = None
            wt = t.get("worktree")
            if wt and not os.path.isdir(wt):
                note(t, "worktree missing on disk")
                t["worktree"] = None
            out.append(f"{t['id']}: {t['status']}"
                       f" worktree={'yes' if t.get('worktree') else 'no'}"
                       f" commits={'yes' if has_commits else 'no'}")
    print("\n".join(out) if out else "nothing to reconcile")


def cmd_salvage(a, root):
    """Commit any WIP in a dead worker's worktree and remove the worktree, keeping the branch,
    so a fresh worker can `git checkout` the branch in its own worktree."""
    with State(root) as st:
        t = st.get(a.id)
        wt = t.get("worktree")
        if wt and os.path.isdir(wt):
            cur = git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip()
            if cur != t["branch"]:
                raise SystemExit(f"error: worktree is on {cur}, not {t['branch']}; fix manually")
            if main_dirty(wt):
                git(["add", "-A"], wt)
                git(["commit", "-m", f"WIP {t['id']} (salvaged by dispatcher)"], wt)
                note(t, "salvaged uncommitted WIP into a commit")
            ok, err = remove_worktree(root, wt)
            if not ok:
                raise SystemExit(f"error: could not remove worktree {wt}: {err}")
            t["worktree"] = None
        if not branch_exists(root, t["branch"]):
            t["resume"] = False
            print(f"{t['id']}: no branch; a new worker will start from scratch")
        else:
            t["resume"] = True
            print(f"{t['id']}: branch {t['branch']} kept; next worker resumes it")
        t["agent"] = None


def cmd_next(a, root):
    cfg = load_config(root)
    with State(root, write=False) as st:
        ts = sorted(st.tasks.values(), key=lambda t: t["id"])
        integrating = [t for t in ts if t["status"] == "INTEGRATING"]
        lines = []
        for t in ts:
            s = t["status"]
            if s == "QUEUED":
                why = blockers(st, cfg, t)
                lines.append(f"START {t['id']}" if not why else f"wait  {t['id']}: {'; '.join(why)}")
            elif s == "BLOCKED" and t.get("waiting_for"):
                h = holders(st, t["waiting_for"], exclude=t["id"])
                if len(h) < capacity(cfg, t["waiting_for"]):
                    lines.append(f"CLAIM {t['id']} {t['waiting_for']} (now free; then resume worker)")
            elif s == "REVIEW" and not t.get("reviewer"):
                lines.append(f"REVIEW {t['id']} (spawn reviewer)")
            elif s == "READY" and not integrating:
                lines.append(f"INTEGRATE {t['id']}")
                integrating = [t]  # only one at a time
            elif s in ("NEEDS_FIX", "INTERRUPTED") and not t.get("agent"):
                lines.append(f"RESUME {t['id']} ({s}; salvage if a worktree remains, then new worker)")
    print("\n".join(lines) if lines else "nothing to do")


def cmd_status(a, root):
    cfg = load_config(root)
    with State(root, write=False) as st:
        ts = sorted(st.tasks.values(), key=lambda t: t["id"])
    if a.json:
        print(json.dumps(ts, indent=2))
        return
    try:
        target = resolve_target(root, cfg)
    except SystemExit as e:
        target = f"? ({e})"
    print(f"checkout: {root} (branch {current_branch(root)}; tasks merge into {target})")
    others = other_dispatchers(root)
    if others:
        print("other dispatchers (separate boards; not yours to start, cancel or duplicate): "
              + "; ".join(f"{p} ({b}, {n} active)" for p, b, n in others))
    active = [t for t in ts if t["status"] not in TERMINAL or a.all]
    if not active:
        print("no active tasks")
    for t in active:
        extra = f" waiting_for={t['waiting_for']}" if t.get("waiting_for") else ""
        last = t["notes"][-1].split(" ", 1)[1] if t.get("notes") else ""
        print(f"{t['id']} {t['status']:<11} [{','.join(t['claims']) or '-'}]{extra} {t['desc'][:70]}")
        if last:
            print(f"      last: {last[:110]}")
    held = {r: holders(st, r) for r in cfg["exclusive_resources"]}
    print("locks: " + (", ".join(f"{r}={'/'.join(h)}" for r, h in held.items() if h) or "none"))
    print("resources: " + ", ".join(cfg["exclusive_resources"]))
    if cfg["areas"]:
        print("areas: " + ", ".join(cfg["areas"]))


def cmd_cleanup(a, root):
    with State(root) as st:
        for t in st.tasks.values():
            if t["status"] not in TERMINAL:
                continue
            wt = t.get("worktree")
            if wt and os.path.isdir(wt):
                ok, err = remove_worktree(root, wt)
                print(f"{t['id']}: remove worktree {'ok' if ok else 'FAILED ' + err}")
                if ok:
                    t["worktree"] = None
            elif wt:
                t["worktree"] = None
            for b in (t["branch"], t.get("orig_branch")):
                if b and branch_exists(root, b) and (t["status"] == "CANCELLED" or merged(root, b, t["target"])):
                    git(["branch", "-D", b], root, check=False)
    git(["worktree", "prune"], root, check=False)
    print("cleanup done")


def cmd_dispatch(a, root):
    """new + start + brief in one call (one orchestrator round-trip instead of three).
    Prints `WAIT ...` if the task was queued, else `OK ...` followed by the worker brief."""
    import contextlib
    import io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        cmd_new(a, root)
    tid = buf.getvalue().split()[0]
    a.id = tid
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        cmd_start(a, root)
    out = buf.getvalue().strip()
    if out.startswith("WAIT"):
        print(f"{out}\n{tid} stays QUEUED; `dispatcher next` will say START when it can run.")
        return
    print(out)
    print("=" * 20 + " BRIEF (pass verbatim to dispatcher:worker) " + "=" * 20)
    cmd_brief(a, root)


def cmd_selftest(a, root):
    """Run worker_check (and integration_check unless --quick) in this checkout, the same
    way the integrator runs them. For init and for diagnosing a broken build environment."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import integrate
    cfg = load_config(root)
    for w in lint_patterns(cfg, root):
        print(f"WARN {w}")
    for h in venv_hints(root, cfg):
        print(f"WARN {h}")
    kinds = ["worker_check"] + ([] if a.quick else ["integration_check"])
    ok_all = True
    for kind in kinds:
        checks = cfg["commands"].get(kind, [])
        print(f"--- {kind}: {len(checks)} command(s)")
        for c in checks:
            print(f"    workers run: {bash_form(cmd_for_os(c, root), os.path.join(root, c.get('cwd', '.')))}"
                  if kind == "worker_check" else f"    integrator runs: {cmd_for_os(c, root)}")
        ok, msg = integrate.run_checks(root, checks, os.path.join(paths(root)["logs"], f"selftest-{kind}.log"), root)
        print(("PASS " if ok else "FAIL ") + msg)
        ok_all &= ok
    dirty = main_dirty(root)
    if dirty:
        print(f"note: this checkout has {len(dirty)} uncommitted change(s); results reflect them, "
              "but workers will start from the last commit")
    sys.exit(0 if ok_all else 1)


def cmd_integrate(a, root):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import integrate
    sys.exit(integrate.run(root, a.id.upper()))


def main():
    for s in (sys.stdout, sys.stderr):  # Windows consoles default to cp1252; task text has any unicode
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(prog="dispatcher")
    ap.add_argument("--root", help="orchestrator checkout (default: the checkout of $CLAUDE_PROJECT_DIR or cwd)")
    sp = ap.add_subparsers(dest="cmd", required=True)

    for name in ("new", "dispatch"):
        p = sp.add_parser(name); p.add_argument("desc"); p.add_argument("--claims")
        p.add_argument("--no-qc", action="store_true"); p.add_argument("--depends")
        p.add_argument("--qc", action="store_true", help="force review even for types that skip it by default")
        p.add_argument("--type", default="feature", help=",".join(TASK_TYPES))
        p.add_argument("--areas", help="comma-separated areas, e.g. notifications,database")
        p.add_argument("--title", help="short title for history/commits (default: first line of desc)")
        p.add_argument("--backlog", help="backlog entry this task implements, e.g. B007 (removed at merge)")
    for name in ("start", "brief", "rebase", "check-diff", "salvage", "integrate"):
        sp.add_parser(name).add_argument("id")
    p = sp.add_parser("set"); p.add_argument("id"); p.add_argument("pairs", nargs="+")
    p = sp.add_parser("claim"); p.add_argument("id"); p.add_argument("resource")
    p = sp.add_parser("resources"); p.add_argument("files", nargs="+")
    p = sp.add_parser("reconcile"); p.add_argument("--source", default="manual",
                                                    choices=["startup", "resume", "manual"])
    sp.add_parser("next")
    p = sp.add_parser("status"); p.add_argument("--json", action="store_true"); p.add_argument("--all", action="store_true")
    sp.add_parser("cleanup")
    sp.add_parser("lint")
    p = sp.add_parser("selftest"); p.add_argument("--quick", action="store_true", help="worker_check only")

    a = ap.parse_args()
    root = os.path.normpath(a.root) if a.root else orchestrator_root()
    handler = globals()["cmd_" + a.cmd.replace("-", "_")]
    try:
        handler(a, root)
    except RuntimeError as e:
        raise SystemExit(f"error: {e}")


if __name__ == "__main__":
    main()
