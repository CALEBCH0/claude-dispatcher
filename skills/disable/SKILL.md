---
name: disable
description: Turn dispatcher mode off in this checkout so this and future sessions work as normal sessions. The task board is kept.
disable-model-invocation: true
---

1. Run:
   ```
   python "${CLAUDE_PLUGIN_ROOT}/scripts/dispatcher.py" disable
   ```
2. If it refuses because tasks still have a live worker, reviewer or integration, tell the user
   which ones and ask: wait for them, or disable anyway. Only on "anyway", rerun with `--force`.
3. Otherwise do what it prints: from here on, ignore the dispatcher protocol earlier in this
   conversation and work as a normal session. Tell the user in one line that dispatcher mode is
   off, the board is kept, and `/dispatcher:enable` turns it back on.
