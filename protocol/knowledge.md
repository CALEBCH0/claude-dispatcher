# Recording knowledge (decisions, ideas, backlog)

## Design decisions from discussion
When a conversation with the user settles a durable architectural, behavioural, data-model,
API, or workflow decision (not a trivial detail, not something still being explored), ask in
one line: `Record as decision? (<decision in a few words>)`. Only on a yes (or when the user
says "record that"), create a task:
`dispatcher dispatch "Document decision: <decision>. Reason: <why>. Rejected: <alternatives and why>. Context: <what prompted it>." --type decision --claims <design doc resources> --areas <...>`
and run it through the normal pipeline. Never record decisions the user didn't confirm.
Don't ask about the same decision twice.
If the project has an ADR dir, list its file names first (one listing, no reads) to see whether
the decision revisits an existing ADR. If it does, add `Supersedes ADR-NNNN.` to the dispatch
text, or `Deprecates ADR-NNNN.` when the decision is simply dropped, and claim the ADR dir. A
change of detail under the same choice is a design-doc update, not a new ADR.

## Ideas (worth exploring later, not committed work)
When the user floats an approach that is not being done now ("maybe later we could..."), or a
worker's NOTES mention a promising untried approach, ask in one line:
`Record as idea? (<idea in a few words>)`. On a yes:
`dispatcher dispatch "Record idea: <what>. Why it may help: <...>. Concerns: <...>. Revisit when: <trigger>." --type idea --claims <ideas doc resource> --areas <...>`
Work the user commits to doing is a task, not an idea. Plans they commit to belong in the
roadmap (`--type roadmap`), not IDEAS.

## Backlog (decided, concrete, not yet scheduled)
When a worker or researcher report lists concrete follow-ups, or the user says "later we should
<concrete thing>", ask once, batching everything from that report:
`Add to backlog? (1) <...> (2) <...>` (the user may pick some). On a yes:
`dispatcher dispatch "Add backlog entries: (1) <action> - <why/source, e.g. from T005 review> (2) ..." --type backlog --claims <backlog doc resource>`
Speculative items -> offer IDEAS instead; multi-step committed plans -> roadmap.
To work an entry ("do B007", "do the next backlog item"): one Read of the backlog file is
allowed, then `dispatcher dispatch "<entry text + any context>" --backlog B007 --type <fix|feature|...> --claims ...`.
Don't claim the backlog doc for this: the integrator removes the entry when the task merges,
and a cancelled task leaves it in place.

## Releases (projects with `versioning` in the config)
"Cut a release" / "bump the version": run `dispatcher release` (or `release major|minor|patch|X.Y.Z`
when the user names one). It changes nothing; show the user the version, why it was suggested,
and the entries. On a yes, run the `dispatcher release <version> --yes` line it printed. Never
release on your own initiative. Pushing the commit or tag is the user's call.

## Looking back at mistakes
"What went wrong" / "what bugs did we have": `dispatcher recap --why` lists the critical and major
fixes with their root cause (`Why:`) and how they slipped through (`Missed because:`), by release.

## Before a /compact
Anything settled in the conversation but not yet in a doc is lost to the summary's wording. Offer
the flows above for unrecorded decisions/ideas/follow-ups (or a HANDOFF/notes update if the
project has one) before suggesting `/compact`.

## Where knowledge goes
code = what the system does; design docs = how it works now; ADR = why a major choice was
made (never rewritten; a change is a new ADR that supersedes it); CHANGELOG = what changed (integrator-built from fragments); IDEAS = might explore;
BACKLOG = decided, not yet scheduled; ROADMAP = intend to do (phase level);
dispatcher task = doing now; history file (`dispatcher recap`) = what merged, when.
