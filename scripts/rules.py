"""Commit rules shared by the dispatcher, the integrator and the commit-msg hook: path patterns,
the commit subject format, trailers, and the project's co-change rules (`documentation.rules`).

Stdlib only and self-contained: `dispatcher hook install` copies this file next to the hook, so it
must never import the rest of the plugin.

A co-change rule fires when a changed file matches `when`. Then every `update` pattern must match
a changed file too, and each check must hold:
  {"file": "**/Versions.kt", "increment": "SCHEMA_VERSION = (\\d+)", "as": "v"}
      the captured number goes up by exactly 1 (base vs. change); `as` names it for later checks
  {"file": "docs/VERSIONS.md", "added_line": "^\\| {v} \\|"}
      a line ADDED to the file matches; {name} = a value from `as`, {task} = the task ID
  {"immutable": "app/schemas/**"}
      files that existed before must not be modified or deleted
A `Rule-skip: <name>: <reason>` commit trailer turns one rule off for that change.
"""
import json
import os
import re
import subprocess

COMMIT_TYPES = ["feat", "fix", "refactor", "perf", "test", "docs", "chore"]
_SUBJECT = re.compile(r"^(" + "|".join(COMMIT_TYPES) + r")(?:\(([^)]+)\))?!?: \S")
_EXEMPT = re.compile(r'^(Merge |Revert "|fixup! |squash! |amend! )')
_TRAILER = re.compile(r"^([A-Za-z][\w-]*):\s*(.*?)\s*$")
_VAR = re.compile(r"\{([A-Za-z_]\w*)\}")  # not regex quantifiers like {2} or {2,3}
CHECK_KINDS = ["increment", "added_line", "immutable"]
DISPATCHER_AREAS = {"changelog", "release"}  # scopes of the dispatcher's own commits, valid in any project
COMMIT_ENV = "DISPATCHER_COMMIT"  # set on commits the dispatcher already checked; the hook lets them through


# --------------------------------------------------------------------------- paths / config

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


def deep_merge(base, over):
    """Dicts merge recursively; anything else (lists, strings) in `over` replaces `base`."""
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for k, v in over.items():
            out[k] = deep_merge(base.get(k), v) if k in base else v
        return out
    return over


def load_config(top):
    """The project's dispatcher.json merged with dispatcher.local.json, or None if there is none.
    (The hook's view; the dispatcher itself also applies defaults and validation.)"""
    p = os.path.join(top, ".claude", "dispatcher.json")
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        cfg = json.load(f)
    local = os.path.join(top, ".claude", "dispatcher.local.json")
    if os.path.exists(local):
        with open(local, encoding="utf-8") as f:
            cfg = deep_merge(cfg, json.load(f))
    return cfg


# --------------------------------------------------------------------------- messages

def exempt(msg):
    return bool(_EXEMPT.match(msg.lstrip()))


def subject_problems(msg, areas):
    """Problems with a commit message's subject line; [] when fine or exempt (merges, reverts...)."""
    lines = [l for l in msg.splitlines() if not l.startswith("#")]
    subject = next((l for l in lines if l.strip()), "")
    if exempt(subject):
        return []
    m = _SUBJECT.match(subject)
    if not m:
        return [f"subject `{subject}` must be `type(area): summary` with type one of {', '.join(COMMIT_TYPES)}"]
    if m.group(2) and areas and m.group(2) not in areas and m.group(2) not in DISPATCHER_AREAS:
        return [f"unknown area {m.group(2)} in `{subject}`; allowed: {', '.join(areas)}"]
    return []


def _trailer_lines(msg):
    return [l for l in msg.splitlines() if _TRAILER.match(l) and not l.startswith("#")]


def trailer(msg, key):
    for l in _trailer_lines(msg):
        m = _TRAILER.match(l)
        if m.group(1).lower() == key.lower():
            return m.group(2) or None
    return None


def rule_skips(msg):
    """`Rule-skip: <rule>: <reason>` trailers (in one or many messages) -> {rule: reason}."""
    out = {}
    for l in _trailer_lines(msg):
        m = _TRAILER.match(l)
        if m.group(1).lower() == "rule-skip":
            name, _, reason = m.group(2).partition(":")
            if name.strip():
                out[name.strip()] = reason.strip()
    return out


# --------------------------------------------------------------------------- diffs

