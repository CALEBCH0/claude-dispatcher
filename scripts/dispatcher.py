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
from collections import Counter

import changelog
import rules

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
# A dependency in these has finished its work (rebased, all commits on its branch) but isn't merged
# yet: a task that depends on it can start on top of its branch (stack_on).
STACKABLE = {"REVIEW", "READY"}


# --------------------------------------------------------------------------- paths / git

def git(args, cwd, check=True, env=None):
    r = subprocess.run(["git"] + args, cwd=cwd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", env={**os.environ, **env} if env else None)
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
    """Equal after normalizing; realpath also expands `~`-style 8.3 short names on Windows."""
    def norm(p):
        p = os.path.expanduser(p)
        return os.path.normcase(os.path.realpath(p) if os.path.exists(p) else os.path.normpath(p))
    return norm(a) == norm(b)


def checked_out_elsewhere(root, branch):
    """Path of another checkout that has `branch` checked out (git won't move it from here)."""
    return next((p for p, b in worktrees(root) if b == branch and not same_path(p, root)), None)


def other_dispatchers(root):
    """[(path, branch, active task count, ["T040 title", ...])] for the other checkouts that run a
    dispatcher. Read-only: boards are replaced atomically, so reading one mid-write is safe."""
    out = []
    for p, b in worktrees(root):
        if same_path(p, root) or not os.path.isdir(p) or is_worker_checkout(p):
            continue
        try:
            with open(paths(p)["tasks"], encoding="utf-8") as f:
                tasks = json.load(f)["tasks"].values()
        except (OSError, ValueError, KeyError):
            continue
        active = sorted((t for t in tasks if t["status"] not in TERMINAL), key=lambda t: t["id"])
        titles = [f"{t['id']} {(t.get('title') or t['desc'])[:50]}" for t in active]
        out.append((p, b or "(detached)", len(active), titles))
    return out


def other_checkouts(root):
    """[(path, branch)] of this repo's checkouts other than this one and worker checkouts."""
    return [(p, b) for p, b in worktrees(root)
            if not same_path(p, root) and not is_worker_checkout(p) and os.path.isdir(p)]


def shared_dir(root):
    """`.git/dispatcher/`: shared by every checkout of the repo, outside every branch."""
    d = os.path.join(git_common_dir(root), "dispatcher")
    os.makedirs(d, exist_ok=True)
    return d


class Shared:
    """Lock + load + atomic save of one JSON file in shared_dir (mail, peers, sessions)."""

    def __init__(self, root, name, default):
        self.p = os.path.join(shared_dir(root), name)
        self.lock, self.default = self.p + ".lock", default

    def __enter__(self):
        acquire_lock(self.lock, os.path.basename(self.p))
        try:
            with open(self.p, encoding="utf-8") as f:
                self.data = json.load(f)
        except (OSError, ValueError):
            self.data = self.default
        return self

    def __exit__(self, exc_type, *_):
        try:
            if exc_type is None:
                tmp = self.p + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self.data, f, indent=1)
                os.replace(tmp, self.p)
        finally:
            release_lock(self.lock)


