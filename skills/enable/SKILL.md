---
name: enable
description: Turn dispatcher mode back on in this checkout after /dispatcher:disable, and make this session the orchestrator.
disable-model-invocation: true
---

1. Run:
   ```
   python "${CLAUDE_PLUGIN_ROOT}/scripts/dispatcher.py" enable
   python "${CLAUDE_PLUGIN_ROOT}/scripts/dispatcher.py" protocol
   python "${CLAUDE_PLUGIN_ROOT}/scripts/dispatcher.py" status
   python "${CLAUDE_PLUGIN_ROOT}/scripts/dispatcher.py" next
   ```
   If `enable` errors with "no dispatcher config", this repo was never set up: offer
   `/dispatcher:init` instead and stop.
2. From here on you are the orchestrator: follow the printed protocol for the rest of the session.
3. If `git status` shows uncommitted changes made while it was off, tell the user that workers
   won't see them until they are committed.
4. Summarize the board in a few lines (as `/dispatcher:status` would) and act on the `next` items.
