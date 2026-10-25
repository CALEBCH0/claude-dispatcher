"""Token usage per task, role, model and tool, read from Claude Code's local transcripts. Stdlib only.

Claude Code writes one transcript per session to ~/.claude/projects/<checkout slug>/<session>.jsonl
(the orchestrator) and one per subagent to <session>/subagents/agent-<id>.jsonl. Each API call
carries its `usage`; a call is written once per content block, so calls are counted by message id.
A subagent's task and role come from its first prompt ("Dispatcher task T051. ..." for a worker,
"Review dispatcher task T051. ..." for a reviewer), else from its .meta.json.

Dollar figures are API list prices (estimates). On a subscription plan they show each part's share
of the usage limits, not a bill.
"""
import glob
import json
import os
import re

# USD per million tokens: (input, output, cache read). Cache writes cost 1.25x input (5 min TTL)
# or 2x input (1 h TTL). Source: claude-api skill model table, cached 2026-10-06.
PRICES = {
    "claude-fable-5-1": (10.0, 50.0, 0.25), "claude-mythos-5-1": (10.0, 50.0, 0.25),
    "claude-fable-5": (10.0, 50.0, 1.0),
    "claude-opus-5-5": (4.0, 20.0, 0.20), "claude-opus-5": (5.0, 25.0, 0.50),
    "claude-opus-4-8": (5.0, 25.0, 0.50), "claude-opus-4-7": (5.0, 25.0, 0.50),
    "claude-opus-4-6": (5.0, 25.0, 0.50),
    "claude-sonnet-5-5": (2.0, 10.0, 0.20), "claude-sonnet-5": (2.0, 10.0, 0.20),
    "claude-sonnet-4-6": (3.0, 15.0, 0.30),
    "claude-haiku-5-5": (0.10, 0.50, 0.01), "claude-haiku-4-5": (1.0, 5.0, 0.10),
}
CHARS_PER_TOKEN = 4  # tool results have no usage of their own; sized from their text
WORKER = re.compile(r"Dispatcher task (T\d+)")
REVIEWER = re.compile(r"^Review dispatcher task (T\d+)")
TASK_ID = re.compile(r"\b(T\d{3,})\b")
ROLES = {"dispatcher:worker": "worker", "dispatcher:reviewer": "reviewer",
         "dispatcher:researcher": "researcher"}


def transcripts_dir(root):
    """Claude Code's project folder for a checkout: every non-alphanumeric character becomes '-'."""
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    return os.path.join(base, "projects", re.sub(r"[^A-Za-z0-9]", "-", os.path.normpath(root)))


def price(model):
    """(input, output, cache read) $/MTok, or None for a model not in the table."""
    if model in PRICES:
        return PRICES[model]
    hits = [k for k in PRICES if model and model.startswith(k)]  # dated ids, e.g. -20251001
    return PRICES[max(hits, key=len)] if hits else None


def call_cost(model, u):
    p = price(model)
    if not p:
        return None
    cw = u.get("cache_creation") or {}
    w5, w1 = cw.get("ephemeral_5m_input_tokens"), cw.get("ephemeral_1h_input_tokens")
    if w5 is None and w1 is None:
        w5, w1 = u.get("cache_creation_input_tokens", 0), 0
    usd = (u.get("input_tokens", 0) * p[0] + (w5 or 0) * p[0] * 1.25 + (w1 or 0) * p[0] * 2
           + u.get("cache_read_input_tokens", 0) * p[2] + u.get("output_tokens", 0) * p[1]) / 1e6
    return usd * (2 if u.get("speed") == "fast" else 1)


def _text_len(content):
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        return sum(len(b.get("text", "")) if isinstance(b, dict) else len(str(b)) for b in content)
    return 0


