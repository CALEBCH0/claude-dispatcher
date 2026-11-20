# Contracts: splitting a request into tasks that run at once

## Lines and events this topic covers
- `--after T00X` (on `dispatch`/`new`): start now, merge only after T00X. `--depends` is for a task
  that needs T00X's finished work to start at all.
- Worker `STATUS: STUBS`: `dispatcher stubs-done <ID> --commit <STUBS hash> --agent <agent id>
  --worktree <WORKTREE>`, then act on its output.
- Worker `BLOCKED`, `NEEDS: contract`: see "Changing a contract" below.
- `MESSAGE-WORKER <ID>: <msg>`: SendMessage the msg to the worker you spawned for that task.
- `ASK-USER <ID>: needs <res>, held by <IDs>, which can only merge after <ID>`: two linked tasks
  wait on each other's lock. Ask the user; run the `--force` command in the line only on their OK.

A **contract** is the exact function signatures one task implements and other tasks call, with
every input and output described. Both sides code against it at the same time. Callers are
dispatched with `--after <implementer>`: they start now and merge only after the implementer.

## When to split
Split only a request with two or more parts that meet at a few functions or types. Don't split when:
- a function can't be described (inputs, outputs, errors, side effects) without first working out
  how it will be implemented: that guess is likely wrong, and a wrong guess sends both tasks back;
- both parts need to change the same functions, or share state both change (a module-level dict,
  a file both write, the same table);
- the caller can't be tested at all without the real code, and a fake would hide the risky part.
Then dispatch one task, or two with `--depends`.

## Who writes the contract
- You already read the code where the parts meet (earlier in this conversation): write it yourself.
- Otherwise: background `dispatcher:researcher` with the question "Propose a split and contracts
  for <request>, or say it should not be split. Format: `dispatcher protocol contracts`." Reply to
  the user in one line and stay free.

## Always ask before dispatching a split
Show the user the tasks, which task implements and which calls each contract, and the contract
blocks. Dispatch only after their OK. A wrong split is cheap to fix now and expensive later.

## Format
Written in the project's language. The test: a worker who has only this block, and has never seen
the other task, can call or implement the function correctly.

````
## Contract C1
Implemented by: T012. Used by: T013 (calls it from <function, file>).
File: <path>. Only T012 edits it.

```<language>
<types used at the boundary, each field with a comment: what it means, when it has each value>

def name(param: Type, ...) -> ReturnType:
    """<one line: what it does>

    Inputs:
      param: what it is, which parts are read, what empty / None / missing does.
    Output:
      what is returned, field by field if not described above.
    Errors:
      what it raises and when; which failures return a value instead.
    Side effects:
      what it writes or changes (files, state, network), or "none"."""
```

Examples (optional): only cases the descriptions don't settle.
Faking it in callers' tests: how (e.g. monkeypatch X to return Y). Fakes go in test files only.
Left to the implementer: what is NOT fixed (helpers, internals, log format).
````

The contract text is the source of truth: you edit only it. Stub code (typed projects) is
generated from it by the implementing worker.

## Dispatching a split (after the user's OK)
1. `dispatcher new` each task (not `dispatch`: contracts must exist before workers start).
   Callers: `--after <implementer>`.
2. Write each contract to a file; `dispatcher contract add <file> --implementer T012 --callers T013`.
   Add `--stubs` when callers' fast checks (typecheck/compile) would fail on the missing names
   (typed or compiled code; not Python).
3. Act on `next` (START lines). With `--stubs`, callers wait until the implementer reports
   `STATUS: STUBS`: run `dispatcher stubs-done <ID> --commit <STUBS hash> --agent <agent id>
   --worktree <WORKTREE>`, then act on its output (it resumes the implementer and starts callers).
A chain (T012 <- T013 <- T014) is one contract per link; each caller is `--after` only its own implementer.

## Changing a contract
A worker reports `BLOCKED`, `NEEDS: contract` with the change it needs, or the user changes the
design. Show the user the change; on OK write the new block to a file and run `dispatcher contract
set C1 <file>`. Act on what it prints: `MESSAGE-WORKER <ID>: <msg>` = SendMessage the worker you
spawned for that task; `RESUME-WORKER` / `RESPAWN` as usual.
`dispatcher contract show [C1]` lists contracts (or prints one).