def _git(args, cwd, check=True):
    r = subprocess.run(["git"] + args, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed in {cwd}:\n{r.stderr.strip()}")
    return r


def _name_status(out):
    rows = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            rows.append((parts[0][:1], parts[-1]))
    return rows


def _added(diff_out):
    return [l[1:] for l in diff_out.splitlines() if l.startswith("+") and not l.startswith("+++")]


class RangeDiff:
    """A task branch against its target: what the change since their merge base did."""

    def __init__(self, cwd, base, head="HEAD"):
        self.cwd, self.head = cwd, head
        self.base = _git(["merge-base", base, head], cwd).stdout.strip()

    def changed(self):
        return _name_status(_git(["diff", "--name-status", "--no-renames", self.base, self.head], self.cwd).stdout)

    def _show(self, rev, path):
        r = _git(["show", f"{rev}:{path}"], self.cwd, check=False)
        return r.stdout if r.returncode == 0 else None

    def old(self, path):
        return self._show(self.base, path)

    def new(self, path):
        return self._show(self.head, path)

    def added(self, path):
        return _added(_git(["diff", "-U0", "--no-renames", self.base, self.head, "--", path], self.cwd).stdout)


class IndexDiff(RangeDiff):
    """What is staged for the next commit, against HEAD."""

    def __init__(self, cwd):
        self.cwd = cwd

    def changed(self):
        return _name_status(_git(["diff", "--cached", "--name-status", "--no-renames"], self.cwd).stdout)

    def old(self, path):
        return self._show("HEAD", path)

    def new(self, path):
        return self._show("", path)  # `:path` = the index

    def added(self, path):
        return _added(_git(["diff", "--cached", "-U0", "--no-renames", "--", path], self.cwd).stdout)


# --------------------------------------------------------------------------- co-change rules

def validate_rules(rs):
    """Problems with a `documentation.rules` list; [] when valid."""
    if not isinstance(rs, list):
        return ["documentation.rules must be a list"]
    errs, names = [], set()
    for i, r in enumerate(rs):
        where = f"documentation.rules[{i}]"
        if not isinstance(r, dict) or not isinstance(r.get("name"), str) or not r["name"].strip():
            errs.append(f"{where}: needs a name")
            continue
        where = f"documentation.rules {r['name']!r}"
        if r["name"] in names:
            errs.append(f"{where}: duplicate name")
        names.add(r["name"])
        if not r.get("when") or not isinstance(r["when"], list):
            errs.append(f"{where}: `when` must be a non-empty list of path patterns")
        if not isinstance(r.get("update", []), list):
            errs.append(f"{where}: `update` must be a list of path patterns")
        for c in r.get("checks", []):
            kinds = [k for k in CHECK_KINDS if k in c] if isinstance(c, dict) else []
            if len(kinds) != 1:
                errs.append(f"{where}: each check needs exactly one of {', '.join(CHECK_KINDS)}")
                continue
            if kinds[0] != "immutable" and not c.get("file"):
                errs.append(f"{where}: a {kinds[0]} check needs a `file` pattern")
            if kinds[0] in ("increment", "added_line"):
                try:
                    rx = re.compile(_VAR.sub("x", c[kinds[0]]))
                except re.error as e:
                    errs.append(f"{where}: bad regex {c[kinds[0]]!r}: {e}")
                    continue
                if kinds[0] == "increment" and rx.groups < 1:
                    errs.append(f"{where}: the increment regex needs a (group) around the number")
    return errs


def describe(r):
    """One brief line per rule, for workers and reviewers."""
    parts = [f"- `{r['name']}`: when you change {', '.join(r['when'])}"]
    if r.get("update"):
        parts.append(f", also change {', '.join(r['update'])}")
    parts.append(f" ({r.get('why') or 'project rule'}).")
    for c in r.get("checks", []):
        if "increment" in c:
            parts.append(f" `{c['increment']}` in {c['file']} must go up by exactly 1.")
        elif "added_line" in c:
            parts.append(f" {c['file']} needs a NEW line matching `{c['added_line']}`.")
        elif "immutable" in c:
            parts.append(f" Existing files under {c['immutable']} must never change.")
    return "".join(parts)


def _number(text, rx):
    m = re.search(rx, text or "", re.M)
    try:
        return int(m.group(1)) if m else None
    except (IndexError, ValueError):
        return None


def evaluate(rs, diff, task=None, skips=None):
    """-> (violations, names of the rules that fired). `diff` is a RangeDiff / IndexDiff."""
    skips = skips or {}
    changes = diff.changed()
    paths = [p for _, p in changes]
    out, fired = [], []
    for r in rs or []:
        if not any(match_path(p, w) for p in paths for w in r["when"]):
            continue
        fired.append(r["name"])
        if r["name"] in skips:
            continue
        name, why = r["name"], r.get("why") or "project rule"
        for u in r.get("update", []):
            if not any(match_path(p, u) for p in paths):
                out.append(f"rule {name}: also change {u} ({why})")
        values = {"task": task} if task else {}
        for c in r.get("checks", []):
            files = [p for s, p in changes if s != "D" and "file" in c and match_path(p, c["file"])]
            if "immutable" in c:
                out += [f"rule {name}: {p} existed before and must not change ({why})"
                        for s, p in changes if s in ("M", "D") and match_path(p, c["immutable"])]
            elif "increment" in c:
                if not files:
                    out.append(f"rule {name}: {c['file']} must change ({why})")
                for f in files:
                    old, new = _number(diff.old(f), c["increment"]), _number(diff.new(f), c["increment"])
                    if new is None:
                        out.append(f"rule {name}: no `{c['increment']}` in {f}")
                    elif old is not None and new != old + 1:
                        out.append(f"rule {name}: `{c['increment']}` in {f} went {old} -> {new}; "
                                   "it must go up by exactly 1")
                    elif c.get("as"):
                        values[c["as"]] = new
            elif "added_line" in c:
                if set(_VAR.findall(c["added_line"])) - set(values):
                    continue  # a value is unknown (no task ID yet for a hand commit, or a failed check above)
                rx = re.compile(_VAR.sub(lambda m: re.escape(str(values[m.group(1)])), c["added_line"]))
                if not any(rx.search(line) for f in files for line in diff.added(f)):
                    out.append(f"rule {name}: no new line in {c['file']} matches `{rx.pattern}` ({why})")
    return out, fired
