---
name: status
description: Show the dispatcher task board - running, queued, blocked and integrating tasks, held locks, and what should happen next.
---

Run both and summarize for the user in a few lines (group by status; call out anything
needing their attention: BLOCKED, NEEDS_FIX, INTERRUPTED, review BLOCK, READY (awaiting approval),
`mode: PAUSED`, dirty checkout; mention
the `checkout:` line's branch/target, other dispatchers' active tasks, `peers:` and `mail:` lines):

```
python "${CLAUDE_PLUGIN_ROOT}/scripts/dispatcher.py" status
python "${CLAUDE_PLUGIN_ROOT}/scripts/dispatcher.py" next
```

If you are the orchestrator, act on the `next` items per the dispatcher protocol.
