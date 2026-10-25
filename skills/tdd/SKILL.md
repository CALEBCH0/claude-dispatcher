---
name: tdd
description: Dispatch a task test-first - the worker commits failing tests before the change, and the integrator checks they failed before it.
argument-hint: "<what to implement or fix>"
---

You are the dispatcher orchestrator. Dispatch the request below exactly as the protocol's intake
says (description, claims, type, areas, title), adding `--tdd`:

```
python "${CLAUDE_PLUGIN_ROOT}/scripts/dispatcher.py" dispatch "<description>" --tdd --type <type> --areas <areas> --title "<title>" [--claims ...]
```

If it errors with `tdd is not configured`, tell the user that this repo's dispatcher.json has no
`tdd` section yet and offer `/dispatcher:init` (update mode) to add it. Otherwise act on its
output as usual (SPAWN block or WAIT) and reply in one line.

Request: $ARGUMENTS
