"""SessionStart hook: inject the orchestrator protocol into the session of every checkout that
opted in with .claude/dispatcher.json: the main checkout or a long-lived worktree on another
branch (each is its own dispatcher with its own board). Silent everywhere else, including
dispatcher worker checkouts."""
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
        hints = d.venv_hints(top, d.load_config(top))
    except (Exception, SystemExit):
        return

    source = inp.get("source", "startup")
    cli = [sys.executable, os.path.join(here, "dispatcher.py"), "--root", top]
    board = ""
    if source in ("startup", "resume"):
        board += subprocess.run(cli + ["reconcile", "--source", source], capture_output=True,
                                text=True, encoding="utf-8", errors="replace").stdout.strip() + "\n"
    board += subprocess.run(cli + ["status"], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.strip()
    board += "\nnext:\n" + subprocess.run(cli + ["next"], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.strip()

    with open(os.path.join(plugin_root, "protocol.md"), encoding="utf-8") as f:
        protocol = f.read()
    cli_path = os.path.join(here, "dispatcher.py").replace("\\", "/")
    ctx = (protocol.replace("{{CLI}}", f'python "{cli_path}"')
           + f"\n\n## Current task board (session {source})\n```\n{board}\n```\n")
    if hints:
        ctx += "\n## Environment\n" + "\n".join(f"- {h}" for h in hints) + "\n"
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart",
                                             "additionalContext": ctx}}))


if __name__ == "__main__":
    main()
