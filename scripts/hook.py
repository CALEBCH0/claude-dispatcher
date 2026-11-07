"""Install / remove / inspect the commit-msg hook in this clone (`dispatcher hook ...`).

The hook's code is copied into <git common dir>/dispatcher-hook/ (rules.py + commit_msg.py), so it
keeps working when the plugin moves or updates; `install` again refreshes it. A small sh shim in
the hooks folder runs it. An existing commit-msg hook or a core.hooksPath (husky, pre-commit) is
never overwritten: install prints the line to add to it instead.
"""
import os
import shutil
import stat

import dispatcher as d

HERE = os.path.dirname(os.path.abspath(__file__))
MARK = "# claude-dispatcher commit-msg hook"
SHIM = f"""#!/bin/sh
{MARK} (`dispatcher hook uninstall` removes it)
dir="$(git rev-parse --git-common-dir)/dispatcher-hook"
for py in python3 python; do
  if command -v "$py" >/dev/null 2>&1 && "$py" -c "import sys" >/dev/null 2>&1; then
    exec "$py" "$dir/commit_msg.py" "$1"
  fi
done
echo "dispatcher hook: no python found; commit message not checked" >&2
exit 0
"""


def code_dir(root):
    return os.path.join(d.git_common_dir(root), "dispatcher-hook")


def hook_file(root):
    """-> (path of .git/hooks/commit-msg, or None when core.hooksPath points elsewhere; that path)."""
    custom = d.git(["config", "--get", "core.hooksPath"], root, check=False).stdout.strip()
    if custom:
        return None, custom
    return os.path.join(d.git_common_dir(root), "hooks", "commit-msg"), None


def installed(root):
    path, _ = hook_file(root)
    if not path or not os.path.exists(path) or not os.path.exists(os.path.join(code_dir(root), "commit_msg.py")):
        return False
    with open(path, encoding="utf-8", errors="replace") as f:
        return MARK in f.read()


def hint(root, cfg):
    if cfg.get("commit_hook") and not installed(root):
        return ["This project uses the dispatcher's commit-msg hook, but this clone doesn't have it: run "
                "`dispatcher hook install` (ask the user first)."]
    return []


def install(root):
    code = code_dir(root)
    os.makedirs(code, exist_ok=True)
    for name in ("rules.py", "commit_msg.py"):
        shutil.copyfile(os.path.join(HERE, name), os.path.join(code, name))
    path, custom = hook_file(root)
    call = f'python "{os.path.join(code, "commit_msg.py").replace(os.sep, "/")}" "$1" || exit 1'
    if custom:
        raise SystemExit(f"error: core.hooksPath is set ({custom}); hooks there are yours to manage. Add this line "
                         f"to its commit-msg hook:\n    {call}")
    if os.path.exists(path):
        with open(path, encoding="utf-8", errors="replace") as f:
            if MARK not in f.read():
                raise SystemExit(f"error: {path} already has a commit-msg hook; it was left as it is. Add this "
                                 f"line to it:\n    {call}")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(SHIM)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    print(f"installed commit-msg hook: {path} (code in {code})")


def uninstall(root):
    path, _ = hook_file(root)
    removed = False
    if path and os.path.exists(path):
        with open(path, encoding="utf-8", errors="replace") as f:
            ours = MARK in f.read()
        if ours:
            os.remove(path)
            removed = True
    if os.path.isdir(code_dir(root)):
        shutil.rmtree(code_dir(root), ignore_errors=True)
        removed = True
    print("removed the commit-msg hook" if removed else "not installed; nothing to remove")


def status(root):
    path, custom = hook_file(root)
    if installed(root):
        print(f"installed: {path}")
    elif custom:
        print(f"not installed here (core.hooksPath = {custom}; `dispatcher hook install` prints the line to add)")
    else:
        print("not installed (`dispatcher hook install`)")
