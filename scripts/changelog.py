"""Changelog text: worker fragments, folding them under `## Unreleased`, releases, and the
critical/major-fix listing. Pure text functions, stdlib only; git and state stay in the callers.

Fragment (`.changes/<ID>.md`), one entry per line, optional indented detail lines:
    Fixed [major, perf]: Payload down from ~800KB to ~50B per frame
      Why: to_json() serialized the whole mask every frame.
      Missed because: nothing measured the payload size.
Rendered under `### Fixed`:
    - `results` `major` `perf` Payload down from ~800KB to ~50B per frame (T006, 2026-05-03)
      - Why: to_json() serialized the whole mask every frame.
      - Missed because: nothing measured the payload size.
"""
import re

CATEGORIES = ["Added", "Changed", "Fixed", "Removed"]
SEVERITY = ["critical", "major"]  # fixes only; each needs a Why
KINDS = ["breaking", "perf", "ux", "config", "schema", "security", "deps"]
TAGS = SEVERITY + KINDS  # rendering order after the task's areas
DETAILS = ["Why", "Missed because", "Migrate"]
SCHEMES = ["semver", "calver"]  # calver = YYYY.M.N
LEVELS = ["major", "minor", "patch"]

_ENTRY = re.compile(r"^(\w+)\s*(?:\[([^\]]*)\])?\s*:\s*(.*)$")
_DETAIL = re.compile(r"^(" + "|".join(DETAILS) + r")\s*:(.*)$", re.I)
_RELEASE = re.compile(r"^##\s+\[?v?(\d+(?:\.\d+)*)\]?")
_VERSION = re.compile(r"^\d+\.\d+\.\d+$")
_VERSION_LINE = re.compile(r"""(?m)^(\s*["']?_*version_*["']?\s*[:=]\s*["'])([^"'\n]+)(["'])""")
_LEAD_TAGS = re.compile(r"^- ((?:`[^`]+`\s+)*)")


# --------------------------------------------------------------------------- files

def read_text(path):
    """-> (text with \\n line endings, the file's line ending). Missing file: ("", "\\n")."""
    try:
        with open(path, encoding="utf-8", newline="") as f:
            raw = f.read()
    except FileNotFoundError:
        return "", "\n"
    return raw.replace("\r\n", "\n"), "\r\n" if "\r\n" in raw else "\n"


def write_text(path, text, eol="\n"):
    """Write `text` (\\n line endings) back with the file's own line ending."""
    with open(path, "w", encoding="utf-8", newline=eol) as f:
        f.write(text)


# --------------------------------------------------------------------------- fragments

def parse_fragment(text):
    """-> (entries, bad). Entry: {cat, tags, text, details: [(key, text)]}. `bad` holds one
    reason per problem; any problem sends the task back to its worker."""
    entries, bad, cur = [], [], None
    for raw in text.splitlines():
        line = raw.strip().lstrip("-* ").strip()
        if not line:
            continue
        m = _DETAIL.match(line)
        if m:
            key = next(k for k in DETAILS if k.lower() == m.group(1).lower())
            val = m.group(2).strip()
            if cur is None:
                bad.append(f"`{line}`: detail line with no entry above it")
            elif not val:
                bad.append(f"`{line}`: empty {key}")
            elif any(k == key for k, _ in cur["details"]):
                bad.append(f"`{line}`: {key} given twice for one entry")
            else:
                cur["details"].append((key, val))
            continue
        m = _ENTRY.match(line)
        cat = m.group(1).capitalize() if m else None
        if not m or cat not in CATEGORIES or not m.group(3).strip():
            bad.append(f"`{line}`: expected `<Category> [tags]: text`, category one of {'/'.join(CATEGORIES)}")
            cur = {"details": []}  # swallow its detail lines instead of reporting them as orphans
            continue
        tags = list(dict.fromkeys(t.lower() for t in re.split(r"[,\s]+", m.group(2) or "") if t))
        unknown = [t for t in tags if t not in TAGS]
        if unknown:
            bad.append(f"`{line}`: unknown tag {', '.join(unknown)} (allowed: {', '.join(TAGS)})")
        if cat != "Fixed" and set(tags) & set(SEVERITY):
            bad.append(f"`{line}`: critical/major go only on Fixed entries")
        lead = re.match(r"^`([^`]+)`", m.group(3).strip())
        if lead and lead.group(1).lower() in TAGS:
            bad.append(f"`{line}`: text starts with `{lead.group(1)}`, which reads as a tag; reword it")
        cur = {"cat": cat, "tags": [t for t in tags if t in TAGS], "text": m.group(3).strip(), "details": []}
        entries.append(cur)
    for e in entries:
        if set(e["tags"]) & set(SEVERITY) and not any(k == "Why" for k, _ in e["details"]):
            bad.append(f"`{e['cat']}: {e['text']}`: critical/major fixes need a `Why:` line (the root cause)")
    return entries, bad


def render_entry(e, tid, areas=(), date=None):
    tags = list(dict.fromkeys([*areas, *(t for t in TAGS if t in e["tags"])]))
    head = "".join(f"`{t}` " for t in tags)
    tail = ", ".join(x for x in (tid, date) if x)
    return [f"- {head}{e['text']}" + (f" ({tail})" if tail else "")] + [f"  - {k}: {v}" for k, v in e["details"]]


_UNRELEASED = re.compile(r"^##\s+\[?unreleased\]?\s*$", re.I)