def read_shared(root, name, default):
    try:
        with open(os.path.join(shared_dir(root), name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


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
    d = shared_dir(root)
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
        "briefs": os.path.join(rt, "briefs"),
        "disabled": os.path.join(rt, "disabled"),
    }


def is_enabled(root):
    """Dispatcher mode is on unless `dispatcher disable` left its marker in this checkout's runtime."""
    return not os.path.exists(paths(root)["disabled"])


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
    cfg.setdefault("compact_after", 10)      # merged tasks before an idle board suggests /compact; 0 = never
    cfg.setdefault("integration", "auto")    # confirm: READY tasks wait for `dispatcher approve`
    # A `--depends` task starts on its dependency's branch once that worker is done, instead of
    # waiting for the merge (stack_on). false: it waits for the merge.
    cfg.setdefault("stacking", True)
    if cfg["integration"] not in ("auto", "confirm"):
        raise SystemExit(f"error: integration must be auto or confirm, got {cfg['integration']!r}")
    if cfg.get("tdd") is False:              # test-first; absent/null/false = off
        cfg["tdd"] = None
    if cfg.get("tdd") is not None and not isinstance(cfg["tdd"], dict):
        raise SystemExit(f"error: tdd must be an object like {{\"types\": [\"fix\"]}}, false or null, got {cfg['tdd']!r}")
    if cfg.get("tdd") is not None:
        cfg["tdd"].setdefault("types", ["fix"])
        cfg["tdd"].setdefault("test_paths", TEST_PATHS)
    # Subagent models (null = inherit the session's model). The orchestrator is the user's session.
    m = cfg.setdefault("models", {})
    m.setdefault("worker", "sonnet")
    m.setdefault("worker_by_type", {"idea": "haiku", "backlog": "haiku"})
    m.setdefault("reviewer", "sonnet")
    m.setdefault("hard", "opus")
    m.setdefault("escalate_after", 2)        # failed rounds before a task moves to the hard model; 0 = never
    for k, v in [(k, m[k]) for k in ("worker", "reviewer", "hard")] + list(m["worker_by_type"].items()):
        if v not in MODELS:
            raise SystemExit(f"error: models.{k} must be one of {sorted(x for x in MODELS if x)} or null, got {v!r}")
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
    doc.setdefault("rules", [])         # co-change rules: when X changes, Y must change too (rules.py)
    errs = rules.validate_rules(doc["rules"])
    if errs:
        raise SystemExit("error: " + "; ".join(errs))
    ver = cfg.get("versioning")              # absent/null = no releases; `dispatcher release` cuts one
    if ver is not None and not isinstance(ver, dict):
        raise SystemExit(f"error: versioning must be an object like {{\"scheme\": \"semver\"}} or null, got {ver!r}")
    if ver is not None:
        ver.setdefault("scheme", "semver")
        ver.setdefault("files", [])          # files whose `version = "..."` line is bumped too
        ver.setdefault("tag", False)         # also create git tag v<version>
        if ver["scheme"] not in changelog.SCHEMES:
            raise SystemExit(f"error: versioning.scheme must be one of {changelog.SCHEMES}, got {ver['scheme']!r}")
    return cfg


TASK_TYPES = ["feature", "fix", "refactor", "perf", "decision", "idea", "setup", "roadmap",
              "backlog", "docs", "test", "chore"]
NO_QC_BY_DEFAULT = {"idea", "backlog"}  # user-confirmed notes; review on request with --qc
MODELS = {"sonnet", "opus", "haiku", "fable", None}  # the Agent tool's `model` values; None = inherit
ACTIVE = {"RUNNING", "BLOCKED", "REVIEW", "READY", "INTEGRATING"}  # agents or the integrator at work
BACKLOG_ID = re.compile(r"^B\d{3,}$")
TEST_PATHS = ["tests/**", "test/**", "**/test_*.*", "**/*_test.*", "**/*.test.*", "**/*.spec.*"]
NOTES_FILE = os.path.join(".claude", "dispatcher.md")  # project notes for the dispatcher, outside CLAUDE.md


def is_doc_path(cfg, path):
    doc = cfg["documentation"]
    pats = list(doc["docs_paths"]) + [p for p in (doc.get("changelog"), doc.get("history")) if p]
    return any(match_path(path, p) for p in pats)
CHANGELOG_CATEGORIES = changelog.CATEGORIES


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


def undo_integration(task):
    """Put a task's worktree back to the branch tip the integrator recorded right after its rebase
    (`integrate_tip`). Undoes whatever a stopped integration left: its changelog commit (which the
    next attempt would refuse as a worker edit of CHANGELOG.md), a half-written changelog, a
    detached test-first checkout, or a squash that moved the branch. Returns a note or None."""
    tip, wt, branch = task.pop("integrate_tip", None), task.get("worktree"), task.get("branch")
    if not tip or not wt or not os.path.isdir(wt):
        return None
    if git(["rev-parse", "HEAD"], wt, check=False).stdout.strip() == tip and \
            not git(["status", "--porcelain"], wt, check=False).stdout.strip():
        return None
    # The worktree was clean at `tip` (rebase_task checks that), so every change since came from
    # the integrator or its check run. Ignored build output stays.
    git(["rebase", "--abort"], wt, check=False)
    r = git(["checkout", "-q", "-f", "-B", branch, tip], wt, check=False)
    if r.returncode != 0:
        return (f"could not undo the stopped integration ({(r.stderr or r.stdout).strip()[:200]}); "
                f"run `git checkout -f -B {branch} {tip}` in {wt}")
    git(["clean", "-fdq"], wt, check=False)
    return f"undid the stopped integration: worktree reset to {tip[:10]}"


def set_status(task, status, why=None):
    if status not in STATUSES:
        raise SystemExit(f"error: bad status {status}")
    old = task["status"]
    if old == "INTEGRATING" and status != "DONE":
        undone = undo_integration(task)
        if undone:
            note(task, undone)
    elif status == "DONE":
        task.pop("integrate_tip", None)
    task["status"] = status
    if status not in ("READY", "INTEGRATING", "DONE"):
        task["approved"] = False  # changed work needs a new approval
    note(task, f"{old} -> {status}" + (f": {why}" if why else ""))


# --------------------------------------------------------------------------- resources

match_path = rules.match_path  # shared with the commit-msg hook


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


def live_stub_contracts(st, tid):
    """Stub contracts `tid` calls whose implementer hasn't merged. Once it has, the real code is on
    the target and callers start from there, without stubs."""
    return [c for c in contracts_of(st, tid, "caller")
            if c.get("stubs") and st.tasks.get(c["implementer"], {}).get("status") != "DONE"]


def stub_waits(st, task):
    """Why a caller of stub contracts can't start yet: no stubs for the contract's current version,
    or stubs older than a `--depends` task's merge (starting there would hide that work)."""
    why = []
    for c in live_stub_contracts(st, task["id"]):
        if not c.get("stub_commit") or c.get("stub_version", 1) != c["version"]:
            why.append(f"waiting for {c['id']} v{c['version']} stubs from {c['implementer']}")
            continue
        for dep in task.get("depends_on") or []:
            mc = st.tasks.get(dep, {}).get("merged_commit")
            if mc and not is_ancestor(st.root, mc, c["stub_commit"]):
                why.append(f"{c['id']} stubs predate {dep}'s merge; waits for {c['implementer']} to merge, "
                           "then starts from the target")
    if not why:
        _, reason = stub_line(st, task)
        if reason:
            why.append(reason)
    return why


def stub_line(st, t):
    """(the stub commit a caller starts from, why it can't). The newest of its live stub contracts'
    commits must contain all the others; after a chain member republished its stubs and the next
    one hasn't yet, it doesn't."""
    shas = sorted({c["stub_commit"] for c in live_stub_contracts(st, t["id"]) if c.get("stub_commit")})
    for s in shas:
        if all(is_ancestor(st.root, o, s) for o in shas):
            return s, None
    if not shas:
        return None, None
    return None, (f"stubs of {', '.join(c['id'] for c in live_stub_contracts(st, t['id']))} are not in one line "
                  "yet; waits until the implementer in the middle of the chain reports its moved stubs")


def stub_chain(st, tid, seen=None):
    """Implementers whose stub commits a task's start commit contains (it starts from the newest)."""
    seen = set() if seen is None else seen
    for c in contracts_of(st, tid, "caller"):
        if c.get("stubs") and c["implementer"] not in seen:
            seen.add(c["implementer"])
            stub_chain(st, c["implementer"], seen)
    return seen


def foreign_base(cwd, t, ref):
    """The other task's commit the branch really sits on: a stub commit, or the tip of the
    dependency's branch it was stacked on; for either, the one it was asked to move to if it has
    moved, else the one it started from. The task's own commits are the ones after it. None once
    rebased away."""
    for cand in (t.get("stub_target"), t.get("stub_base"), t.get("stack_target"), t.get("stack_base")):
        if cand and is_ancestor(cwd, cand, ref):
            return cand
    return None


def foreign_what(t, sha):
    """How messages name the commit `foreign_base` returned."""
    if sha and sha in (t.get("stack_base"), t.get("stack_target")):
        return f"{t.get('stack_on')}'s branch at {sha[:10]}"
    return f"stub commit {sha[:10]}"


def stack_on(st, cfg, task):
    """(the unmerged `--depends` task that `task` can start on top of, or None; why it can't start
    yet). Once a dependency's worker is done (REVIEW or READY), its whole change is on its branch.
    The task then starts from that branch's tip instead of waiting for the merge, and merges after
    it. Only one dependency can be built on: the others must have merged. Off with
    `"stacking": false`, and for callers of stub contracts (a branch sits on one foreign commit)."""
    deps = task.get("depends_on") or []
    open_ = [x for x in deps if (st.tasks.get(x) or {}).get("status") != "DONE"]
    if not open_:
        return None, []
    can = cfg["stacking"] and len(open_) == 1 and not live_stub_contracts(st, task["id"])
    d = st.tasks.get(open_[0]) or {}
    if can and d.get("status") in STACKABLE and branch_exists(st.root, d["branch"]):
        # Its branch must contain the other dependencies' merges: one made before them would hide
        # that work from this task. It then waits for the merge and starts from the target.
        merged_at = {x: (st.tasks.get(x) or {}).get("merged_commit") for x in deps if x != d["id"]}
        stale = [x for x, mc in merged_at.items() if mc and not is_ancestor(st.root, mc, d["branch"])]
        if not stale:
            return open_[0], []
        return None, [f"depends on {d['id']} ({d['status']}; its branch predates {', '.join(stale)}'s merge, "
                      "so this starts once it merges)"]
    why = []
    for x in open_:
        s = (st.tasks.get(x) or {}).get("status", "missing")
        later = "; starts on its branch once its worker is done" if can and s in (
            "QUEUED", "RUNNING", "BLOCKED", "NEEDS_FIX", "INTERRUPTED") else ""
        why.append(f"depends on {x} ({s}{later})")
    return None, why


def merge_after(st, tid):
    """Tasks `tid` merges after: its `--after` links plus the implementer of every contract it
    calls. A contract keeps that order by itself, so editing `after=` can't drop it; only
    `contract detach` can."""
    t = st.tasks.get(tid) or {}
    out = list(t.get("after") or [])
    for c in contracts_of(st, tid, "caller"):
        if c["implementer"] not in out:
            out.append(c["implementer"])
    return out


def prereqs(st, tid):
    """Unmerged tasks that must merge before `tid`: its `--after` and `--depends` links, followed
    transitively."""
    seen, todo = set(), merge_after(st, tid) + list(st.tasks.get(tid, {}).get("depends_on") or [])
    while todo:
        x = todo.pop()
        u = st.tasks.get(x)
        if x in seen or not u or u["status"] in TERMINAL:
            continue
        seen.add(x)
        todo += merge_after(st, x) + (u.get("depends_on") or [])
    seen.discard(tid)
    return sorted(seen)


def lock_conflict(st, cfg, task, res):
    """Why `task` can't take `res` now, or None. Besides the normal capacity rule, a task never takes
    a lock that one of its unmerged prerequisites still needs (claimed or waiting for it, not yet
    holding it) when that would leave the prerequisite no room: the task can't merge before that
    prerequisite, so holding the lock while it waits would deadlock both."""
    h = holders(st, res, exclude=task["id"])
    cap = capacity(cfg, res)
    if len(h) >= cap:
        return f"{res} held by {', '.join(h)}"
    need = [x for x in prereqs(st, task["id"])
            if (res in st.tasks[x]["claims"] and st.tasks[x]["status"] not in HOLDING)
            or st.tasks[x].get("waiting_for") == res]
    if need and len(h) + 1 + len(need) > cap:
        return f"{res} reserved for {', '.join(need)} (merges first)"
    return None


def lock_deadlock(st, cfg, task, res):
    """Holders of `res` that can only merge after `task` (it is one of their prerequisites), when
    they alone fill the lock: `task` would wait for them forever. Empty = no deadlock."""
    later = [x for x in holders(st, res, exclude=task["id"]) if task["id"] in prereqs(st, x)]
    return later if len(later) >= capacity(cfg, res) else []


def deadlock_line(st, cfg, task, res, how):
    later = lock_deadlock(st, cfg, task, res)
    if not later:
        return None
    return (f"ASK-USER {task['id']}: needs {res}, held by {', '.join(later)}, which can only merge after "
            f"{task['id']}, so neither can finish. Ask the user: let {task['id']} take it anyway "
            f"(`{how}`), or cancel {', '.join(later)}")


def blockers(st, cfg, task, force_locks=False):
    """Reasons the task cannot start right now (empty list = can start). `force_locks`: the user
    agreed to break a lock deadlock; lock rules are skipped."""
    why = list(stack_on(st, cfg, task)[1])
    why += stub_waits(st, task)
    for res in [] if force_locks else task["claims"]:
        c = lock_conflict(st, cfg, task, res)
        if c:
            why.append(c)
    running = [t for t in st.tasks.values() if t["status"] == "RUNNING"]
    if len(running) >= cfg["max_workers"]:
        why.append(f"max_workers ({cfg['max_workers']}) reached")
    return why


def after_pending(st, task):
    """Tasks it merges after that aren't merged yet: `--after` links, contract implementers, and a
    `--depends` task it was stacked on (other dependencies merged before it started)."""
    out, links = [], merge_after(st, task["id"])
    links += [x for x in task.get("depends_on") or [] if x not in links]
    for x in links:
        d = st.tasks.get(x)
        if not d or d["status"] != "DONE":
            out.append(f"{x} ({d['status'] if d else 'missing'})")
    return out


def contracts_of(st, tid, role=None):
    """Contracts this task implements (role 'implementer'), calls ('caller'), or either (None)."""
    out = []
    for c in sorted((st.data.get("contracts") or {}).values(), key=lambda c: int(c["id"][1:])):
        if role in (None, "implementer") and c["implementer"] == tid:
            out.append(c)
        elif role in (None, "caller") and tid in c["callers"]:
            out.append(c)
    return out


def is_ancestor(cwd, a, b):
    return git(["merge-base", "--is-ancestor", a, b], cwd, check=False).returncode == 0


def range_base(root, t, ref=None):
    """Where the task's own commits start: normally the target; for a task started from another
    task's stub commit or stacked on its branch, that commit (until the integrator rebases it away)."""
    ref = ref or t["branch"]
    start = t.get("stub_base") or t.get("stack_base")
    if start and not branch_exists(root, ref):  # no branch yet: it starts there
        return start
    return foreign_base(root, t, ref) or t["target"]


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

def task_fields(cfg, a):
    """Validated (claims, types, areas, backlog id) from a command's --claims/--type/--areas/--backlog."""
    claims = [c.strip() for c in (getattr(a, "claims", None) or "").split(",") if c.strip()]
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
    return claims, types, areas, backlog


def new_task(tid, desc, title, types, areas, claims, backlog=None, **extra):
    t = {
        "id": tid, "title": title or desc.splitlines()[0][:80], "desc": desc,
        "type": types, "areas": areas,
        "status": "QUEUED", "claims": claims,
        "qc": not NO_QC_BY_DEFAULT.intersection(types), "depends_on": [], "after": [],
        "target": None, "base_commit": None, "branch": f"dispatch/{tid}",
        "worktree": None, "agent": None, "reviewer": None, "orig_branch": None,
        "resume": False, "created": now(), "updated": now(), "notes": [],
        "backlog_item": backlog, "hard": False, "fail_rounds": 0, "tdd": False, "approved": False,
        "origin": "dispatch",
    }
    t.update(extra)
    return t


def cmd_new(a, root):
    cfg = load_config(root)
    claims, types, areas, backlog = task_fields(cfg, a)
    if a.tdd and not cfg.get("tdd"):
        raise SystemExit("error: --tdd: tdd is not configured (add a `tdd` section to dispatcher.json; "
                         "/dispatcher:init offers it)")
    tdd = bool(cfg.get("tdd")) and not a.no_tdd and (a.tdd or bool(set(types) & set(cfg["tdd"]["types"])))
    deps = [x.strip().upper() for x in (a.depends or "").split(",") if x.strip()]
    after = [x.strip().upper() for x in (getattr(a, "after", None) or "").split(",") if x.strip()]
    with State(root) as st:
        check_depends(st, None, deps, after)
        n = next_task_id(root, st.data["next_id"])
        tid = f"T{n:03d}"
        st.data["next_id"] = n + 1
        st.tasks[tid] = new_task(tid, a.desc, a.title, types, areas, claims, backlog, depends_on=deps, after=after,
                                 qc=a.qc or (not a.no_qc and not NO_QC_BY_DEFAULT.intersection(types)),
                                 hard=bool(a.hard), tdd=tdd)
        print(f"{tid} created (QUEUED) type={','.join(types)} claims={claims or '-'} "
              f"qc={'yes' if st.tasks[tid]['qc'] else 'no'}{' tdd=yes' if tdd else ''} "
              f"model={model_name(worker_model(cfg, st.tasks[tid]))}" + (f" after={','.join(after)}" if after else ""))
        for x in after:
            shared = sorted(set(claims) & set(st.tasks[x]["claims"]))
            if shared:
                print(f"WARNING: {tid} and {x} both claim {', '.join(shared)}, so {tid} cannot start before {x} "
                      f"merges and --after gains nothing; use --depends {x}")


def check_depends(st, tid, deps, after=(), check=("depends", "after")):
    """`--depends` and `--after` targets must be tasks on this board that can still finish, and the
    two kinds of link together must not loop back (an `--after` loop would wait at READY forever).
    `check`: the lists being set; an unchanged list may still name a cancelled task (the user is
    removing those one list at a time)."""
    for flag, ids in (("--depends", deps if "depends" in check else ()), ("--after", after if "after" in check else ())):
        for dep in ids:
            d = st.tasks.get(dep)
            if dep == tid:
                raise SystemExit(f"error: {flag} {dep}: a task cannot depend on itself")
            if not d:
                raise SystemExit(f"error: {flag} {dep}: no such task on this board")
            if d["status"] == "CANCELLED":
                raise SystemExit(f"error: {flag} {dep}: that task was cancelled")
    seen, todo = set(), list(deps) + list(after)
    while tid and todo:
        x = todo.pop()
        if x == tid:
            links = ",".join(list(deps) + list(after))
            raise SystemExit(f"error: depends/after={links} would create a cycle through {tid}")
        if x not in seen:
            seen.add(x)
            todo += st.tasks.get(x, {}).get("depends_on", []) + merge_after(st, x)


def worker_model(cfg, t):
    """`hard` for hard/escalated tasks; a light model only when EVERY type of the task maps to one
    (a `feature,backlog` task is a feature); else the default worker model."""
    m = cfg["models"]
    if t.get("hard"):
        return m["hard"]
    light = [m["worker_by_type"][x] for x in t.get("type") or [] if x in m["worker_by_type"]]
    if light and len(light) == len(t.get("type") or []):
        return light[0]
    return m["worker"]


def reviewer_model(cfg, t):
    return cfg["models"]["hard"] if t.get("hard") else cfg["models"]["reviewer"]


def model_name(m):
    return m or "inherit"


def cli_path():
    return os.path.abspath(__file__).replace("\\", "/")


def write_brief(root, cfg, t, st=None):
    """Save the brief where the worker/reviewer read it, so it never passes through the
    orchestrator's context. Rewritten on every spawn (fix notes, resume state stay current).
    `st`: the open board, for the task's contracts."""
    os.makedirs(paths(root)["briefs"], exist_ok=True)
    p = os.path.join(paths(root)["briefs"], f"{t['id']}.md")
    with open(p, "w", encoding="utf-8") as f:
        f.write(render_brief(root, cfg, t, st) + "\n")
    return p


def remove_brief(root, tid):
    try:
        os.remove(os.path.join(paths(root)["briefs"], f"{tid}.md"))
    except FileNotFoundError:
        pass


def worker_spawn(root, cfg, t, st=None):
    """SPAWN line + the BRIEF marker + the worker's prompt. Sessions still on the pre-0.11 protocol
    pass "everything after the BRIEF line" as the prompt, which is this pointer."""
    p = write_brief(root, cfg, t, st)
    return [f"SPAWN worker {t['id']} model={model_name(worker_model(cfg, t))}",
            "=" * 20 + " BRIEF (pass verbatim to dispatcher:worker) " + "=" * 20,
            f"Dispatcher task {t['id']}. Your brief: {p}\nRead it first and follow it exactly. "
            f"If you cannot read it, run: python \"{cli_path()}\" --root \"{root}\" brief {t['id']}"]


def reviewer_spawn(root, cfg, t, st=None):
    p = write_brief(root, cfg, t, st)
    return [f"SPAWN reviewer {t['id']} model={model_name(reviewer_model(cfg, t))} "
            f"prompt=\"Review dispatcher task {t['id']}, round {t.get('review_round', 1)}. Brief: {p}. "
            f"Target: {t['target']}. Range: {range_base(root, t)}..{t['branch']}. Worktree: {t.get('worktree')}.\""]


def cmd_start(a, root):
    cfg = load_config(root)
    with State(root) as st:
        t = st.get(a.id)
        if t["status"] not in ("QUEUED", "INTERRUPTED", "NEEDS_FIX", "BLOCKED"):
            raise SystemExit(f"error: {t['id']} is {t['status']}, cannot start")
        why = blockers(st, cfg, t, force_locks=getattr(a, "force", False)) if t["status"] == "QUEUED" else []
        if st.data.get("paused"):
            why = [f"dispatcher paused ({st.data['paused']['reason']}); `dispatcher unpause` first"]
        if why:
            print(f"WAIT {t['id']}: " + "; ".join(why))
            for r in t["claims"] if t["status"] == "QUEUED" else []:
                dl = deadlock_line(st, cfg, t, r, f"dispatcher start {t['id']} --force")
                if dl:
                    print(dl)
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
            sb = stub_start(root, st, t)
            if sb:
                t["base_commit"] = t["stub_base"] = sb
            parent = stack_on(st, cfg, t)[0]
            if parent:
                tip = git(["rev-parse", st.tasks[parent]["branch"]], root).stdout.strip()
                t["base_commit"] = t["stack_base"] = tip
                t["stack_on"] = parent
                note(t, f"stacked on {parent}'s branch at {tip[:10]}")
        set_status(t, "RUNNING")
        branch = current_branch(root)
        print(f"OK {t['id']} RUNNING checkout={root} branch={branch} target={t['target']} "
              f"base={t['base_commit'][:10]}")
        p = (st.tasks.get(t.get("stack_on")) or {}) if t.get("stack_base") else {}
        if p and p["status"] not in TERMINAL:
            print(f"note: stacked on {p['id']} ({p['status']}, not merged yet): starts from its branch, "
                  "merges after it")
        if t["target"] != branch:
            print(f"WARNING: target {t['target']} is not this checkout's branch {branch}; "
                  "confirm with the user that the task belongs there.")
        dirty = main_dirty(root)
        if dirty:
            print(f"WARNING: this checkout has {len(dirty)} uncommitted change(s); "
                  "the worker starts from the last commit and will NOT see them.")
        print("\n".join(worker_spawn(root, cfg, t, st)))


def stub_start(root, st, t):
    """The stub commit a caller of `--stubs` contracts starts from: the newest one, which must
    contain the others (a chain T012 -> T013 -> T014 stacks them; unrelated ones can't combine)."""
    sha, reason = stub_line(st, t)
    if reason:
        raise SystemExit(f"error: {t['id']}: {reason}")
    return sha


def cmd_brief(a, root):
    cfg = load_config(root)
    with State(root, write=False) as st:
        t = st.get(a.id)
        print(render_brief(root, cfg, t, st))


def render_brief(root, cfg, t, st=None):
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
    if t.get("submitted"):
        sha = t["submitted"][:10]
        L += ["", "## Submitted change (already implemented by the user)",
              f"The user wrote this change by hand: commit {sha} on your branch (`git show {sha}`). Do not redo, "
              "restyle or revert it, and never rewrite that commit; commit on top of it. Your job: (1) the "
              "changelog fragment, using the user's notes in the task (any Why they gave goes in the `Why:` "
              "line); (2) the docs the change made stale; (3) the co-change rules below, with the smallest edit "
              "that satisfies them; (4) a real bug you notice: fix it only if it is small and certain, and say "
              "so in NOTES."]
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
          "`NEEDS: <resource>` instead of editing it."]
    if st is not None:
        L += contract_sections(root, st, t)
    L += ["", "## Validation budget"]
    wc = cfg["commands"].get("worker_check", [])
    if wc:
        L.append("Run only these checks (plus narrowly targeted tests for code you changed):")
        L += [f"- in `{c.get('cwd', '.')}`: `{bash_form(cmd_for_os(c, root), os.path.join(root, c.get('cwd', '.')))}`"
              for c in wc]
    L.append("Do NOT run full builds, full test suites, lint-all, device/emulator tests, or release builds. "
             "The integrator does that.")
    if t.get("tdd"):
        stub_first = st is not None and any(c.get("stubs") for c in contracts_of(st, t["id"], "implementer"))
        L += ["", tdd_section(root, cfg, t, stub_first)]
    L += ["", doc_policy(cfg, t)]
    notes = project_notes(root, "Workers", 800)
    if notes:
        L += ["", f"## Project notes ({NOTES_FILE.replace(os.sep, '/')})", notes]
    reviewer_rules = project_notes(root, "Reviewers", cap=None)
    if reviewer_rules:
        L += ["", "## Reviewer rules (workers self-check; reviewers enforce)", reviewer_rules]
    related = related_work(root, cfg, t)
    if related:
        L += ["", related]
    if t.get("notes"):
        fixes = [n for n in t["notes"] if "FIX:" in n]
        if fixes:
            L += ["", "## Fix requests from earlier rounds"] + [f"- {n}" for n in fixes[-5:]]
    return "\n".join(L)


