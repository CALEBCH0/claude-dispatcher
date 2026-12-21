# Contracts: splitting a request into tasks that run at once

## Lines and events this topic covers
- `--after T00X` (on `dispatch`/`new`): start now, merge only after T00X. `--depends` is for a task
  that needs T00X's finished work to start at all: it starts on T00X's branch once T00X's worker is
  done (stacked), not after the merge.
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
Then dispatch one task, or two with `--depends` (the second starts on the first's finished branch).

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
  It must work while the implementer's new modules and names don't exist yet: a top-level import
  of them fails when tests are collected. Name the seam (the function passed in, or imported inside
  the function that uses it), or use `--stubs`.
Left to the implementer: what is NOT fixed (helpers, internals, log format).
````

The contract text is the source of truth: you edit only it. Stub code (typed projects) is
generated from it by the implementing worker.

## Dispatching a split (after the user's OK)
1. `dispatcher new` each task (not `dispatch`: contracts must exist before workers start).
   Callers: `--after <implementer>`.
2. Write each contract to a file; `dispatcher contract add <file> --implementer T012 --callers T013`.
   Add `--stubs` when callers can't load without the missing names: typed or compiled code, or
   Python that must import a new module or name at module level.
   The contract itself makes each caller merge after the implementer; no `--after` needed.
3. Act on `next` (START lines). With `--stubs`, callers wait until the implementer reports
   `STATUS: STUBS`: run `dispatcher stubs-done <ID> --commit <STUBS hash> --agent <agent id>
   --worktree <WORKTREE>`, then act on its output (it resumes the implementer and starts callers).
   `--stubs` is refused once the implementer has started, and when a caller would need two
   unrelated stub commits (only a chain stacks them). Callers wait for stubs of the contract's
   current version; once the implementer has merged they start from the target without stubs.
   A test-first implementer commits stubs, then the failing tests, then the change.
   In a chain (T013 calls T012's stubs and publishes its own), new T012 stubs move T013 first;
   T013 reports `STATUS: STUBS` again, and only then do T013's callers move.
A chain (T012 <- T013 <- T014) is one contract per link; each caller is `--after` only its own implementer.

## Changing a contract
A worker reports `BLOCKED`, `NEEDS: contract` with the change it needs, or the user changes the
design. Show the user the change; on OK write the new block to a file and run `dispatcher contract
set C1 <file>` (refused while an affected task is integrating: retry after). Act on what it prints:
`MESSAGE-WORKER <ID>: <msg>` = SendMessage the worker you spawned for that task; `RESUME-WORKER` /
`RESPAWN` as usual. A task sent back this way is reviewed again in a new round: record verdicts
with `dispatcher review <ID> <verdict> --round <ROUND from the report>`; an older round's verdict is
refused, so ignore it.

## Dropping a contract link
A caller merges after its contract's implementer until `dispatcher contract detach C1 T013`
(editing `after=` doesn't remove it). Use it when the implementer was cancelled and the user
wants the caller to go on without it.
`dispatcher contract show [C1]` lists contracts (or prints one).