def _unreleased(lines):
    """(index of `## Unreleased` / `## [Unreleased]` or None, index of the next `## ` heading)."""
    idx = next((i for i, l in enumerate(lines) if _UNRELEASED.match(l.strip())), None)
    start = -1 if idx is None else idx
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    return idx, end


def fold_changelog(text, entries, tid, areas=(), date=None):
    """Insert entries under '## Unreleased' / '### <Category>'. Everything else is left untouched."""
    lines = (text or "# Changelog\n").splitlines()
    idx, _ = _unreleased(lines)
    if idx is None:
        h = next((i for i, l in enumerate(lines) if l.startswith("# ")), -1)
        lines[h + 1:h + 1] = ["", "## Unreleased"]
        idx = h + 2
    _, end = _unreleased(lines)
    other, cats, cur = [], {}, None
    for l in lines[idx + 1:end]:
        if l.startswith("### "):
            cur = l[4:].strip()
            cats.setdefault(cur, [])
        elif cur and l.strip():
            cats[cur].append(l)  # entries and their indented detail lines, in order
        elif not cur and l.strip():
            other.append(l)
    for e in entries:
        cats.setdefault(e["cat"], []).extend(render_entry(e, tid, areas, date))
    order = [c for c in CATEGORIES if c in cats] + [c for c in cats if c not in CATEGORIES]
    block = [lines[idx].strip(), ""] + ([*other, ""] if other else [])  # keeps the file's spelling
    for c in order:
        if cats[c]:
            block += [f"### {c}", *cats[c], ""]
    return "\n".join(lines[:idx] + block + lines[end:]).rstrip("\n") + "\n"


# --------------------------------------------------------------------------- releases

def unreleased_body(text):
    """Lines under `## Unreleased`, blank lines trimmed; [] when it holds no entries."""
    lines = (text or "").splitlines()
    idx, end = _unreleased(lines)
    if idx is None:
        return []
    body = lines[idx + 1:end]
    if not any(l.strip() and not l.startswith("### ") for l in body):
        return []
    while body and not body[0].strip():
        body.pop(0)
    while body and not body[-1].strip():
        body.pop()
    return body


def current_version(text):
    """The newest released version: the first `## [x.y.z]` heading."""
    for l in (text or "").splitlines():
        m = _RELEASE.match(l)
        if m:
            return m.group(1)
    return None


def parse_version(v):
    v = (v or "").strip().lstrip("v")
    return tuple(int(x) for x in v.split(".")) if _VERSION.match(v) else None


def bump(current, level):
    p = parse_version(current)
    if p is None:
        raise ValueError(f"current version {current!r} is not x.y.z; give the version explicitly")
    if level == "major":
        return f"{p[0] + 1}.0.0"
    if level == "minor":
        return f"{p[0]}.{p[1] + 1}.0"
    return f"{p[0]}.{p[1]}.{p[2] + 1}"


def suggest_version(text, scheme, current, today):
    """-> (version, reason) from the Unreleased entries. `today` is YYYY-MM-DD."""
    if scheme == "calver":
        y, m = int(today[:4]), int(today[5:7])
        p = parse_version(current)
        if p and p[:2] == (y, m):
            return f"{y}.{m}.{p[2] + 1}", "calver: another release this month"
        return f"{y}.{m}.0", "calver: first release this month"
    if not current:
        return "0.1.0", "first release"
    body = unreleased_body(text)
    cats, cat = set(), None
    breaking = False
    for l in body:
        if l.startswith("### "):
            cat = l[4:].strip()
        elif l.startswith("- "):
            cats.add(cat)
            breaking = breaking or "`breaking`" in _LEAD_TAGS.match(l).group(1)
    p = parse_version(current)
    if breaking:
        if p and p[0] == 0:
            return bump(current, "minor"), "breaking change (0.x: minor)"
        return bump(current, "major"), "breaking change"
    if cats & {"Added", "Changed", "Removed"}:
        return bump(current, "minor"), "Added/Changed/Removed entries"
    return bump(current, "patch"), "fixes only"


def cut_release(text, version, date):
    """Move the Unreleased entries under `## [version] - date`, leaving an empty Unreleased."""
    body = unreleased_body(text)
    if not body:
        raise ValueError("nothing to release: `## Unreleased` has no entries")
    lines = text.splitlines()
    idx, end = _unreleased(lines)
    new = lines[:idx] + [lines[idx].strip(), "", f"## [{version}] - {date}", "", *body, ""] + lines[end:]
    return "\n".join(new).rstrip("\n") + "\n"


def bump_version(text, new):
    """Replace the first `version = "..."` / `"version": "..."` / `__version__ = "..."`.
    -> (new text, old version), or (None, None) when the file has none."""
    m = _VERSION_LINE.search(text or "")
    if not m:
        return None, None
    return text[:m.start(2)] + new + text[m.end(2):], m.group(2)


# --------------------------------------------------------------------------- recap

def why_lines(text):
    """critical/major entries with their detail lines, grouped by section (newest first)."""
    out, title, keep, items = [], None, False, []

    def flush():
        if items:
            out.append(title)
            out.extend(items)

    for l in (text or "").splitlines():
        if l.startswith("## "):
            flush()
            title, keep, items = l[3:].strip(), False, []
        elif title is None:
            continue
        elif l.startswith("- "):
            tags = _LEAD_TAGS.match(l).group(1)
            keep = any(f"`{s}`" in tags for s in SEVERITY)
            if keep:
                items.append(l)
        elif keep and l.startswith("  ") and l.strip():
            items.append(l)
        elif l.strip():
            keep = False
    flush()
    return out