def contract_sections(root, st, t):
    """Brief sections for the contracts this task implements or calls, and the other task's commit
    its branch starts from (a stub commit, or the branch it is stacked on)."""
    L = []
    for c in contracts_of(st, t["id"], "implementer"):
        L += ["", f"## Contract you implement: {c['id']} v{c['version']}",
              f"Called by {', '.join(c['callers'])}, whose code is being written right now against this exact text.",
              "- Make these exact names, parameters, return types and behaviour exist. Inputs, outputs, errors "
              "and side effects must match the descriptions.",
              "- You may add private helpers and decide anything the contract leaves to the implementer.",
              "- If the contract can't work as written, stop and report `STATUS: BLOCKED`, `NEEDS: contract`, "
              "with the change you need in NOTES. Never change it on your own: the callers depend on it."]
        if c.get("stubs") and c.get("stub_commit"):
            L.append(f"- Your stub commit is {c['stub_commit'][:10]}. Never rewrite it or anything before it; "
                     "build on top of it.")
        elif c.get("stubs"):
            L.append(f"- **Stubs first.** Your FIRST commit holds only these functions and types exactly as "
                     "written, in the files the contract names, with bodies that only throw a 'not implemented' "
                     "error (`raise NotImplementedError`, `throw new Error(\"not implemented\")`, `todo!()`). "
                     f"Commit it as `chore(<area>): stubs for {c['id']}`, run the brief's checks, then STOP and "
                     "report `STATUS: STUBS` with `STUBS: <full hash of that commit>`. You will be resumed to "
                     "write the real code. Never rewrite that commit later."
                     + (" This task is test-first: the failing-tests commit comes right after the stub commit, "
                        "then the change." if t.get("tdd") else ""))
        L += ["", c["text"].strip()]
    for c in contracts_of(st, t["id"], "caller"):
        impl = st.tasks.get(c["implementer"], {})
        only = " (only its empty stubs are)" if c.get("stubs") else ""
        L += ["", f"## Contract you code against: {c['id']} v{c['version']} "
                  f"(implemented by {c['implementer']}, {impl.get('status', '?')})",
              f"- {c['implementer']}'s code is NOT in your worktree{only}. Call the functions exactly as "
              "written. Never implement them, and never add a copy of them in product code.",
              "- In tests, fake them the way the contract says. Fakes go in test files only.",
              f"- Your code and tests must load while {c['implementer']}'s new modules and names don't exist "
              "yet (a top-level import of them fails when tests are collected): use the seam the contract "
              "names. If it names none and you need one, report `BLOCKED`, `NEEDS: contract`.",
              f"- Your code merges only after {c['implementer']} does; the full checks then run with the real code.",
              "- If the contract can't work for your side, stop and report `STATUS: BLOCKED`, "
              "`NEEDS: contract`, with the change you need in NOTES."]
        L += ["", c["text"].strip()]
    sb = range_base(root, t) if t.get("branch") else t["target"]
    if t.get("stack_base") and sb in (t["stack_base"], t.get("stack_target")):
        p = t.get("stack_on")
        L += ["", f"## Stacked on {p}",
              f"Your branch starts from {sb[:10]}, the tip of {p}'s branch: {p}'s finished work, not merged into "
              f"`{t['target']}` yet. Build on it.",
              f"- {p}'s commits are not yours. Never rewrite, drop or revert them (no rebase, amend or reset "
              f"below {sb[:10]}). Editing its code in your own commits is fine when your task needs it.",
              f"- Never rebase onto `{t['target']}` yourself unless a fix request gives you the exact "
              f"`git rebase --onto` command: once {p} merges, the integrator moves only your own commits "
              f"onto `{t['target']}`.",
              f"- {p} may still change in review. You see those changes only after it merges, when your "
              "commits are moved onto them."]
    elif t.get("stub_base") and t.get("branch") and sb != t["target"]:
        L += ["", "## Stub base",
              f"Your branch starts from {t['stub_base'][:10]}, a stub commit made by another task. Never edit, "
              f"rewrite or revert the files it added, and never rebase onto `{t['target']}` yourself unless a "
              "fix request gives you the exact `git rebase --onto` command: the integrator drops the stub "
              "commits once the real code is merged."]
    return L


def tdd_section(root, cfg, t, stub_first=False):
    pats = ", ".join(f"`{x}`" for x in (cfg.get("tdd") or {}).get("test_paths", TEST_PATHS))
    c = cfg["commands"].get("test_files")
    run = (f"`{bash_form(cmd_for_os(c, root), os.path.join(root, c.get('cwd', '.')))}` with `{{files}}` = "
           "your test files" if c else "the narrowest command that runs only those tests")
    return "\n".join([
        "## Test first (required for this task)",
        "1. Before changing anything else, write tests that reproduce the bug or specify the new "
        f"behaviour, in files matching {pats}.",
        f"2. Run them with {run} and confirm they FAIL, for the reason the task describes.",
        "3. Commit ONLY those test files, as the first commit on the branch"
        + (" after your stub commit" if stub_first else "") + ": `test(<area>): <what they check>`.",
        "4. Then make the change and commit it. Never weaken, skip or delete those tests afterwards.",
        "The integrator re-runs them at your first commit and sends the task back if they pass there. "
        "If no meaningful automated test is possible, stop before editing and report `STATUS: BLOCKED`, "
        "`NEEDS: user` with the reason (the user may waive test-first). Report the first commit's hash as RED."])


def project_notes(root, section=None, cap=1500):
    """Read all project notes or one `## <section>`; cap=None returns it uncapped."""
    try:
        with open(os.path.join(root, NOTES_FILE), encoding="utf-8") as f:
            text = f.read().strip()
    except OSError:
        return ""
    if section:
        m = re.search(rf"^## {re.escape(section)}[ \t]*$(.*?)(?=^## |\Z)", text, re.M | re.S)
        text = m.group(1).strip() if m else ""
    if cap is not None and len(text) > cap:
        text = text[:cap].rstrip() + f"\n[truncated: read {NOTES_FILE.replace(os.sep, '/')}]"
    return text


STOPWORDS = set("the and for with from into that this when then than not are was were has have add use "
                "make new all any its our via per one two out off can should would will after before".split())


def _terms(text):
    return {w for w in re.findall(r"[a-z0-9]{3,}", (text or "").lower()) if w not in STOPWORDS}


def related_work(root, cfg, t, limit=5, cap=1200):
    """Merged tasks that look related (a shared area or title words), from the history index."""
    h = cfg["documentation"].get("history")
    if not h or not os.path.exists(os.path.join(root, h)):
        return ""
    recs = []
    with open(os.path.join(root, h), encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict) and r.get("title") and r.get("task") != t["id"]:
                recs.append(r)
    mine, areas = _terms((t.get("title") or "") + " " + t["desc"]), set(t.get("areas") or [])
    if len(recs) >= 10:  # words in most titles say nothing about relatedness
        df = Counter(w for r in recs for w in _terms(r["title"]))
        mine -= {w for w, n in df.items() if n > len(recs) * 0.3}
    scored = []
    for i, r in enumerate(recs):
        shared, words = len(areas & set(r.get("areas") or [])), len(mine & _terms(r["title"]))
        if shared or words >= 2:
            scored.append((2 * shared + words, i, r))
    lines, seen = [], set()
    for _, _, r in sorted(scored, key=lambda x: (-x[0], -x[1])):  # best first, then most recent
        if r["title"].strip().lower() in seen:
            continue
        seen.add(r["title"].strip().lower())
        line = (f"- {r['task']} {(r.get('mergedAt') or '')[:10]} "
                f"{commit_subject({'type': r.get('type'), 'areas': r.get('areas'), 'title': r['title']})}")
        if len(lines) == limit or sum(len(x) + 1 for x in lines) + len(line) > cap:
            break
        lines.append(line)
    if not lines:
        return ""
    return "\n".join(["## Related past work (data, may be stale; `git log --grep \"Task: <ID>\"` for detail)"]
                     + lines)


