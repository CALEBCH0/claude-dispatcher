"""SessionStart hook: inject the orchestrator protocol into the session of every checkout that
opted in with .claude/dispatcher.json: the main checkout or a long-lived worktree on another
branch (each is its own dispatcher with its own board). Silent everywhere else, including
dispatcher worker checkouts. A checkout turned off with `dispatcher disable` gets one line."""
import json
import os
import subprocess
import sys


def main():
    try:
        inp = json.load(sys.stdin)
    except Exception:
        inp = {}
    if inp.get("agent_id"):
        return  # subagents (workers/reviewers) must never be told they are the orchestrator

    here = os.path.dirname(os.path.abspath(__file__))
    plugin_root = os.path.dirname(here)
    sys.path.insert(0, here)
    import dispatcher as d

    cwd = inp.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    try:
        top = d.git(["rev-parse", "--show-toplevel"], cwd, check=False).stdout.strip()
        if not top:
            return
        top = os.path.normpath(top)
        if not os.path.exists(os.path.join(top, ".claude", "dispatcher.json")) or d.is_worker_checkout(top):
            return
        hints = d.setup_hints(top, d.load_config(top))
    except (Exception, SystemExit):
        return

    source = inp.get("source", "startup")
    cli = [sys.executable, os.path.join(here, "dispatcher.py"), "--root", top]

    def run(*args):
        return subprocess.run(cli + list(args), capture_output=True, text=True, encoding="utf-8",
                              errors="replace").stdout.strip()
    board = ""
    if source in ("startup", "resume"):
        board += run("reconcile", "--source", source) + "\n"  # also when off: agents died either way
    if not d.is_enabled(top):
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext":
            "Dispatcher mode is OFF in this checkout: work as a normal session. Turn it on with "
            "`/dispatcher:enable` (or `dispatcher enable`) only if the user asks."}}))
        return
    try:
        d.mark_session(top)  # before `next`, so a stale compact suggestion never shows
    except (Exception, SystemExit):
        pass
    board += run("status") + "\nnext:\n" + run("next")
    recap = run("recap")
    notes = d.project_notes(top)

    with open(os.path.join(plugin_root, "protocol.md"), encoding="utf-8") as f:
        protocol = f.read()
    cli_path = os.path.join(here, "dispatcher.py").replace("\\", "/")
    protocol = protocol.replace("{{CLI}}", f'python "{cli_path}"')
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart",
                                             "additionalContext": fit(protocol, board, recap, hints, source, notes)}}))


# Claude Code replaces hook context over 10,000 chars with a 2KB preview plus a file path, which
# silently drops most of the protocol. Stay under it, trimming the least important parts first.
BUDGET = 9500


def fit(protocol, board, recap, hints, source, notes=""):
    if notes:  # before the board, so trimming never reaches it; capped by project_notes
        protocol += ("\n\n## Project dispatcher notes (.claude/dispatcher.md; for how the dispatcher works "
                     "here they take precedence over CLAUDE.md)\n" + notes)

    def build(recap_lines, board_text, note=""):
        ctx = protocol + f"\n\n## Current task board (session {source})\n```\n{board_text}\n```\n"
        if hints:
            ctx += "\n## Environment\n" + "\n".join(f"- {h}" for h in hints) + "\n"
        if recap_lines:
            ctx += "\n## Recent work\n" + "\n".join(recap_lines) + "\n"
        return ctx + note
    lines = recap.splitlines() if recap and not recap.startswith("no history") else []
    while True:
        ctx = build(lines, board)
        if len(ctx) <= BUDGET or not lines:
            break
        if len(lines) > 2 and lines[0].startswith("recent merges") and lines[1].startswith("- "):
            del lines[1]  # the oldest merge first
        else:
            lines.pop()
    if len(ctx) > BUDGET:
        board_lines = [l for l in board.splitlines() if not l.startswith(("resources:", "      last:"))]
        ctx = build([], "\n".join(board_lines),
                    "\nSome board detail was trimmed: run `dispatcher status` and `dispatcher recap`.\n")
    if len(ctx) > BUDGET:
        cut = BUDGET - 400
        what = ("`dispatcher status` for the full board" if cut > len(protocol) else
                "`dispatcher protocol` for the full protocol and `dispatcher status` for the board")
        ctx = ctx[:cut] + f"\n...\n[Context trimmed to fit. Before doing anything else, run {what}.]\n"
    return ctx


if __name__ == "__main__":
    main()