def scan(path, since=None):
    """One transcript -> {"prompt", "calls": {msg id: (model, usage)}, "tools": {name: [n, tok, carried]}}.
    `carried` = a tool result's tokens times the later calls that re-send it (until a compaction)."""
    calls, names, tools, pending, prompt = {}, {}, {}, [], None

    def settle():
        for name, tok, start in pending:
            tools[name][2] += tok * (len(calls) - start)
        pending.clear()
    try:
        f = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return {"prompt": None, "calls": {}, "tools": {}}
    with f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("type") == "system" and r.get("subtype") == "compact_boundary":
                settle()
                continue
            m = r.get("message") if isinstance(r.get("message"), dict) else {}
            content = m.get("content")
            if r.get("type") == "user":
                if prompt is None and isinstance(content, str):
                    prompt = content
                for b in content if isinstance(content, list) else []:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "text" and prompt is None:
                        prompt = b.get("text", "")
                    elif b.get("type") == "tool_result" and not (since and r.get("timestamp", "") < since):
                        name = names.get(b.get("tool_use_id"), "?")
                        tok = _text_len(b.get("content")) / CHARS_PER_TOKEN
                        tools.setdefault(name, [0, 0.0, 0.0])[1] += tok
                        pending.append((name, tok, len(calls)))
            elif r.get("type") == "assistant" and m.get("model") != "<synthetic>":
                for b in content if isinstance(content, list) else []:
                    if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id") not in names:
                        names[b.get("id")] = b.get("name", "?")
                        tools.setdefault(b.get("name", "?"), [0, 0.0, 0.0])[0] += 1
                if m.get("id") and m.get("usage") and not (since and r.get("timestamp", "") < since):
                    calls[m["id"]] = (m.get("model"), m["usage"])  # later lines of a call repeat it
    settle()
    return {"prompt": prompt, "calls": calls, "tools": tools}


def classify(prompt, meta):
    """(task id or None, role) of a subagent."""
    prompt = (prompt or "").lstrip()
    m = REVIEWER.match(prompt)
    if m:
        return m.group(1), "reviewer"
    m = WORKER.search(prompt[:200])
    if m:
        return m.group(1), "worker"
    m = TASK_ID.search(meta.get("description") or "")
    return (m.group(1) if m else None), ROLES.get(meta.get("agentType"), meta.get("agentType") or "subagent")


def agents(root, since=None, directory=None):
    """One record per transcript: session, task, role, models, calls, token totals, peak context, $."""
    d = directory or transcripts_dir(root)
    files = [(p, None) for p in glob.glob(os.path.join(d, "*.jsonl"))]
    files += [(p, p[:-len(".jsonl")] + ".meta.json") for p in glob.glob(os.path.join(d, "*", "subagents", "*.jsonl"))]
    out = []
    for path, meta_path in files:
        s = scan(path, since)
        if not s["calls"]:
            continue
        meta = {}
        if meta_path:
            try:
                with open(meta_path, encoding="utf-8") as f:
                    meta = json.load(f)
            except (OSError, ValueError):
                pass
            task, role = classify(s["prompt"], meta)
        else:
            task, role = None, "orchestrator"
        rec = {"file": path, "task": task, "role": role, "models": {}, "calls": len(s["calls"]),
               "input": 0, "cache_write": 0, "cache_read": 0, "output": 0, "peak_context": 0,
               "usd": 0.0, "unpriced_calls": 0, "tools": s["tools"]}
        for model, u in s["calls"].values():
            ctx = u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0) + u.get("cache_read_input_tokens", 0)
            rec["input"] += u.get("input_tokens", 0)
            rec["cache_write"] += u.get("cache_creation_input_tokens", 0)
            rec["cache_read"] += u.get("cache_read_input_tokens", 0)
            rec["output"] += u.get("output_tokens", 0)
            rec["peak_context"] = max(rec["peak_context"], ctx)
            rec["models"][model] = rec["models"].get(model, 0) + 1
            c = call_cost(model, u)
            if c is None:
                rec["unpriced_calls"] += 1
            else:
                rec["usd"] += c
        out.append(rec)
    return out


SUMS = ("calls", "input", "cache_write", "cache_read", "output", "usd", "unpriced_calls")


def group(recs, key):
    """Merge agent records by key(rec): sums, max peak context, agent count, models by call count."""
    g = {}
    for r in recs:
        k = key(r)
        x = g.setdefault(k, {"agents": 0, "peak_context": 0, "models": {}, **{s: 0 for s in SUMS}})
        x["agents"] += 1
        x["peak_context"] = max(x["peak_context"], r["peak_context"])
        for s in SUMS:
            x[s] += r[s]
        for m, n in r["models"].items():
            x["models"][m] = x["models"].get(m, 0) + n
    return g