def doc_policy(cfg, t):
    doc, tid = cfg["documentation"], t["id"]
    types = set(t.get("type") or ["feature"])
    design = ", ".join(doc.get("design_docs") or []) or "the design docs"
    adr = (f" and, only if it is a significant hard-to-reverse choice, an ADR in `{doc['adr_dir']}/` "
           "(Status / Context / Decision / Alternatives considered / Consequences; next free number)"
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
    if doc.get("adr_dir"):
        L.append(f"ADRs in `{doc['adr_dir']}/` start with `Status: accepted` and are never rewritten after that: "
                 "only the status line changes (typo fixes aside). A changed choice or main reason gets a new ADR "
                 "that restates the whole decision on its own (a reader should never need the old one), adds "
                 "`Supersedes: ADR-NNNN` under its status and a short 'What changed and why' section; set the old "
                 "one's status to `Superseded by ADR-<new>`. A decision dropped with no replacement: status "
                 "`Deprecated (<date>): <why>`, no new ADR. New details under the same choice go in the design docs, "
                 "not an ADR. If the directory has an index (README.md), keep each ADR's row and status in sync.")
    L.append("If you create, move or rename a nested CLAUDE.md, keep its one-line pointer in the root CLAUDE.md "
             "(path + what it covers) in sync; agents that never open files in that folder rely on it. The root "
             "CLAUDE.md is usually an exclusive resource: report BLOCKED if you don't hold it.")
    if doc.get("changelog"):
        L += [f"Changelog: never edit `{doc['changelog']}` directly. Write `{doc['fragments_dir']}/{tid}.md`, one "
              f"entry per line: `<Category> [tags]: <user-facing text>`, Category one of "
              f"{'/'.join(CHANGELOG_CATEGORIES)}. Optional tags: {', '.join(changelog.KINDS)} (the integrator adds "
              "the task's areas itself). A fix that matters gets a severity tag: `critical` (crash, data loss or "
              "corruption, security hole, silent failure) or `major` (wrong results, a regression, or a cause that "
              "took real investigation), plus an indented `Why: <root cause>` line and, when you can tell, "
              "`Missed because: <how it slipped through>`; one plain line each. Trivial fixes (cosmetic, typo, "
              "obvious one-liner): no severity, no Why. A `breaking` change adds `Migrate: <what callers change>`. "
              "Example:\n"
              "    Fixed [major]: Lane confidences are 0-1 probabilities (were raw logits)\n"
              "      Why: the model's lane_exist head outputs logits and the sigmoid was missing.\n"
              "The integrator folds it into the changelog; a malformed fragment sends the task back."]
    if doc["rules"]:
        L += ["Co-change rules (checked when the task merges; a miss sends it back):"]
        L += [rules.describe(r) for r in doc["rules"]]
        L.append(f"`{{task}}` in a pattern is this task's ID ({tid}). If a rule fires but doesn't apply to this "
                 "change (e.g. a comment-only edit), add the commit trailer `Rule-skip: <rule>: <reason>`; the "
                 "reviewer judges the reason.")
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


deep_merge = rules.deep_merge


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
    dirs = {"."} | {c.get("cwd", ".") for cs in cfg["commands"].values()
                    for c in (cs if isinstance(cs, list) else [cs])}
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
    lines += [f"Rule-skip: {k}: {v}" for k, v in sorted((t.get("rule_skips") or {}).items())]
    return "\n".join(lines)


def remove_backlog_entry(path, bid):
    """Drop the `- **B007** ...` line. -> True if it was there."""
    if not os.path.exists(path):
        return False
    with open(path, encoding="utf-8", newline="") as f:
        lines = f.read().splitlines(keepends=True)
    entry = re.compile(r"^\s*[-*]\s*\*\*" + re.escape(bid) + r"\*\*")
    kept = [l for l in lines if not entry.match(l)]
    if len(kept) == len(lines):
        return False
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write("".join(kept))
    return True


def append_history(cfg, base, rec):
    """Append one record to the tracked history file under `base`. -> its path, or None (off/ignored)."""
    rel = cfg["documentation"].get("history")
    if not rel or git(["check-ignore", "-q", rel], base, check=False).returncode == 0:
        return None
    p = os.path.join(base, rel)
    os.makedirs(os.path.dirname(p) or base, exist_ok=True)
    with open(p, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(rec) + "\n")
    return rel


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
            elif k == "tdd":
                t["tdd"] = v.lower() in ("1", "true", "yes")
                note(t, f"tdd={'on' if t['tdd'] else 'off'}")
            elif k == "depends":
                deps = [x.strip().upper() for x in v.split(",") if x.strip()]
                check_depends(st, t["id"], deps, t.get("after") or [], check=("depends",))
                t["depends_on"] = deps
                note(t, f"depends={','.join(deps) or '-'}")
            elif k == "after":
                after = [x.strip().upper() for x in v.split(",") if x.strip()]
                check_depends(st, t["id"], t.get("depends_on") or [], after, check=("after",))
                t["after"] = after
                note(t, f"after={','.join(after) or '-'}")
            else:
                raise SystemExit(f"error: cannot set {k}")
        print(f"{t['id']} {t['status']}")


CONTRACT_OPEN = {"QUEUED", "RUNNING", "BLOCKED", "NEEDS_FIX", "INTERRUPTED"}


def read_text_arg(path):
    """A contract block from a file ("-": stdin). Read before anything changes."""
    try:
        if path == "-":
            text = sys.stdin.read()
        else:
            with open(path, encoding="utf-8") as f:
                text = f.read()
    except OSError as e:
        raise SystemExit(f"error: cannot read {path}: {e.strerror or e}")
    if not text.strip():
        raise SystemExit(f"error: {path} is empty")
    return text.strip()


def tell_worker(t, msg):
    """How the orchestrator reaches a task's live worker: by agent id once the board knows it
    (recorded at STUBS/DONE), else the worker it spawned for this task."""
    if t.get("agent"):
        return f"RESUME-WORKER {t['agent']} {t['id']}: {msg}"
    return f"MESSAGE-WORKER {t['id']}: {msg}"


def cmd_contract(a, root):
    """Function signatures one task implements and others call while both are in progress.
    add FILE --implementer T --callers T,T [--stubs] | set C1 FILE | show [C1]"""
    cfg = load_config(root)
    args = list(a.args)
    if a.action == "show":
        with State(root, write=False) as st:
            cs = st.data.get("contracts") or {}
            pick = [cs[x.upper()] for x in args if x.upper() in cs] if args else list(cs.values())
            if args and not pick:
                raise SystemExit(f"error: unknown contract {args[0]}")
            if not pick:
                print("no contracts")
            for c in sorted(pick, key=lambda c: int(c["id"][1:])):
                stub = (f" stubs={c['stub_commit'][:10] if c.get('stub_commit') else 'pending'}"
                        if c.get("stubs") else "")
                print(f"{c['id']} v{c['version']}: {c['implementer']} implements, {', '.join(c['callers'])} "
                      f"call{stub}")
                if args:
                    print(c["text"].rstrip())
        return
    out = []
    with State(root) as st:
        cs = st.data.setdefault("contracts", {})
        if a.action == "add":
            if len(args) != 1 or not a.implementer or not a.callers:
                raise SystemExit("usage: dispatcher contract add FILE --implementer T012 --callers T013[,T014] [--stubs]")
            text = read_text_arg(args[0])
            impl = st.get(a.implementer)
            callers = [st.get(x.strip())["id"] for x in a.callers.split(",") if x.strip()]
            if impl["id"] in callers:
                raise SystemExit("error: a task cannot call its own contract")
            for t in [impl] + [st.tasks[x] for x in callers]:
                if t["status"] not in CONTRACT_OPEN:
                    raise SystemExit(f"error: {t['id']} is {t['status']}; contracts are added before its work is done")
            if a.stubs and impl["status"] != "QUEUED":
                raise SystemExit(f"error: --stubs: {impl['id']} already started; its first commit can no longer "
                                 "be the stubs. Add the contract before starting it")
            if a.stubs:
                for x in callers:
                    for w in stub_chain(st, x):
                        if w != impl["id"] and w not in stub_chain(st, impl["id"]) and impl["id"] not in stub_chain(st, w):
                            raise SystemExit(
                                f"error: --stubs: {x} would start from two unrelated stub commits ({w}'s and "
                                f"{impl['id']}'s); a task can start from only one. Make one implementer call the "
                                "other's stub contract first, or drop --stubs from one")
                started = [x for x in callers if st.tasks[x]["status"] != "QUEUED"]
                if started:
                    raise SystemExit(f"error: --stubs: {', '.join(started)} already started without the stubs; "
                                     "add the contract before starting its callers")
            for x in callers:
                t = st.tasks[x]
                check_depends(st, x, t.get("depends_on") or [], merge_after(st, x) + [impl["id"]], check=())
                if impl["id"] not in merge_after(st, x) + (t.get("depends_on") or []):
                    out.append(f"{x} now merges after {impl['id']} (it calls the contract)")
            n = st.data.get("next_contract", 1)
            st.data["next_contract"] = n + 1
            cid = f"C{n}"
            cs[cid] = {"id": cid, "version": 1, "text": text, "implementer": impl["id"], "callers": callers,
                       "stubs": bool(a.stubs), "stub_commit": None, "created": now(), "history": []}
            for t in [impl] + [st.tasks[x] for x in callers]:
                note(t, f"contract {cid} v1 added")
                if t["status"] in ("RUNNING", "BLOCKED"):
                    p = write_brief(root, cfg, t, st)
                    out.append(tell_worker(t, f"contract {cid} was added to your task; re-read your brief ({p}), "
                                              f"section {cid}, and follow it"))
            out.insert(0, f"OK {cid} v1: {impl['id']} implements, {', '.join(callers)} call"
                          + (" (stubs first)" if a.stubs else ""))
        elif a.action == "set":
            if len(args) != 2:
                raise SystemExit("usage: dispatcher contract set C1 FILE")
            c = cs.get(args[0].upper())
            if not c:
                raise SystemExit(f"error: unknown contract {args[0]}")
            impl = st.tasks[c["implementer"]]
            if impl["status"] in TERMINAL:
                raise SystemExit(f"error: {impl['id']} is {impl['status']}; dispatch a new task to change merged code")
            text = read_text_arg(args[1])
            busy = [x for x in [impl["id"]] + c["callers"] if st.tasks.get(x, {}).get("status") == "INTEGRATING"]
            if busy:
                raise SystemExit(f"error: {', '.join(busy)} is integrating with {c['id']} v{c['version']}; "
                                 "change the contract after it finishes")
            c["history"].append({"version": c["version"], "text": c["text"], "until": now()})
            c["version"] += 1
            c["text"] = text
            v, cid = c["version"], c["id"]
            out.append(f"OK {cid} v{v} recorded")
            for t in [impl] + [st.tasks[x] for x in c["callers"] if x in st.tasks]:
                s = t["status"]
                msg = f"contract {cid} changed to v{v}"
                note(t, msg)
                if s in TERMINAL or s == "QUEUED":
                    continue
                todo = "update your code to match"
                if t is impl and c.get("stubs") and c.get("stub_commit"):
                    todo = ("first update the stub functions/your code so the signatures match v{0}, commit, run "
                            "the checks and report `STATUS: STUBS` with that commit's hash; then continue").format(v)
                if s in ("RUNNING", "BLOCKED"):
                    p = write_brief(root, cfg, t, st)
                    out.append(tell_worker(t, f"{msg}. Re-read section {cid} of your brief ({p}) and {todo}"))
                elif s in ("REVIEW", "READY"):
                    t["approved"] = False
                    fix = f"{msg}; {todo} (brief section {cid})"
                    note(t, "FIX: " + fix)
                    set_status(t, "NEEDS_FIX", msg)
                    write_brief(root, cfg, t, st)  # the resumed worker re-reads it: it must say v{v}
                    out += after_failure(cfg, t, fix, count=False, paused=bool(st.data.get("paused")))
                else:  # NEEDS_FIX / INTERRUPTED: the next worker reads the new brief
                    note(t, f"FIX: {msg}; {todo} (brief section {cid})")
                    write_brief(root, cfg, t, st)
        elif a.action == "detach":
            if len(args) != 2:
                raise SystemExit("usage: dispatcher contract detach C1 T013")
            c = cs.get(args[0].upper())
            if not c:
                raise SystemExit(f"error: unknown contract {args[0]}")
            t = st.get(args[1])
            if t["id"] not in c["callers"]:
                raise SystemExit(f"error: {t['id']} does not call {c['id']}")
            if t["status"] == "INTEGRATING":
                raise SystemExit(f"error: {t['id']} is integrating; detach it after it finishes")
            c["callers"].remove(t["id"])
            note(t, f"detached from contract {c['id']}: no longer merges after {c['implementer']} for it")
            out.append(f"OK {t['id']} no longer calls {c['id']}"
                       + (f"; it still merges after {', '.join(merge_after(st, t['id']))}" if merge_after(st, t["id"]) else ""))
            if t["status"] in ("RUNNING", "BLOCKED"):
                p = write_brief(root, cfg, t, st)
                out.append(tell_worker(t, f"contract {c['id']} no longer applies to your task (brief: {p}); "
                                          f"don't rely on {c['implementer']}'s code"))
            elif t["status"] not in TERMINAL:
                write_brief(root, cfg, t, st)
        else:
            raise SystemExit(f"error: unknown action {a.action}")
    print("\n".join(out))
    print_next(root, out=out)


def cmd_stubs_done(a, root):
    """A worker reported STATUS: STUBS: record its stub commit, so the callers of its `--stubs`
    contracts can start from it (or move onto it after a contract change), and resume it."""
    with State(root) as st:
        t = st.get(a.id)
        mine = [c for c in contracts_of(st, t["id"], "implementer") if c.get("stubs")]
        if not mine:
            raise SystemExit(f"error: {t['id']} implements no --stubs contract")
        if t["status"] not in ("RUNNING", "BLOCKED"):
            raise SystemExit(f"error: {t['id']} is {t['status']}, expected RUNNING")
        r = git(["rev-parse", "--verify", "--quiet", f"{a.commit}^{{commit}}"], root, check=False)
        sha = r.stdout.strip()
        if r.returncode != 0 or not sha:
            raise SystemExit(f"error: no commit {a.commit}")
        if not is_ancestor(root, sha, t["branch"]):
            raise SystemExit(f"error: {sha[:10]} is not on {t['branch']}; the stub commit must be on the task branch")
        t["agent"] = a.agent
        if a.worktree:
            t["worktree"] = os.path.normpath(a.worktree)
        out = []
        for c in mine:
            old, c["stub_commit"], c["stub_version"] = c.get("stub_commit"), sha, c["version"]
            c.setdefault("stub_history", []).append({"version": c["version"], "commit": sha, "at": now()})
            # Nothing else may point at it once the implementer's branch is rebased or deleted:
            # keep it from git gc while callers may still start from it.
            git(["update-ref", f"refs/dispatcher/stubs/{c['id']}-v{c['version']}", sha], root, check=False)
            note(t, f"stub commit {sha[:10]} for {c['id']} v{c['version']}")
            out.append(f"OK {t['id']}: stub commit {sha[:10]} recorded for {c['id']} v{c['version']}")
            if not old or old == sha:
                continue
            for x in c["callers"]:
                u = st.tasks.get(x)
                if not u or u["status"] in TERMINAL or not (u.get("stub_base") or u.get("stub_target")):
                    continue
                cur = foreign_base(root, u, u["branch"]) if branch_exists(root, u["branch"]) else None
                cur = cur or u.get("stub_target") or u["stub_base"]
                own = {old} | {h["commit"] for h in c["stub_history"]}
                if cur == sha or cur not in own:
                    # Sitting on another implementer's stub commit (a chain): rebasing from it here would
                    # drop that implementer's stubs. That implementer moves first and republishes; this
                    # caller then moves onto its new stub commit.
                    continue
                u["stub_target"] = sha  # stub_base stays what the branch really has until it moves
                fix = (f"{c['id']} stubs moved to {sha[:10]}: in your worktree run `git rebase --onto {sha} {cur}`, "
                       f"then make your code match {c['id']} v{c['version']}")
                theirs = [d["id"] for d in contracts_of(st, x, "implementer") if d.get("stubs") and d.get("stub_commit")]
                if theirs:
                    fix += (f". Your own stub commit for {', '.join(theirs)} moved with it: report `STATUS: STUBS` "
                            "again with its new hash (`git log --format=%H --grep 'stubs for C'`) before going on, "
                            "so the callers that start from it move too")
                note(u, "FIX: " + fix)
                write_brief(root, load_config(root), u, st)
                if u["status"] in ("RUNNING", "BLOCKED"):
                    out.append(tell_worker(u, fix))
        out.append(f"RESUME-WORKER {a.agent} {t['id']}: stub commit recorded; now write the real implementation "
                   "and report DONE as usual")
    print("\n".join(out))
    print_next(root, t["id"], out)


def cmd_claim(a, root):
    cfg = load_config(root)
    if a.resource == "contract":
        raise SystemExit("error: `NEEDS: contract` is not a resource: the worker needs a contract change; "
                         "see `dispatcher protocol contracts` (Changing a contract)")
    with State(root) as st:
        t = st.get(a.id)
        if a.resource not in cfg["exclusive_resources"]:
            raise SystemExit(f"error: unknown resource {a.resource}")
        if a.resource in t["claims"]:
            print(f"OK {t['id']} already holds {a.resource}")
            return
        why = None if a.force else lock_conflict(st, cfg, t, a.resource)
        if why:
            if t["status"] == "RUNNING":
                set_status(t, "BLOCKED", f"needs {a.resource} ({why})")
            t["waiting_for"] = a.resource
            print(f"WAIT {t['id']}: {why} -> BLOCKED")
            dl = deadlock_line(st, cfg, t, a.resource, f"dispatcher claim {t['id']} {a.resource} --force")
            if dl:
                print(dl)
            return
        t["claims"].append(a.resource)
        t.pop("waiting_for", None)
        note(t, f"claimed {a.resource}" + (" (forced past the lock by the user)" if a.force else ""))
        if t["status"] == "BLOCKED":
            set_status(t, "RUNNING", f"got {a.resource}")
        print(f"OK {t['id']} now holds {a.resource}")


def cmd_rebase(a, root):
    """Rebase a finished worker branch onto the current target (run before review)."""
    with State(root) as st:
        t = st.get(a.id)
        ok, msg = rebase_task(root, t, hold=stub_hold(st, t))
        if not ok:
            set_status(t, "NEEDS_FIX", msg)
            note(t, "FIX: " + msg)
        print(("OK " if ok else "CONFLICT ") + f"{t['id']}: {msg}")


def rebase_task(root, t, hold=None):
    """Rebase a finished branch onto the target. `hold`: the unmerged tasks a branch sitting on
    another task's commit (stub commit or stacked) waits for; then only the clean-worktree and
    branch checks run, and that commit stays under the task's own."""
    wt = t.get("worktree")
    if not wt or not os.path.isdir(wt):
        return False, "worktree missing"
    dirty = [l for l in git(["status", "--porcelain"], wt).stdout.splitlines() if l.strip()]
    if dirty:
        return False, f"worktree has {len(dirty)} uncommitted change(s); worker must commit everything"
    cur = git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip()
    if cur != t["branch"]:
        return False, f"worktree is on {cur}, expected {t['branch']}"
    sb = foreign_base(wt, t, "HEAD")
    if sb and hold:
        return True, f"kept on {foreign_what(t, sb)} until {hold} merges"
    # Started from another task's stub commit or stacked on its branch: replay only this task's own
    # commits. The target now has that task's merged code (or the user dropped the link), so its
    # commits must not be applied on top of it again.
    r = git(["rebase", "--onto", t["target"], sb] if sb else ["rebase", t["target"]], wt, check=False)
    if r.returncode != 0:
        files = git(["diff", "--name-only", "--diff-filter=U"], wt, check=False).stdout.split()
        git(["rebase", "--abort"], wt, check=False)
        msg = f"rebase onto {t['target']} conflicts in: {', '.join(files) or '(see git)'}"
        if sb:
            msg += (f". Your branch sits on {foreign_what(t, sb)}: resolve with `git rebase --onto {t['target']} "
                    f"{sb}` in your worktree, never a plain `git rebase {t['target']}` (it would replay that "
                    "task's commits over its merged code)")
        return False, msg
    what = foreign_what(t, sb) if sb else None
    if t.get("stub_base") or t.get("stub_target") or t.get("stack_base") or t.get("stack_target"):
        t["stub_base"] = t["stack_base"] = None
        t.pop("stub_target", None)
        t.pop("stack_target", None)
    return True, f"rebased onto {t['target']}" + (f" (dropped {what})" if what else "")


def stub_hold(st, t):
    """The unmerged tasks a branch sitting on another task's commit (stub commit or stacked) must
    keep it for (None: nothing to hold)."""
    if not (t.get("stub_base") or t.get("stub_target") or t.get("stack_base") or t.get("stack_target")):
        return None
    return ", ".join(after_pending(st, t)) or None


def after_failure(cfg, t, msg, count=True, paused=False):
    """A round that sent the task back (conflict, failed checks, critical review issues).
    Counts it, escalates to the hard model after `escalate_after` rounds, and says how to get
    the fix done: resume the live worker, or respawn (worker gone, or the model must change)."""
    m, escalated = cfg["models"], False
    if count:
        t["fail_rounds"] = t.get("fail_rounds", 0) + 1
        if (not t.get("hard") and m["escalate_after"] and t["fail_rounds"] >= m["escalate_after"]
                and m["hard"] != worker_model(cfg, t)):
            t["hard"] = escalated = True
            note(t, f"escalated to {model_name(m['hard'])} after {t['fail_rounds']} failed rounds")
    wt = t.get("worktree")
    if paused:  # its worker probably hit the same limit; a fresh one continues after unpause
        if t["status"] != "NEEDS_FIX":
            set_status(t, "NEEDS_FIX", msg)
        t["agent"] = None
        return [f"{t['id']} NEEDS_FIX (dispatcher paused; it respawns after `dispatcher unpause`)"]
    if t.get("agent") and wt and os.path.isdir(wt) and not escalated:
        set_status(t, "RUNNING", "worker resumed to fix")
        return [f"RESUME-WORKER {t['agent']} {t['id']}: {msg}"]
    if t["status"] != "NEEDS_FIX":
        set_status(t, "NEEDS_FIX", msg)
    t["agent"] = None  # a new worker takes over
    why = f"escalated to {model_name(m['hard'])}" if escalated else "worker gone"
    return [f"RESPAWN {t['id']} ({why}): run `dispatcher respawn {t['id']}` and spawn from its output"]


def cmd_worker_done(a, root):
    """A worker reported STATUS: DONE. Records it, rebases, and moves the task on: REVIEW (with the
    reviewer's SPAWN line), READY, or back to the worker on a conflict. Then the `next:` block."""
    cfg = load_config(root)
    with State(root) as st:
        t = st.get(a.id)
        if t["status"] != "RUNNING":
            raise SystemExit(f"error: {t['id']} is {t['status']}, expected RUNNING")
        t["agent"], t["worktree"] = a.agent, os.path.normpath(a.worktree)
        if a.orig_branch:
            t["orig_branch"] = a.orig_branch
        note(t, f"worker {a.agent} done")
        kind = "stub" if t.get("stub_target") else "stack"
        moved, counts = t.get(f"{kind}_target"), True
        if moved and not is_ancestor(t["worktree"], moved, "HEAD"):
            counts = False  # the orchestrator moved the base; the worker did nothing wrong
            if kind == "stub":
                msg = (f"your branch is not on the new stub commit {moved[:10]} yet: run `git rebase --onto "
                       f"{moved} {t['stub_base']}` in your worktree, make your code match the contract, "
                       "commit, and report DONE again")
            else:
                msg = (f"your branch is not on {t['stack_on']}'s new tip {moved[:10]} yet: run `git rebase --onto "
                       f"{moved} {t['stack_base']}` in your worktree, check your code against {t['stack_on']}'s "
                       "changes, commit, and report DONE again")
            ok = False
        else:
            if moved:
                t[f"{kind}_base"] = moved
                t.pop(f"{kind}_target", None)
            ok, msg = rebase_task(root, t, hold=stub_hold(st, t))
        for c in contracts_of(st, t["id"], "implementer"):
            if c.get("stubs") and not c.get("stub_commit"):
                print(f"WARNING: {t['id']} finished without a stub commit for {c['id']}; its callers start "
                      f"from {t['target']} after {t['id']} merges")
        if not ok:
            set_status(t, "NEEDS_FIX", msg)
            note(t, "FIX: " + msg)
            out = [f"CONFLICT {t['id']}: {msg}"] + after_failure(cfg, t, msg, count=counts,
                                                               paused=bool(st.data.get("paused")))
        elif t["qc"]:
            set_status(t, "REVIEW")
            t["reviewer"] = None
            t["review_round"] = t.get("review_round", 0) + 1
            out = [f"OK {t['id']}: {msg}", f"{t['id']} REVIEW"] + (
                ["(dispatcher paused: the reviewer spawns after `dispatcher unpause`)"]
                if st.data.get("paused") else reviewer_spawn(root, cfg, t, st))
        else:
            set_status(t, "READY")
            out = [f"OK {t['id']}: {msg}", f"{t['id']} READY"]
        if ok:
            out += move_stacked(root, cfg, st, t)
    print("\n".join(out))
    print_next(root, t["id"], out)


def move_stacked(root, cfg, st, parent):
    """`parent` finished another round (review fixes, a reject, a contract change), so its branch
    has a new tip. Tasks stacked on an older tip move onto it, so they build on the fixed code
    instead of meeting it only at merge. A live worker is told to rebase. A finished branch (REVIEW
    or READY, clean worktree) is rebased here, its review restarts, and its own stacked tasks move
    in turn; a conflict sends it back to its worker. A task waiting for a worker gets the command in
    its brief. Returns the lines to print."""
    tip = git(["rev-parse", parent["branch"]], root).stdout.strip()
    paused, out = bool(st.data.get("paused")), []
    for u in sorted(st.tasks.values(), key=lambda x: x["id"]):
        if u.get("stack_on") != parent["id"] or u["status"] in TERMINAL or not u.get("stack_base"):
            continue
        has_branch = branch_exists(root, u["branch"])
        cur = (foreign_base(root, u, u["branch"]) if has_branch else None) or u.get("stack_target") or u["stack_base"]
        if cur == tip:
            continue
        cmd = f"git rebase --onto {tip} {cur}"
        s, wt = u["status"], u.get("worktree")
        if s in ("REVIEW", "READY") and wt and os.path.isdir(wt) and not main_dirty(wt) and \
                git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip() == u["branch"]:
            r = git(["rebase", "--onto", tip, cur], wt, check=False)
            if r.returncode == 0:
                u["stack_base"] = tip
                u.pop("stack_target", None)
                note(u, f"moved onto {parent['id']}'s new tip {tip[:10]}")
                line = f"{u['id']}: moved onto {parent['id']}'s new tip {tip[:10]}"
                if s == "REVIEW":  # the reviewer was reading the old code
                    u["reviewer"] = None
                    u["review_round"] = u.get("review_round", 1) + 1
                    note(u, "review restarts on the moved branch")
                    line += f"; review restarts (round {u['review_round']})"
                out.append(line)
                out += move_stacked(root, cfg, st, u)
                continue
            files = git(["diff", "--name-only", "--diff-filter=U"], wt, check=False).stdout.split()
            git(["rebase", "--abort"], wt, check=False)
            u["stack_target"] = tip
            fix = (f"{parent['id']} changed after you built on it, and moving onto its new tip conflicts in "
                   f"{', '.join(files) or '(see git)'}: in your worktree run `{cmd}`, resolve the conflicts, "
                   "commit, and report DONE again")
            note(u, "FIX: " + fix)
            set_status(u, "NEEDS_FIX", f"conflicts with {parent['id']}'s new tip")
            write_brief(root, cfg, u, st)
            out.append(f"CONFLICT {u['id']}: {fix}")
            out += after_failure(cfg, u, fix, count=False, paused=paused)
            continue
        u["stack_target"] = tip  # stack_base stays what the branch really has until it moves
        fix = (f"{parent['id']} changed after you started on its branch: commit your work, then in your worktree "
               f"run `{cmd}`, check that your code still fits {parent['id']}'s changes, and go on")
        note(u, "FIX: " + fix)
        write_brief(root, cfg, u, st)  # a resumed or new worker reads it there
        if s in ("RUNNING", "BLOCKED"):
            out.append(tell_worker(u, fix))
    return out


def cmd_review(a, root):
    """Record a reviewer's verdict: pass -> READY; revise -> the worker fixes the issues (critical
    ones count as a failed round); block -> stays in REVIEW until the user decides."""
    cfg = load_config(root)
    with State(root) as st:
        t = st.get(a.id)
        if t["status"] != "REVIEW":
            raise SystemExit(f"error: {t['id']} is {t['status']}, expected REVIEW")
        cur = t.get("review_round", 1)
        if a.round is not None and a.round != cur:
            raise SystemExit(f"error: that verdict is from review round {a.round}; {t['id']} is in round {cur} "
                             "(the task changed since). Ignore it; the current reviewer reports separately")
        if a.verdict == "pass":
            set_status(t, "READY", "review passed")
            out = [f"{t['id']} READY"]
        elif a.verdict == "revise":
            if not a.issues:
                raise SystemExit("error: revise needs the issues to fix")
            note(t, "FIX: " + a.issues)
            set_status(t, "NEEDS_FIX", "review asked for changes")
            out = after_failure(cfg, t, a.issues, count=a.critical, paused=bool(st.data.get("paused")))
        else:
            note(t, "review BLOCK: " + (a.issues or "(see reviewer report)"))
            out = [f"ASK-USER {t['id']}: reviewer blocked it; it stays in REVIEW until the user decides"]
    print("\n".join(out))
    print_next(root, t["id"], out)


def cmd_respawn(a, root):
    """salvage + start: a fresh worker (possibly a different model) continues the task's branch."""
    with State(root) as st:
        if st.data.get("paused"):
            raise SystemExit(f"error: dispatcher paused ({st.data['paused']['reason']}); `dispatcher unpause` first")
        salvage(root, st.get(a.id))
    cmd_start(a, root)


def cmd_resources(a, root):
    cfg = load_config(root)
    for res, files in resources_for(cfg, a.files).items():
        print(f"{res}: {', '.join(files)}")


def undeclared(root, cfg, t, ref):
    base = range_base(root, t, ref)
    rng = f"{base}...{ref}" if base == t["target"] else f"{base}..{ref}"
    files = git(["diff", "--name-only", rng], root).stdout.split()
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


def remove_worktree(root, wt, force=False):
    """git worktree remove, falling back to a long-path-safe delete: Gradle/npm build output
    inside a worktree often exceeds Windows MAX_PATH, which makes git's own removal fail.
    Refuses a worktree with uncommitted changes unless `force` (merged tasks pass it)."""
    if not force:
        r = git(["status", "--porcelain"], wt, check=False)
        dirty = r.stdout.splitlines() if r.returncode == 0 else []
        if dirty:
            return False, f"has {len(dirty)} uncommitted change(s); salvage it or run `dispatcher cleanup --force`"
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
        salvage(root, st.get(a.id))


def salvage(root, t):
    wt = t.get("worktree")
    if wt and os.path.isdir(wt):
        cur = git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip()
        if cur != t["branch"]:
            raise SystemExit(f"error: worktree is on {cur}, not {t['branch']}; fix manually")
        if main_dirty(wt):
            git(["add", "-A"], wt)
            git(["commit", "-m", f"WIP {t['id']} (salvaged by dispatcher)"], wt, env={rules.COMMIT_ENV: "1"})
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


def next_lines(root, cfg, skip=None):
    """What the orchestrator should do now. Writes only for one-shot notices (a compact
    suggestion, mail marked as seen), never on the common path. `skip`: the task an event command
    just handled (its own output already says what to do; repeating it would spawn twice)."""
    with State(root, write=False) as st:
        skip = {skip} if isinstance(skip, str) else set(skip or ())
        ts = sorted((t for t in st.tasks.values() if t["id"] not in skip), key=lambda t: t["id"])
        integrating = [t for t in ts if t["status"] == "INTEGRATING"]
        paused, confirm = st.data.get("paused"), cfg["integration"] == "confirm"
        lines = [f"PAUSED ({paused['reason']}, since {paused['since']}): spawn nothing; run `dispatcher "
                 "unpause` once the user says the limits have reset"] if paused else []
        for t in ts:
            s = t["status"]
            gone_after = [x for x in merge_after(st, t["id"]) if st.tasks.get(x, {}).get("status") == "CANCELLED"]
            if gone_after and s not in TERMINAL:
                keep = [x for x in t.get("after") or [] if x not in gone_after]
                how = [f"`dispatcher set {t['id']} after={','.join(keep)}`"] if set(gone_after) & set(t.get("after") or []) else []
                how += [f"`dispatcher contract detach {c['id']} {t['id']}`" for c in contracts_of(st, t["id"], "caller")
                        if c["implementer"] in gone_after]
                lines.append(f"ASK-USER {t['id']}: merges after {', '.join(gone_after)}, which was cancelled; drop "
                             f"that link ({' and '.join(how)}) or cancel this task?")
                continue
            gone_dep = [x for x in t.get("depends_on") or [] if st.tasks.get(x, {}).get("status") == "CANCELLED"]
            if gone_dep and s not in TERMINAL and s != "QUEUED":
                keep = [x for x in t["depends_on"] if x not in gone_dep]
                lines.append(f"ASK-USER {t['id']}: stacked on {', '.join(gone_dep)}, which was cancelled; its branch "
                             f"still has that work. Drop the link (`dispatcher set {t['id']} depends={','.join(keep)}`: "
                             f"its own commits then move onto {t['target']} without it, which may send it back to its "
                             "worker) or cancel this task?")
                continue
            if s == "QUEUED":
                gone = [x for x in t.get("depends_on", []) if st.tasks.get(x, {}).get("status") == "CANCELLED"]
                why = blockers(st, cfg, t)
                if gone:
                    lines.append(f"ASK-USER {t['id']}: depends on {', '.join(gone)}, which was cancelled; drop "
                                 f"the dependency (`dispatcher set {t['id']} depends=`) or cancel this task?")
                elif why and not paused and any(lock_deadlock(st, cfg, t, r) for r in t["claims"]):
                    lines += [x for x in (deadlock_line(st, cfg, t, r, f"dispatcher start {t['id']} --force")
                                          for r in t["claims"]) if x]
                elif why or paused:
                    lines.append(f"wait  {t['id']}: {'; '.join(why) or 'paused'}")
                else:
                    lines.append(f"START {t['id']}")
            elif paused and s in ("BLOCKED", "REVIEW", "NEEDS_FIX", "INTERRUPTED"):
                continue  # every action here spawns or resumes an agent
            elif s == "BLOCKED" and t.get("waiting_for"):
                res = t["waiting_for"]
                dl = deadlock_line(st, cfg, t, res, f"dispatcher claim {t['id']} {res} --force")
                if dl:
                    lines.append(dl)
                elif not lock_conflict(st, cfg, t, res):
                    lines.append(f"CLAIM {t['id']} {res} (now free; then resume worker)")
            elif s == "REVIEW" and not t.get("reviewer"):
                lines.append(f"REVIEW {t['id']} (spawn reviewer)")
                lines += reviewer_spawn(root, cfg, t, st)
            elif s == "READY" and after_pending(st, t):
                lines.append(f"wait  {t['id']}: merges after {', '.join(after_pending(st, t))}")
            elif s == "READY" and not integrating and (t.get("approved") or not confirm):
                lines.append(f"INTEGRATE {t['id']}")
                integrating = [t]  # only one at a time
            elif s in ("NEEDS_FIX", "INTERRUPTED") and not t.get("agent"):
                lines.append(f"RESUME {t['id']} ({s}): run `dispatcher respawn {t['id']}` and spawn from its output")
        if confirm:
            lines += approval_lines(root, st)
        n, nag_at = st.data.get("merged_since_mark", 0), st.data.get("compact_nag_at", 0)
        idle = (not any(t["status"] in ACTIVE for t in st.tasks.values())
                and all(l.startswith("wait") for l in lines))
    ca = cfg["compact_after"]
    if ca and idle and n >= ca and n >= nag_at + ca:
        with State(root) as st:
            st.data["compact_nag_at"] = n
        lines.append(f"SUGGEST-COMPACT ({n} tasks merged since the last compact/start; board idle)")
    lines += mail_notices(root)
    return lines


def after_component(st, tid):
    """Tasks tied to `tid` by `--after` links in either direction (transitively), not yet merged
    or cancelled. They are one feature: approved together, merged in link order."""
    live = {x["id"]: x for x in st.tasks.values() if x["status"] not in TERMINAL}
    seen, todo = set(), [tid]
    while todo:
        x = todo.pop()
        if x in seen or x not in live:
            continue
        seen.add(x)
        todo += merge_after(st, x)
        todo += [y["id"] for y in live.values() if x in merge_after(st, y["id"])]
    seen.discard(tid)
    return [live[x] for x in sorted(seen)]


def approval_lines(root, st):
    """`integration: confirm`: READY tasks the user hasn't approved, one APPROVE line per group.
    A group is tasks sharing a backlog entry, a main area, or a `--depends`/`--after` link. It waits
    while a task of the same backlog entry, or one tied to it by `--after`, is still being worked
    on, so a feature is approved once, as a whole. Queued or blocked tasks don't hold it up: they
    may be waiting for this group to merge (a `--depends` link, or a lock the group holds)."""
    ready = sorted((t for t in st.tasks.values() if t["status"] == "READY" and not t.get("approved")),
                   key=lambda t: t["id"])
    parent = {t["id"]: t["id"] for t in ready}

    def find(x):
        while parent[x] != x:
            x = parent[x]
        return x
    first = {}
    for t in ready:
        keys = ([("backlog", t["backlog_item"])] if t.get("backlog_item") else []) + \
               ([("area", t["areas"][0])] if t.get("areas") else []) + \
               [("link", x) for x in [t["id"]] + merge_after(st, t["id"]) + (t.get("depends_on") or [])]
        for k in keys:
            if k in first:
                parent[find(t["id"])] = find(first[k])
            else:
                first[k] = t["id"]
    groups = {}
    for t in ready:
        groups.setdefault(find(t["id"]), []).append(t)
    lines = []
    for g in groups.values():
        ids = ",".join(t["id"] for t in g)
        items = sorted({t["backlog_item"] for t in g if t.get("backlog_item")})
        busy = [f"{x['id']} ({x['status']})" for x in sorted(st.tasks.values(), key=lambda x: x["id"])
                if x.get("backlog_item") in items and x["status"] in ("RUNNING", "REVIEW", "NEEDS_FIX", "INTERRUPTED")]
        if busy:
            lines.append(f"wait  {ids}: approval waits for {', '.join(busy)} (same backlog entry)")
            continue
        mine = {t["id"] for t in g}
        linked = {x["id"]: x for t in g for x in after_component(st, t["id"])
                  if x["id"] not in mine and not (x["status"] == "READY" and x.get("approved"))}
        busy = [f"{x['id']} ({x['status']})" for _, x in sorted(linked.items())
                if x["status"] in ("RUNNING", "REVIEW", "NEEDS_FIX", "INTERRUPTED")]
        if busy:
            lines.append(f"wait  {ids}: approval waits for {', '.join(busy)} (linked by --after)")
            continue
        n = [0, 0, 0]
        for t in g:
            out = git(["diff", "--shortstat", f"{range_base(root, t)}...{t['branch']}"], root, check=False).stdout
            for i, word in enumerate(("file", "insertion", "deletion")):
                m = re.search(rf"(\d+) {word}", out)
                n[i] += int(m.group(1)) if m else 0
        cids = sorted({c["id"] for t in g for c in contracts_of(st, t["id"])}, key=lambda c: int(c[1:]))
        tags = items + cids
        tag = f" [{','.join(tags)}]" if tags else ""
        titles = "; ".join((t.get("title") or t["desc"].splitlines()[0])[:70] for t in g)
        lines.append(f"APPROVE {ids}{tag}: {titles} (+{n[1]} -{n[2]}, {n[0]} files)")
    return lines


def print_next(root, tid=None, out=()):
    """The `next:` block after an event command. If the command's own output already told the
    orchestrator to spawn/resume for `tid`, leave that task out so it isn't acted on twice."""
    skip = set()
    for l in out:
        if l.startswith(("SPAWN", "RESUME-WORKER", "RESPAWN", "MESSAGE-WORKER")):
            m = re.search(r"\b(T\d{3,})\b", l)
            skip.add(m.group(1) if m else tid)
    print("next:")
    print("\n".join(next_lines(root, load_config(root), skip)) or "nothing to do")


def cmd_next(a, root):
    print("\n".join(next_lines(root, load_config(root))) or "nothing to do")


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
    if not is_enabled(root):
        print("mode: OFF (dispatcher disabled in this checkout; `dispatcher enable` turns it back on)")
    paused = st.data.get("paused")
    if paused:
        print(f"mode: PAUSED ({paused['reason']}, since {paused['since']}; `dispatcher unpause` resumes spawning)")
    print(f"checkout: {root} (branch {current_branch(root)}; tasks merge into {target})")
    others = other_dispatchers(root)
    if others:
        print("other dispatchers (separate boards; not yours to start, cancel or duplicate; ask the user "
              "if a request looks like one of their tasks):")
        for p, b, n, titles in others:
            more = f" (+{n - 3} more)" if n > 3 else ""
            off = ", dispatcher off" if not is_enabled(p) else ""
            print(f"  {p} ({b}{off}): " + ("; ".join(titles[:3]) + more if titles else "no active tasks"))
    peers = read_shared(root, "peers.json", {})
    if peers:
        print("peers: " + ", ".join(f"{b} -> {v['agent']}" for b, v in sorted(peers.items())))
    if os.path.exists(os.path.join(root, NOTES_FILE)):
        with open(os.path.join(root, NOTES_FILE), encoding="utf-8") as f:
            print(f"notes: {NOTES_FILE.replace(os.sep, '/')} ({len(f.read())} chars; loaded at session start)")
    mine = open_mail(root)
    if mine:
        print(f"mail: {len(mine)} open to you ({', '.join(m['id'] for m in mine)}); `dispatcher msg list`")
    active = [t for t in ts if t["status"] not in TERMINAL or a.all]
    if not active:
        print("no active tasks")
    for t in active:
        extra = f" waiting_for={t['waiting_for']}" if t.get("waiting_for") else ""
        after = merge_after(st, t["id"])
        if after and t["status"] not in TERMINAL:
            extra += f" after={','.join(after)}"
        if t.get("stack_base") and t["status"] not in TERMINAL:
            extra += f" stacked_on={t.get('stack_on')}"
        last = t["notes"][-1].split(" ", 1)[1] if t.get("notes") else ""
        label = t["status"] + (" (awaiting approval)" if t["status"] == "READY" and cfg["integration"] == "confirm"
                               and not t.get("approved") else "")
        print(f"{t['id']} {label:<11} [{','.join(t['claims']) or '-'}]{extra} {t['desc'][:70]}")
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
                ok, err = remove_worktree(root, wt, force=a.force)
                print(f"{t['id']}: remove worktree {'ok' if ok else 'FAILED ' + err}")
                if ok:
                    t["worktree"] = None
            elif wt:
                t["worktree"] = None
            for b in (t["branch"], t.get("orig_branch")):
                if not b or not branch_exists(root, b):
                    continue
                if merged(root, b, t["target"]) or (t["status"] == "CANCELLED" and a.force):
                    git(["branch", "-D", b], root, check=False)
                elif t["status"] == "CANCELLED":
                    print(f"{t['id']}: kept {b} (unmerged work of a cancelled task; `cleanup --force` deletes it)")
            remove_brief(root, t["id"])
        for c in (st.data.get("contracts") or {}).values():
            if all(st.tasks.get(x, {}).get("status") in TERMINAL for x in [c["implementer"]] + c["callers"]):
                for h in c.get("stub_history") or []:
                    git(["update-ref", "-d", f"refs/dispatcher/stubs/{c['id']}-v{h['version']}"], root, check=False)
    git(["worktree", "prune"], root, check=False)
    print("cleanup done")


def cmd_pause(a, root):
    """Stop all spawning (e.g. the account hit a usage limit) until `unpause`. Integration, which
    runs no model, goes on. `--interrupt`: tasks whose agents died; no failed round is counted."""
    ids = [x.strip().upper() for x in (a.interrupt or "").split(",") if x.strip()]
    with State(root) as st:
        st.data["paused"] = {"reason": a.reason, "since": now()}
        for tid in ids:
            t = st.get(tid)
            if t["status"] == "RUNNING":
                set_status(t, "INTERRUPTED", f"agent stopped ({a.reason})")
                t["agent"] = None
            elif t["status"] == "REVIEW":
                t["reviewer"] = None
                note(t, f"reviewer stopped ({a.reason}); needs a new review")
            else:
                print(f"note: {tid} is {t['status']}; left as is")
    print(f"PAUSED ({a.reason}): no agents are spawned until `dispatcher unpause`"
          + (f"; interrupted {', '.join(ids)}" if ids else ""))


def cmd_unpause(a, root):
    with State(root) as st:
        was = st.data.pop("paused", None)
    print("unpaused" if was else "not paused")
    print_next(root)


def cmd_approve(a, root):
    """The user approved merging these READY tasks (`integration: confirm`)."""
    with State(root) as st:
        for tid in a.ids:
            t = st.get(tid)
            if t["status"] != "READY":
                raise SystemExit(f"error: {t['id']} is {t['status']}, expected READY")
            t["approved"] = True
            note(t, "approved by the user")
    print(f"approved {', '.join(x.upper() for x in a.ids)}")
    print_next(root)


def cmd_reject(a, root):
    """The user wants changes before merging a READY task: back to its worker."""
    cfg = load_config(root)
    with State(root) as st:
        t = st.get(a.id)
        if t["status"] != "READY":
            raise SystemExit(f"error: {t['id']} is {t['status']}, expected READY")
        note(t, "FIX: " + a.changes)
        set_status(t, "NEEDS_FIX", "the user asked for changes before merging")
        out = after_failure(cfg, t, a.changes, count=False, paused=bool(st.data.get("paused")))
    print("\n".join(out))
    print_next(root, t["id"], out)


def cmd_dispatch(a, root):
    """new + start in one call (one orchestrator round-trip instead of two).
    Prints `WAIT ...` if the task was queued, else `OK ...` followed by the SPAWN block."""
    import contextlib
    import io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        cmd_new(a, root)
    tid = buf.getvalue().split()[0]
    for line in buf.getvalue().splitlines()[1:]:
        print(line)  # warnings, e.g. a lock shared with an --after task
    a.id = tid
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        cmd_start(a, root)
    out = buf.getvalue().strip()
    if out.startswith("WAIT"):
        print(f"{out}\n{tid} stays QUEUED; `dispatcher next` will say START when it can run.")
        return
    print(out)


# --------------------------------------------------------------------------- recap / session

def recap_lines(root, cfg, n=15):
    """Recently merged tasks and open backlog entries, so a fresh or compacted orchestrator knows
    what has been done without the old conversation. Both files are tracked on this branch."""
    doc, out = cfg["documentation"], []
    hp = doc.get("history") and os.path.join(root, doc["history"])
    if hp and os.path.exists(hp):
        recs = []
        with open(hp, encoding="utf-8") as f:
            for line in f:
                try:
                    recs.append(json.loads(line))
                except ValueError:
                    pass
        if recs:
            out.append(f"recent merges (newest last; {len(recs)} in {doc['history']}):")
            for r in recs[-n:]:
                area = (r.get("areas") or ["-"])[0]
                out.append(f"- {r.get('task', '?')} {str(r.get('mergedAt', ''))[:10]} "
                           f"{'/'.join(r.get('type') or [])}({area}) {str(r.get('title', ''))[:70]}")
    bp = doc.get("backlog") and os.path.join(root, doc["backlog"])
    if bp and os.path.exists(bp):
        with open(bp, encoding="utf-8") as f:
            items = [l.strip() for l in f if re.match(r"^\s*[-*]\s*\*\*B\d+\*\*", l)]
        if items:
            out.append(f"open backlog ({len(items)} in {doc['backlog']}):")
            out += [f"{i[:100]}{'...' if len(i) > 100 else ''}" for i in items[:10]]
    return out


def cmd_recap(a, root):
    cfg = load_config(root)
    if a.why:
        rel = cfg["documentation"].get("changelog")
        lines = changelog.why_lines(_read(os.path.join(root, rel)) if rel else "")
        print(f"critical/major fixes in {rel} (newest first):\n" + "\n".join(lines) if lines
              else f"no critical or major fixes in {rel or 'the changelog'}")
        return
    print("\n".join(recap_lines(root, cfg)) or "no history or backlog yet")


def _read(path):
    return changelog.read_text(path)[0]


def _release_plan(root, ver, rel, arg, today):
    """-> (changelog text, Unreleased lines, current version, new version, why)."""
    text = _read(os.path.join(root, rel))
    body = changelog.unreleased_body(text)
    if not body:
        raise SystemExit(f"error: nothing to release: `## Unreleased` in {rel} has no entries")
    current = changelog.current_version(text)
    for f in ([] if current else ver["files"]):  # no release heading yet: start from the project's version
        current = changelog.bump_version(_read(os.path.join(root, f)), "0")[1]
        if current:
            break
    try:
        if not arg:
            version, why = changelog.suggest_version(text, ver["scheme"], current, today)
        elif arg in changelog.LEVELS:
            if ver["scheme"] != "semver":
                raise SystemExit(f"error: {arg} needs scheme semver; give the version, e.g. "
                                 f"{today[:4]}.{int(today[5:7])}.0")
            version, why = changelog.bump(current or "0.0.0", arg), f"{arg} (requested)"
        elif changelog.parse_version(arg):
            version, why = arg.lstrip("v"), "requested"
        else:
            raise SystemExit(f"error: expected major, minor, patch or a version like 1.2.3, got {arg!r}")
    except ValueError as e:
        raise SystemExit(f"error: {e}")
    cur_v, new_v = changelog.parse_version(current), changelog.parse_version(version)
    if cur_v and new_v <= cur_v:
        raise SystemExit(f"error: {version} is not newer than {current}")
    return text, body, current, version, why


def cmd_release(a, root):
    """Cut a release: the Unreleased changelog entries go under `## [version] - date`, version files
    are bumped, one `chore(release)` commit on the target branch, optionally a tag. Without --yes it
    only prints the version and entries for the user to confirm."""
    cfg = load_config(root)
    ver, rel = cfg.get("versioning"), cfg["documentation"].get("changelog")
    if not ver:
        raise SystemExit('error: versioning is not configured (add `"versioning": {"scheme": "semver", '
                         '"files": [...], "tag": true}` to .claude/dispatcher.json)')
    if not rel:
        raise SystemExit("error: releases need documentation.changelog")
    today, arg = now()[:10], (a.version or "").strip()
    files = [rel] + list(ver["files"])
    if not a.yes:
        _, body, current, version, why = _release_plan(root, ver, rel, arg, today)
        tag = f"v{version}" if ver["tag"] else None
        print(f"RELEASE {version} ({why}; current {current or 'none'})")
        print("\n".join(body))
        print(f"files: {', '.join(files)}" + (f"; tag {tag}" if tag else ""))
        print(f"Show the user the version and entries; on a yes: dispatcher release {version} --yes")
        return
    with State(root) as st:  # holds the board lock, so no integration starts meanwhile
        busy = [t["id"] for t in st.tasks.values() if t["status"] == "INTEGRATING"]
        if busy:
            raise SystemExit(f"error: {busy[0]} is integrating; release after it finishes")
        target = resolve_target(root, cfg)
        if current_branch(root) != target:
            raise SystemExit(f"error: release from a checkout of {target} (this one is on {current_branch(root)})")
        dirty = git(["status", "--porcelain", "--"] + files, root).stdout.strip()
        if dirty:
            raise SystemExit(f"error: uncommitted changes in release files; commit or stash them first:\n{dirty}")
        # Read only now: an integration that merged while we waited for the lock is included.
        text, _, _, version, _ = _release_plan(root, ver, rel, arg, today)
        tag = f"v{version}" if ver["tag"] else None
        if tag and git(["rev-parse", "-q", "--verify", f"refs/tags/{tag}"], root, check=False).returncode == 0:
            raise SystemExit(f"error: tag {tag} already exists")
        out = {rel: (changelog.cut_release(text, version, today), changelog.read_text(os.path.join(root, rel))[1])}
        for f in ver["files"]:
            old, eol = changelog.read_text(os.path.join(root, f))
            new = changelog.bump_version(old, version)[0]
            if new is None:
                raise SystemExit(f'error: no version line (version = "...") found in {f}')
            out[f] = (new, eol)
        snapshot = {}
        for f in files:
            with open(os.path.join(root, f), "rb") as fh:
                snapshot[f] = fh.read()
        for f, (new, eol) in out.items():
            changelog.write_text(os.path.join(root, f), new, eol)
        try:
            git(["add", "--"] + files, root)
            git(["commit", "-q", "-m", f"chore(release): {version}", "--"] + files, root, env={rules.COMMIT_ENV: "1"})
        except RuntimeError as e:  # e.g. a pre-commit hook said no: leave the checkout as it was
            for f, raw in snapshot.items():
                with open(os.path.join(root, f), "wb") as fh:
                    fh.write(raw)
            git(["reset", "-q", "--"] + files, root, check=False)
            raise SystemExit(f"error: release commit failed; files restored.\n{e}")
        if tag:
            git(["tag", "-a", tag, "-m", f"Release {version}"], root)
    print(f"RELEASED {version}: {', '.join(files)}" + (f"; tag {tag}" if tag else ""))


def mark_session(root):
    """A dispatcher session (re)started here: reset the compact counter, record the start time."""
    with State(root) as st:
        st.data["merged_since_mark"] = 0
        st.data["compact_nag_at"] = 0
    with Shared(root, "sessions.json", {}) as sh:
        sh.data[os.path.normpath(root)] = now()


def cmd_protocol(a, root):
    """Print the orchestrator protocol, or one of its on-demand reference topics."""
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    p = os.path.join(base, "protocol.md") if not a.topic else os.path.join(base, "protocol", f"{a.topic}.md")
    if not os.path.exists(p):
        topics = sorted(f[:-3] for f in os.listdir(os.path.join(base, "protocol")) if f.endswith(".md"))
        raise SystemExit(f"error: no protocol topic {a.topic!r}; topics: {', '.join(topics)}")
    with open(p, encoding="utf-8") as f:
        print(f.read().replace("{{CLI}}", "dispatcher"))


# Statuses whose agent or script may be alive in this session; disabling under them strands it.
LIVE = {"RUNNING", "INTEGRATING"}


def cmd_disable(a, root):
    """Turn dispatcher mode off in this checkout: sessions start as normal sessions. The board,
    branches and worktrees stay as they are until `enable`."""
    load_config(root)
    if not is_enabled(root):
        print(f"dispatcher already OFF for {root}")
        return
    with State(root, write=False) as st:
        live = sorted(t["id"] for t in st.tasks.values()
                      if t["status"] in LIVE or (t["status"] == "REVIEW" and t.get("reviewer")))
    if live and not a.force:
        raise SystemExit(f"error: {', '.join(live)} still have a live worker, reviewer or integration; "
                         "let them finish, or pass --force (their reports will then go unhandled "
                         "until `dispatcher enable`)")
    os.makedirs(paths(root)["runtime"], exist_ok=True)
    with open(paths(root)["disabled"], "w", encoding="utf-8", newline="\n") as f:
        f.write(now() + "\n")
    print(f"dispatcher OFF for {root}. New sessions here start as normal sessions.\n"
          "This session: stop following the dispatcher protocol; work directly (edit, build, test) "
          "as the user asks. Don't start, review or integrate dispatcher tasks.")
    if live:
        print(f"still live: {', '.join(live)}; when they report, tell the user and leave the board as is.")


def cmd_enable(a, root):
    load_config(root)
    if is_enabled(root):
        print(f"dispatcher already ON for {root}")
        return
    os.remove(paths(root)["disabled"])
    print(f"dispatcher ON for {root}. New sessions here start as the orchestrator.\n"
          "This session: run `dispatcher protocol`, `dispatcher status` and `dispatcher next`, then "
          "act as the orchestrator per the protocol (uncommitted edits made meanwhile are invisible "
          "to workers until committed).")


# --------------------------------------------------------------------------- mail between dispatchers
# Shared by every checkout via .git/dispatcher/; addressed by branch, so a message reaches whichever
# checkout has that branch checked out. Messages are data for the receiving orchestrator, who asks
# its user before acting on one.

MAIL = "messages.json"


def addressed_to(m, branch):
    return m["to"] in (branch, "all") and m["from_branch"] != branch


def open_mail(root):
    b = current_branch(root)
    return [m for m in read_shared(root, MAIL, []) if m["status"] == "open" and addressed_to(m, b)]


def mail_line(m):
    ref = f", re {m['ref']}" if m.get("ref") else ""
    return f"MAIL {m['id']} from {m['from_branch']} ({m['kind']}{ref}): {m['text'][:100]}"


def mail_notices(root):
    """Unseen mail to this branch and unseen replies to mail it sent; marks them seen."""
    b = current_branch(root)

    def unseen_in(m):
        return m["status"] == "open" and addressed_to(m, b) and b not in m["read_by"]

    def unseen_reply(m):
        return m["from_branch"] == b and m["status"] != "open" and not m.get("reply_seen")
    if not any(unseen_in(m) or unseen_reply(m) for m in read_shared(root, MAIL, [])):
        return []
    out = []
    with Shared(root, MAIL, []) as sh:
        for m in sh.data:
            if unseen_in(m):
                m["read_by"].append(b)
                out.append(mail_line(m))
            elif unseen_reply(m):
                m["reply_seen"] = True
                out.append(f"REPLY {m['id']} {m['status']} by {m['replied_by']}: {m['reply'][:100]}")
    return out


def ping_lines(root, branches, text):
    peers = read_shared(root, "peers.json", {})
    out = [f"PING {peers[b]['agent']} ({b}): {text}" for b in branches if b in peers]
    if not out:
        out = ["no peer session recorded for the recipient; it sees the mail on its next turn"]
    return out


def cmd_msg(a, root):
    b = current_branch(root)
    if a.action == "send":
        a.text = " ".join(x for x in (a.id, a.verdict, a.text) if x)  # send has one positional: the text
        if not a.to or not a.text:
            raise SystemExit('error: usage: msg send --to <branch|all> [--kind k] [--ref T032] "<text>"')
        if a.to == b:
            raise SystemExit(f"error: {b} is this checkout's own branch")
        live = [x for _, x in other_checkouts(root)]
        with Shared(root, MAIL, []) as sh:
            mid = "M%d" % (1 + max([int(m["id"][1:]) for m in sh.data] or [0]))
            sh.data.append({"id": mid, "ts": now(), "from_branch": b, "from_checkout": root, "to": a.to,
                            "kind": a.kind, "ref": (a.ref or "").upper() or None, "text": a.text,
                            "status": "open", "reply": None, "replied_by": None, "read_by": []})
        print(f"SENT {mid} to {a.to}")
        if a.to != "all" and a.to not in live:
            print(f"note: no checkout has {a.to} checked out now; it is delivered when one does")
        print("\n".join(ping_lines(root, live if a.to == "all" else [a.to],
                                   f"dispatcher mail {mid} from {b} waiting; run `dispatcher msg list`")))
    elif a.action == "list":
        msgs = read_shared(root, MAIL, [])
        shown = [m for m in msgs if a.all or (m["status"] == "open" and addressed_to(m, b))
                 or (m["from_branch"] == b and (m["status"] == "open" or not m.get("reply_seen")))]
        for m in shown:
            print(mail_line(m) + (f"\n      {m['status']} by {m['replied_by']}: {m['reply']}" if m["reply"] else
                                  f" [{m['status']}; to {m['to']}]"))
        if not shown:
            print("no mail")
        mail_notices(root)  # listed = seen
    elif a.action == "reply":
        if not a.id or a.verdict not in ("accept", "decline", "done"):
            raise SystemExit('error: usage: msg reply M7 accept|decline|done "<text>"')
        with Shared(root, MAIL, []) as sh:
            m = next((x for x in sh.data if x["id"] == a.id.upper()), None)
            if not m or not addressed_to(m, b):
                raise SystemExit(f"error: no message {a.id} addressed to {b}")
            m.update(status={"accept": "accepted", "decline": "declined", "done": "done"}[a.verdict],
                     reply=a.text or "", replied_by=b, reply_ts=now(), reply_seen=False)
        print(f"REPLIED {m['id']} {m['status']}")
        print("\n".join(ping_lines(root, [m["from_branch"]],
                                   f"dispatcher reply to {m['id']} from {b}; run `dispatcher msg list`")))


# --------------------------------------------------------------------------- peers (who to ping)

def match_checkout(root, spec):
    """Other dispatcher checkouts matching a full path, a folder name or a branch."""
    return [(p, b) for p, b in other_checkouts(root)
            if same_path(p, spec) or os.path.basename(os.path.normpath(p)).lower() == spec.lower() or b == spec]


def cmd_peer(a, root):
    b = current_branch(root)
    if a.action == "add":
        if not a.checkout or not a.agent:
            raise SystemExit("error: usage: peer add --checkout <path|folder|branch> --agent <session name>")
        hits = match_checkout(root, a.checkout)
        if len(hits) != 1:
            print(f"{'no' if not hits else 'several'} checkouts match {a.checkout!r}; candidates:")
            cmd_peer(argparse.Namespace(action="candidates"), root)
            sys.exit(1)
        p, pb = hits[0]
        with Shared(root, "peers.json", {}) as sh:
            sh.data[pb] = {"agent": a.agent, "checkout": p, "since": now()}
        print(f"OK peer {pb} ({p}) -> {a.agent}")
        print("Handshake: send it the line from `dispatcher peer hello --agent <your own session name>`.")
    elif a.action == "accept":
        if not (a.branch and a.checkout and a.agent):
            raise SystemExit("error: usage: peer accept --branch <b> --checkout <path> --agent <name>")
        p = next((p for p, x in other_checkouts(root) if same_path(p, a.checkout) and x == a.branch), None)
        if not p:
            raise SystemExit(f"error: git shows no checkout of {a.branch} at {a.checkout}; not linked")
        with Shared(root, "peers.json", {}) as sh:
            sh.data[a.branch] = {"agent": a.agent, "checkout": p, "since": now()}
        print(f"OK linked with {a.branch} ({a.agent})")
        print(f"ACK: dispatcher-peer-ack branch={b} checkout={root}")
    elif a.action == "hello":
        if not a.agent:
            raise SystemExit("error: usage: peer hello --agent <your own session name>")
        print(f"dispatcher-peer-hello branch={b} checkout={root} agent={a.agent}")
    elif a.action == "rm":
        spec = a.checkout or a.branch
        if not spec:
            raise SystemExit("error: usage: peer rm --branch <b> (or --checkout <path|folder>)")
        with Shared(root, "peers.json", {}) as sh:
            gone = [k for k, v in sh.data.items() if k == spec or same_path(v["checkout"], spec)
                    or os.path.basename(os.path.normpath(v["checkout"])).lower() == spec.lower()]
            for k in gone:
                del sh.data[k]
        print(f"removed {', '.join(gone)}" if gone else f"no peer matches {spec}")
    elif a.action == "list":
        peers = read_shared(root, "peers.json", {})
        print("\n".join(f"{k} -> {v['agent']} ({v['checkout']}, since {v['since']})" for k, v in sorted(peers.items()))
              or "no peers")
    else:  # candidates
        peers, starts = read_shared(root, "peers.json", {}), read_shared(root, "sessions.json", {})
        rows = []
        for p, pb in other_checkouts(root):
            cfg_ok = os.path.exists(paths(p)["config"])
            started = next((v for k, v in starts.items() if same_path(k, p)), None)
            rows.append(f"  {p} ({pb}): dispatcher config {'yes' if cfg_ok else 'no'}; "
                        f"last dispatcher start {started or 'never recorded'}"
                        + (f"; peer {peers[pb]['agent']}" if pb in peers else ""))
        print("\n".join(rows) or "  no other checkouts")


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


def cmd_record(a, root):
    """Commit the user's own changes now, in the dispatcher's format (/dispatcher:commit)."""
    import manual
    manual.record(a, root)


def cmd_submit(a, root):
    """Hand the user's own changes to the pipeline as a task (/dispatcher:submit)."""
    import manual
    manual.submit(a, root)


def cmd_hook(a, root):
    import hook
    getattr(hook, a.action)(root)


def setup_hints(root, cfg):
    """Session-start hints about this machine/clone: missing venvs, a hook the project uses."""
    import hook
    return venv_hints(root, cfg) + hook.hint(root, cfg)


def cmd_usage(a, root):
    """Token usage per task and role from this checkout's Claude Code transcripts."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import usage
    ids = [i.upper() for i in a.ids] or None
    if a.json:
        recs = [r for r in usage.agents(root, a.since, a.transcripts) if not ids or r["task"] in ids]
        print(json.dumps(recs, indent=2))
        return
    print("\n".join(usage.report(root, ids, a.since, a.tools, a.transcripts)))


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
        p.add_argument("--after", help="start now, merge only after these tasks (comma-separated)")
        p.add_argument("--qc", action="store_true", help="force review even for types that skip it by default")
        p.add_argument("--type", default="feature", help=",".join(TASK_TYPES))
        p.add_argument("--areas", help="comma-separated areas, e.g. notifications,database")
        p.add_argument("--title", help="short title for history/commits (default: first line of desc)")
        p.add_argument("--backlog", help="backlog entry this task implements, e.g. B007 (removed at merge)")
        p.add_argument("--hard", action="store_true", help="use the `hard` model for its worker and reviewer")
        p.add_argument("--tdd", action="store_true", help="test-first even if the type doesn't default to it")
        p.add_argument("--no-tdd", action="store_true", help="no test-first even for a fix")
    p = sp.add_parser("start"); p.add_argument("id")
    p.add_argument("--force", action="store_true", help="the user agreed to break a lock deadlock")
    for name in ("brief", "rebase", "check-diff", "salvage", "integrate", "respawn"):
        sp.add_parser(name).add_argument("id")
    p = sp.add_parser("worker-done", help="a worker reported DONE: record, rebase, move on")
    p.add_argument("id"); p.add_argument("--agent", required=True); p.add_argument("--worktree", required=True)
    p.add_argument("--orig-branch")
    p = sp.add_parser("review", help="record a reviewer verdict")
    p.add_argument("id"); p.add_argument("verdict", choices=["pass", "revise", "block"])
    p.add_argument("issues", nargs="?"); p.add_argument("--critical", action="store_true",
                                                        help="critical issues: counts as a failed round")
    p.add_argument("--round", type=int, help="the ROUND from the reviewer's report; an older round is refused")
    p = sp.add_parser("recap")
    p.add_argument("--why", action="store_true", help="critical/major fixes with their causes, by version")
    p = sp.add_parser("record", help="commit the user's own changes in the dispatcher's format (/dispatcher:commit)")
    p.add_argument("files", nargs="+", help="the files of this commit (their working-tree state is committed)")
    p.add_argument("--title", required=True, help="commit subject without type(area), imperative")
    p.add_argument("--type", default="feature", help=",".join(TASK_TYPES))
    p.add_argument("--areas", help="comma-separated areas, first = commit scope")
    p.add_argument("--desc", help="longer description for the board (default: the title)")
    p.add_argument("--backlog", help="backlog entry this commit completes, e.g. B007 (removed)")
    p.add_argument("--fragment", help="file with changelog lines (fragment format)")
    p.add_argument("--rule-skip", action="append", help="'<rule>: <reason>' for a co-change rule that doesn't apply")
    p.add_argument("--allow-locked", action="store_true", help="commit even though a running task holds a resource")
    p.add_argument("--dry-run", action="store_true", help="run every check, commit nothing")
    p = sp.add_parser("submit", help="move the user's own changes to a task branch and run the pipeline")
    p.add_argument("desc", help="what the change does + the user's notes (Why, context) for the docs worker")
    p.add_argument("--files", nargs="+", required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--type", default="feature", help=",".join(TASK_TYPES))
    p.add_argument("--areas"); p.add_argument("--claims"); p.add_argument("--backlog")
    p.add_argument("--hard", action="store_true")
    p = sp.add_parser("hook", help="the commit-msg hook in this clone")
    p.add_argument("action", choices=["install", "uninstall", "status"])
    p = sp.add_parser("release", help="cut a release from the Unreleased changelog entries")
    p.add_argument("version", nargs="?", help="major|minor|patch or an exact version (default: suggested)")
    p.add_argument("--yes", action="store_true", help="do it (without: print the version and entries only)")
    sp.add_parser("enable", help="turn dispatcher mode back on in this checkout")
    p = sp.add_parser("disable", help="turn dispatcher mode off in this checkout (board is kept)")
    p.add_argument("--force", action="store_true", help="even with live workers/reviewers/integrations")
    p = sp.add_parser("protocol", help="print the orchestrator protocol or a reference topic")
    p.add_argument("topic", nargs="?")
    p = sp.add_parser("msg", help="mail between this repo's dispatchers")
    p.add_argument("action", choices=["send", "list", "reply"])
    p.add_argument("id", nargs="?", help="reply: message id")
    p.add_argument("verdict", nargs="?", help="reply: accept|decline|done")
    p.add_argument("text", nargs="?")
    p.add_argument("--to"); p.add_argument("--kind", default="info", choices=["request", "handoff", "info"])
    p.add_argument("--ref"); p.add_argument("--all", action="store_true")
    p = sp.add_parser("peer", help="other dispatcher sessions to ping")
    p.add_argument("action", choices=["add", "accept", "hello", "rm", "list", "candidates"])
    p.add_argument("--checkout"); p.add_argument("--agent"); p.add_argument("--branch")
    p = sp.add_parser("set"); p.add_argument("id"); p.add_argument("pairs", nargs="+")
    p = sp.add_parser("contract", help="signatures one task implements and others call (add | set | show)")
    p.add_argument("action", choices=["add", "set", "show", "detach"]); p.add_argument("args", nargs="*")
    p.add_argument("--implementer"); p.add_argument("--callers")
    p.add_argument("--stubs", action="store_true", help="typed code: callers start from the implementer's stub commit")
    p = sp.add_parser("stubs-done", help="a worker reported STATUS: STUBS")
    p.add_argument("id"); p.add_argument("--commit", required=True); p.add_argument("--agent", required=True)
    p.add_argument("--worktree")
    p = sp.add_parser("claim"); p.add_argument("id"); p.add_argument("resource")
    p.add_argument("--force", action="store_true", help="the user agreed to break a lock deadlock")
    p = sp.add_parser("resources"); p.add_argument("files", nargs="+")
    p = sp.add_parser("reconcile"); p.add_argument("--source", default="manual",
                                                    choices=["startup", "resume", "manual"])
    sp.add_parser("next")
    p = sp.add_parser("status"); p.add_argument("--json", action="store_true"); p.add_argument("--all", action="store_true")
    p = sp.add_parser("cleanup"); p.add_argument("--force", action="store_true",
                                                 help="also remove dirty worktrees and unmerged cancelled branches")
    p = sp.add_parser("pause", help="stop spawning agents (e.g. a usage limit was hit)")
    p.add_argument("--reason", default="manual"); p.add_argument("--interrupt", help="tasks whose agents died, e.g. T004,T007")
    sp.add_parser("unpause", help="resume spawning after `pause`")
    p = sp.add_parser("approve", help="the user approved merging these READY tasks")
    p.add_argument("ids", nargs="+")
    p = sp.add_parser("reject", help="the user wants changes before merging a READY task")
    p.add_argument("id"); p.add_argument("changes")
    sp.add_parser("lint")
    p = sp.add_parser("selftest"); p.add_argument("--quick", action="store_true", help="worker_check only")
    p = sp.add_parser("usage", help="token usage per task/role/model from Claude Code transcripts")
    p.add_argument("ids", nargs="*", help="only these tasks, e.g. T051 T049")
    p.add_argument("--since", help="ISO date/time, e.g. 2026-10-14")
    p.add_argument("--tools", action="store_true", help="also break down tool results per role")
    p.add_argument("--json", action="store_true"); p.add_argument("--transcripts", help=argparse.SUPPRESS)

    a = ap.parse_args()
    root = os.path.normpath(a.root) if a.root else orchestrator_root()
    handler = globals()["cmd_" + a.cmd.replace("-", "_")]
    try:
        handler(a, root)
    except RuntimeError as e:
        raise SystemExit(f"error: {e}")


if __name__ == "__main__":
    main()
