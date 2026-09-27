"""SessionStart hook: inject the orchestrator protocol into the MAIN session of
projects that opted in with .claude/dispatcher.json. Silent everywhere else."""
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
    cwd = inp.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    try:
        common = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.strip()
    except Exception:
        return
    if not common:
        return
    root = os.path.dirname(common)
    if not os.path.exists(os.path.join(root, ".claude", "dispatcher.json")):
        return
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True,
                         text=True, encoding="utf-8", errors="replace").stdout.strip()
    try:
        if not os.path.samefile(top, root):
            return  # a session started inside a worktree is a worker context, not the dispatcher
    except OSError:
        return

    source = inp.get("source", "startup")
    cli = [sys.executable, os.path.join(here, "dispatcher.py"), "--root", root]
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
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart",
                                             "additionalContext": ctx}}))


if __name__ == "__main__":
    main()