def task_summary(root, tid, directory=None):
    """Compact per-task usage for the history record, or None when no transcript mentions the task."""
    recs = [r for r in agents(root, directory=directory) if r["task"] == tid]
    if not recs:
        return None
    out = {}
    for role, x in sorted(group(recs, lambda r: r["role"]).items()):
        out[role] = {"agents": x["agents"], "calls": x["calls"], "output": x["output"],
                     "input": x["input"] + x["cache_write"] + x["cache_read"],
                     "peak_context": x["peak_context"], "usd": round(x["usd"], 4),
                     "models": sorted(x["models"], key=lambda m: -x["models"][m])}
    return out


def short_model(models):
    names = sorted(models, key=lambda m: -models[m])
    return "+".join(re.sub(r"^claude-|-\d{8}$", "", m or "?") for m in names) or "-"


def fmt(n):
    n = float(n)
    for unit, div in (("M", 1e6), ("k", 1e3)):
        if abs(n) >= div:
            return f"{n / div:.1f}{unit}"
    return f"{n:.0f}"


def report(root, ids=None, since=None, tools=False, directory=None):
    """Text lines for `dispatcher usage`."""
    d = directory or transcripts_dir(root)
    if not os.path.isdir(d):
        return [f"no Claude Code transcripts for this checkout (looked in {d})"]
    recs = agents(root, since, d)
    if ids:
        recs = [r for r in recs if r["task"] in ids]
    if not recs:
        return ["no usage recorded" + (f" for {', '.join(ids)}" if ids else "") + (f" since {since}" if since else "")]
    total = sum(r["usd"] for r in recs) or 1e-9
    sessions = len({os.path.dirname(os.path.dirname(r["file"])) if r["role"] != "orchestrator" else r["file"][:-6]
                    for r in recs})
    out = [f"token usage, {d} ({sessions} session(s){', since ' + since if since else ''}); "
           "$ = API list-price estimate",
           f"{'task':<6}{'role':<13}{'model':<16}{'agents':>6}{'calls':>6}{'peak':>7}{'output':>8}"
           f"{'cache rd':>9}{'cache wr':>9}{'uncached':>9}{'est $':>9}{'share':>7}"]
    rows = group(recs, lambda r: (r["task"] or "-", r["role"]))
    for (task, role), x in sorted(rows.items(), key=lambda kv: -kv[1]["usd"]):
        out.append(f"{task:<6}{role:<13}{short_model(x['models'])[:15]:<16}{x['agents']:>6}{x['calls']:>6}"
                   f"{fmt(x['peak_context']):>7}{fmt(x['output']):>8}{fmt(x['cache_read']):>9}"
                   f"{fmt(x['cache_write']):>9}{fmt(x['input']):>9}{x['usd']:>9.2f}{x['usd'] / total:>7.0%}")
    by_role = group(recs, lambda r: r["role"])
    out.append("by role: " + ", ".join(f"{k} ${v['usd']:.2f} ({v['usd'] / total:.0%})"
                                       for k, v in sorted(by_role.items(), key=lambda kv: -kv[1]["usd"])))
    by_model = {}
    for r in recs:
        for m, n in r["models"].items():
            by_model[m] = by_model.get(m, 0) + n
    out.append("calls by model: " + ", ".join(f"{short_model({m: 1})} {n}" for m, n in
                                               sorted(by_model.items(), key=lambda kv: -kv[1])))
    unpriced = sum(r["unpriced_calls"] for r in recs)
    if unpriced:
        out.append(f"note: {unpriced} call(s) on models missing from the price table are not in $")
    if tools:
        out.append("tool results by role (tokens returned into context; carried = re-sent on later calls, "
                   "which is mostly cache reads):")
        for role in sorted(by_role, key=lambda k: -by_role[k]["usd"]):
            t = {}
            for r in recs:
                if r["role"] == role:
                    for name, (n, tok, carried) in r["tools"].items():
                        x = t.setdefault(name, [0, 0.0, 0.0])
                        x[0] += n; x[1] += tok; x[2] += carried
            top = sorted(t.items(), key=lambda kv: -kv[1][2])[:8]
            if top:
                out.append(f"  {role}: " + "; ".join(f"{name} {n}x {fmt(tok)} (carried {fmt(c)})"
                                                     for name, (n, tok, c) in top))
    return out
