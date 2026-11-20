"""Co-change rules (scripts/rules.py), hand commits (`dispatcher record`, /dispatcher:commit),
`dispatcher submit` (/dispatcher:submit) and the commit-msg hook."""
import datetime
import json
import os
import subprocess
import sys
import unittest

import test_dispatcher as td
from test_dispatcher import Base, git, write

sys.path.insert(0, os.path.join(td.PLUGIN, "scripts"))
import rules  # noqa: E402

TODAY = datetime.date.today().isoformat()
SCHEMA = {"name": "schema-version", "when": ["model/*.kt"], "update": ["Versions.kt", "VERSIONS.md"],
          "checks": [{"file": "Versions.kt", "increment": r"SCHEMA_VERSION = (\d+)", "as": "v"},
                     {"file": "VERSIONS.md", "added_line": r"^\| {v} \|"}],
          "why": "a schema change needs a version bump and a VERSIONS.md row"}
EXPORTS = {"name": "exports", "when": ["schemas/**"], "checks": [{"immutable": "schemas/**"}],
           "why": "exported schemas never change"}


def setUpModule():
    td.setUpModule()


class FakeDiff:
    def __init__(self, changes, old=None, new=None, added=None):
        self.changes, self._old, self._new, self._added = changes, old or {}, new or {}, added or {}

    def changed(self):
        return self.changes

    def old(self, p):
        return self._old.get(p)

    def new(self, p):
        return self._new.get(p)

    def added(self, p):
        return self._added.get(p, [])


def schema_diff(old_v=12, new_v=13, row="| 13 | add email |", bump=True):
    changes = [("M", "model/User.kt")]
    if bump:
        changes += [("M", "Versions.kt"), ("M", "VERSIONS.md")]
    return FakeDiff(changes, old={"Versions.kt": f"SCHEMA_VERSION = {old_v}\n"},
                    new={"Versions.kt": f"SCHEMA_VERSION = {new_v}\n"}, added={"VERSIONS.md": [row]})


class Rules(unittest.TestCase):
    def test_not_fired(self):
        self.assertEqual(rules.evaluate([SCHEMA], FakeDiff([("M", "other.kt")])), ([], []))

    def test_satisfied(self):
        self.assertEqual(rules.evaluate([SCHEMA], schema_diff()), ([], ["schema-version"]))

    def test_forgotten_files(self):
        v, fired = rules.evaluate([SCHEMA], schema_diff(bump=False))
        self.assertEqual(fired, ["schema-version"])
        text = " ".join(v)
        self.assertIn("VERSIONS.md", text)
        self.assertIn("a schema change needs a version bump", text)

    def test_wrong_increment_and_row(self):
        self.assertIn("12 -> 14", " ".join(rules.evaluate([SCHEMA], schema_diff(new_v=14, row="| 14 | x |"))[0]))
        self.assertIn("no new line", " ".join(rules.evaluate([SCHEMA], schema_diff(row="| 12 | x |"))[0]))

    def test_skip(self):
        self.assertEqual(rules.evaluate([SCHEMA], schema_diff(bump=False), skips={"schema-version": "comment"}),
                         ([], ["schema-version"]))

    def test_immutable(self):
        v, _ = rules.evaluate([EXPORTS], FakeDiff([("M", "schemas/12.json"), ("A", "schemas/13.json")]))
        self.assertEqual(len(v), 1)
        self.assertIn("schemas/12.json", v[0])
        self.assertEqual(rules.evaluate([EXPORTS], FakeDiff([("A", "schemas/13.json")]))[0], [])

    def test_task_placeholder_only_when_the_task_is_known(self):
        r = dict(SCHEMA, checks=[{"file": "VERSIONS.md", "added_line": r"^\| \d+ \| .*{task}"}])
        diff = schema_diff(row="| 13 | add email |")
        self.assertEqual(rules.evaluate([r], diff)[0], [])  # hand commit: no ID yet, check skipped
        self.assertTrue(rules.evaluate([r], diff, task="T052")[0])
        self.assertEqual(rules.evaluate([r], schema_diff(row="| 13 | add email (T052) |"), task="T052")[0], [])

    def test_quantifier_braces_are_not_placeholders(self):
        r = dict(SCHEMA, checks=[{"file": "VERSIONS.md", "added_line": r"^\| \d{2} \|"}])
        self.assertEqual(rules.evaluate([r], schema_diff())[0], [])
        self.assertTrue(rules.evaluate([r], schema_diff(row="| 7 | x |"))[0])

    def test_validate(self):
        self.assertEqual(rules.validate_rules([SCHEMA, EXPORTS]), [])
        bad = {
            "name": [{"when": ["a"]}],
            "when": [{"name": "x", "when": []}],
            "duplicate": [{"name": "x", "when": ["a"]}, {"name": "x", "when": ["b"]}],
            "group": [{"name": "x", "when": ["a"], "checks": [{"file": "f", "increment": "V = \\d+"}]}],
            "regex": [{"name": "x", "when": ["a"], "checks": [{"file": "f", "added_line": "("}]}],
            "one of": [{"name": "x", "when": ["a"], "checks": [{"file": "f", "grow": "x"}]}],
            "file": [{"name": "x", "when": ["a"], "checks": [{"added_line": "x"}]}],
        }
        for word, rs in bad.items():
            self.assertIn(word, " ".join(rules.validate_rules(rs)), word)
        self.assertTrue(rules.validate_rules({"name": "x"}))

    def test_subjects(self):
        ok = ["fix(core): end sessions", "feat: add x", "chore(release): 0.4.0", "Merge branch 'x'",
              'Revert "fix(core): y"', "fixup! fix(core): y"]
        for s in ok:
            self.assertEqual(rules.subject_problems(s, ["core"]), [], s)
        self.assertIn("type(area): summary", " ".join(rules.subject_problems("update stuff", [])))
        self.assertIn("unknown area ui", " ".join(rules.subject_problems("fix(ui): x", ["core"])))
        self.assertEqual(rules.subject_problems("fix(ui): x", []), [])  # no areas configured: any

    def test_trailers(self):
        msg = "fix(core): x\n\nbody\n\nTask: T052\nRule-skip: schema-version: comment-only edit\n"
        self.assertEqual(rules.rule_skips(msg), {"schema-version": "comment-only edit"})
        self.assertEqual(rules.trailer(msg, "Task"), "T052")
        self.assertIsNone(rules.trailer("fix: x", "Task"))


class Project(Base):
    CONFIG = {"documentation": {"backlog": "docs/BACKLOG.md", "rules": [SCHEMA]}, "areas": ["core", "model"]}

    def setUp(self):
        super().setUp()
        write(os.path.join(self.root, "Versions.kt"), "SCHEMA_VERSION = 12\n")
        write(os.path.join(self.root, "VERSIONS.md"), "| 12 | first |\n")
        write(os.path.join(self.root, "model", "User.kt"), "class User\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "seed")

    def bump(self, base):
        write(os.path.join(base, "model", "User.kt"), "class User(val email: String)\n")
        write(os.path.join(base, "Versions.kt"), "SCHEMA_VERSION = 13\n")
        write(os.path.join(base, "VERSIONS.md"), "| 12 | first |\n| 13 | add email |\n")

    def last_history(self):
        with open(os.path.join(self.root, ".claude", "history.jsonl"), encoding="utf-8") as f:
            return json.loads(f.read().splitlines()[-1])


class IntegrateRules(Project):
    def run_task(self, files, message=None):
        self.cli("dispatch", "x", "--no-qc", "--areas", "model")
        wt = self.fake_worker("T001", files)
        if message:
            git(wt, "commit", "--amend", "-qm", message)
        self.cli("worker-done", "T001", "--agent", "a1", "--worktree", wt)
        return self.cli("integrate", "T001", code=None)

    def test_forgotten_bump_goes_back(self):
        out = self.run_task({"model/User.kt": "class User(val email: String)\n"})
        self.assertIn("NEEDS_FIX T001", out)
        self.assertIn("a schema change needs a version bump", out)

    def test_bump_and_row_merge(self):
        out = self.run_task({"model/User.kt": "class User(val e: String)\n", "Versions.kt": "SCHEMA_VERSION = 13\n",
                             "VERSIONS.md": "| 12 | first |\n| 13 | add email |\n"})
        self.assertIn("DONE T001", out)

    def test_rule_skip_trailer_is_kept_in_the_merged_commit(self):
        out = self.run_task({"model/User.kt": "class User // doc\n"},
                            "docs(model): comment\n\nRule-skip: schema-version: comment-only edit\nTask: T001")
        self.assertIn("DONE T001", out)
        self.assertIn("Rule-skip: schema-version: comment-only edit", git(self.root, "log", "-1", "--format=%B"))
        self.assertEqual(self.last_history()["rule_skips"], {"schema-version": "comment-only edit"})

    def test_brief_lists_rules(self):
        self.cli("dispatch", "x")
        brief = self.cli("brief", "T001")
        for word in ("schema-version", "a schema change needs a version bump", "Rule-skip:", "go up by exactly 1"):
            self.assertIn(word, brief)

    def test_bad_rules_config(self):
        self.set_config(documentation={"rules": [{"name": "x"}]})
        self.assertIn("documentation.rules", self.cli("status", code=1))


class Record(Project):
    def frag(self, text):
        p = os.path.join(self.root, ".claude", "runtime", "frag.md")
        write(p, text)
        return p

    def test_records_a_hand_commit(self):
        write(os.path.join(self.root, "f.txt"), "fixed\n")
        out = self.cli("record", "--title", "end sessions at screen off", "--type", "fix", "--areas", "core",
                       "--fragment", self.frag("Fixed [major]: sessions end at screen off\n  Why: no receiver\n"),
                       "f.txt")
        self.assertIn("RECORDED T001: fix(core): end sessions at screen off", out)
        self.assertEqual(git(self.root, "log", "-1", "--format=%s"), "fix(core): end sessions at screen off")
        self.assertIn("Task: T001", git(self.root, "log", "-1", "--format=%B"))
        log = git(self.root, "show", "HEAD:CHANGELOG.md")
        self.assertIn(f"- `core` `major` sessions end at screen off (T001, {TODAY})\n  - Why: no receiver", log)
        h = self.last_history()
        self.assertEqual((h["task"], h["origin"]), ("T001", "commit"))
        self.assertEqual(self.board()["tasks"]["T001"]["status"], "DONE")
        self.assertEqual(git(self.root, "status", "--porcelain"), "")
        self.assertIn("T002", self.cli("new", "next"))  # the counter moved on

    def test_backlog_entry_removed(self):
        write(os.path.join(self.root, "f.txt"), "b\n")
        self.cli("record", "--title", "do thing", "--type", "feature", "--areas", "core", "--backlog", "B001", "f.txt")
        self.assertNotIn("B001", git(self.root, "show", "HEAD:docs/BACKLOG.md"))
        self.assertIn("Backlog: B001", git(self.root, "log", "-1", "--format=%B"))

    def test_rules_apply_and_failure_leaves_the_index_alone(self):
        write(os.path.join(self.root, "model", "User.kt"), "class User(val e: String)\n")
        out = self.cli("record", "--title", "add email", "--type", "feature", "--areas", "model",
                       "model/User.kt", code=1)
        self.assertIn("a schema change needs a version bump", out)
        self.assertEqual(git(self.root, "diff", "--cached", "--name-only"), "")
        self.assertIn("model/User.kt", git(self.root, "status", "--porcelain"))
        self.bump(self.root)
        self.assertIn("RECORDED T", self.cli("record", "--title", "add email", "--type", "feature", "--areas",
                                             "model", "model/User.kt", "Versions.kt", "VERSIONS.md"))

    def test_rule_skip_flag(self):
        write(os.path.join(self.root, "model", "User.kt"), "class User // doc\n")
        self.cli("record", "--title", "comment", "--type", "docs", "--areas", "model",
                 "--rule-skip", "schema-version: comment-only edit", "model/User.kt")
        self.assertIn("Rule-skip: schema-version: comment-only edit", git(self.root, "log", "-1", "--format=%B"))

    def test_dry_run_changes_nothing(self):
        write(os.path.join(self.root, "f.txt"), "x\n")
        head = git(self.root, "rev-parse", "HEAD")
        out = self.cli("record", "--dry-run", "--title", "t", "--type", "fix", "--areas", "core", "f.txt")
        self.assertIn("OK fix(core): t", out)
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.root, "diff", "--cached", "--name-only"), "")
        self.assertNotIn("T001", json.dumps(self.board()) if os.path.exists(
            os.path.join(self.root, ".claude", "runtime", "tasks.json")) else "")

    def test_refusals(self):
        self.assertIn("no changes", self.cli("record", "--title", "t", "--type", "fix", "f.txt", code=1))
        write(os.path.join(self.root, "f.txt"), "x\n")
        write(os.path.join(self.root, "g.txt"), "g\n")
        git(self.root, "add", "g.txt")
        self.assertIn("g.txt", self.cli("record", "--title", "t", "--type", "fix", "f.txt", code=1))
        self.assertEqual(git(self.root, "diff", "--cached", "--name-only"), "g.txt")  # untouched
        git(self.root, "reset", "-q")
        write(os.path.join(self.root, "CHANGELOG.md"), "# Changelog\n")
        self.assertIn("only the dispatcher writes", self.cli("record", "--title", "t", "--type", "fix",
                                                             "CHANGELOG.md", code=1))
        self.assertIn("unknown area", self.cli("record", "--title", "t", "--type", "fix", "--areas", "ui",
                                               "f.txt", code=1))

    def test_locked_resource_needs_allow_locked(self):
        self.cli("dispatch", "migrate", "--claims", "db")
        write(os.path.join(self.root, "db", "x.sql"), "create\n")
        out = self.cli("record", "--title", "t", "--type", "fix", "db/x.sql", code=1)
        self.assertIn("db held by T001", out)
        out = self.cli("record", "--title", "t", "--type", "fix", "--allow-locked", "db/x.sql")
        self.assertIn("RECORDED T002", out)
        self.assertIn("WARNING", out)

    def test_refuses_while_integrating(self):
        self.cli("dispatch", "x")
        self.cli("set", "T001", "status=INTEGRATING")
        write(os.path.join(self.root, "f.txt"), "x\n")
        self.assertIn("integrating", self.cli("record", "--title", "t", "--type", "fix", "f.txt", code=1))


class Submit(Project):
    def test_moves_changes_to_a_task_branch_and_runs_the_pipeline(self):
        write(os.path.join(self.root, "f.txt"), "better\n")
        write(os.path.join(self.root, "n.txt"), "new\n")
        out = self.cli("submit", "make f better. Why: it was slow", "--title", "improve f", "--type", "perf",
                       "--areas", "core", "--files", "f.txt", "n.txt")
        self.assertIn("SUBMITTED T001", out)
        self.assertIn("SPAWN worker T001", out)
        self.assertEqual(git(self.root, "status", "--porcelain"), "")  # the checkout gave the changes up
        self.assertEqual(git(self.root, "show", "dispatch/T001:f.txt"), "better")
        self.assertEqual(git(self.root, "show", "dispatch/T001:n.txt"), "new")
        brief = self.cli("brief", "T001")
        self.assertIn("## Submitted change", brief)
        self.assertIn("git checkout dispatch/T001", brief)
        t = self.board()["tasks"]["T001"]
        self.assertEqual((t["qc"], t["tdd"], t["origin"]), (True, False, "submit"))
        # the worker continues on the branch (docs + fragment), then review and merge as usual
        wt = os.path.join(self.root, ".claude", "worktrees", "agent-sub")
        git(self.root, "worktree", "add", "-q", wt, "-b", "worktree-agent-sub")
        git(wt, "checkout", "-q", "dispatch/T001")
        write(os.path.join(wt, ".changes", "T001.md"), "Changed [perf]: f is faster\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-qm", "docs(core): changelog\n\nTask: T001")
        self.assertIn("T001 REVIEW", self.cli("worker-done", "T001", "--agent", "a1", "--worktree", wt))
        self.cli("review", "T001", "pass")
        self.assertIn("DONE T001", self.cli("integrate", "T001"))
        self.assertEqual(git(self.root, "show", "main:f.txt"), "better")
        self.assertEqual(self.last_history()["origin"], "submit")

    def test_claims_the_resources_its_files_touch_and_waits_for_them(self):
        self.cli("dispatch", "migrate", "--claims", "db")
        write(os.path.join(self.root, "db", "x.sql"), "create\n")
        out = self.cli("submit", "add table", "--title", "add table", "--type", "feature", "--files", "db/x.sql")
        self.assertIn("WAIT", out)
        self.assertEqual(self.board()["tasks"]["T002"]["claims"], ["db"])
        self.assertEqual(git(self.root, "status", "--porcelain"), "")
        self.assertEqual(git(self.root, "show", "dispatch/T002:db/x.sql"), "create")

    def test_refusals(self):
        self.assertIn("no changes", self.cli("submit", "x", "--title", "t", "--files", "f.txt", code=1))

    def test_folders_become_their_changed_files(self):
        write(os.path.join(self.root, "lib", "x.txt"), "x\n")
        git(self.root, "add", "lib")
        git(self.root, "commit", "-qm", "lib")
        write(os.path.join(self.root, "lib", "x.txt"), "x2\n")         # tracked folder: a change...
        write(os.path.join(self.root, "lib", "y.txt"), "new\n")        # ...and a new file in it
        write(os.path.join(self.root, "pkg", "sub", "b.txt"), "b\n")   # a folder git doesn't track yet
        out = self.cli("submit", "add things", "--title", "add things", "--type", "feature", "--files", "lib", "pkg")
        self.assertIn("SUBMITTED T001: 3 file(s)", out)
        self.assertEqual(git(self.root, "status", "--porcelain", "--untracked-files=all"), "")
        self.assertEqual(git(self.root, "show", "dispatch/T001:lib/x.txt"), "x2")
        self.assertEqual(git(self.root, "show", "dispatch/T001:lib/y.txt"), "new")
        self.assertEqual(git(self.root, "show", "dispatch/T001:pkg/sub/b.txt"), "b")


def commit(cwd, msg):
    return subprocess.run(["git", "commit", "-q", "-m", msg], cwd=cwd, env=td.ENV, capture_output=True,
                          text=True, encoding="utf-8")


class Hook(Project):
    def test_install_checks_and_uninstall(self):
        self.assertIn("installed", self.cli("hook", "install"))
        self.assertIn("installed", self.cli("hook", "status"))
        write(os.path.join(self.root, "f.txt"), "1\n")
        git(self.root, "add", "f.txt")
        r = commit(self.root, "update stuff")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("type(area): summary", r.stderr)
        r = commit(self.root, "fix(core): tweak f")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("/dispatcher:commit", r.stderr)  # not recorded: a reminder, not a block
        write(os.path.join(self.root, "model", "User.kt"), "class User // doc\n")
        git(self.root, "add", "-A")
        r = commit(self.root, "docs(model): comment")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("a schema change needs a version bump", r.stderr)
        r = commit(self.root, "docs(model): comment\n\nRule-skip: schema-version: comment-only edit")
        self.assertEqual(r.returncode, 0, r.stderr)
        write(os.path.join(self.root, "CHANGELOG.md"), "# Changelog\n")
        git(self.root, "add", "-A")
        r = commit(self.root, "docs(core): changelog")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("CHANGELOG.md", r.stderr)
        git(self.root, "reset", "-q")
        os.remove(os.path.join(self.root, "CHANGELOG.md"))
        self.assertIn("removed", self.cli("hook", "uninstall"))
        self.assertIn("not installed", self.cli("hook", "status"))
        self.assertEqual(commit(self.root, "anything").returncode, 1)  # nothing staged; no hook involved

    def test_dispatcher_commits_pass_the_hook(self):
        self.cli("hook", "install")
        write(os.path.join(self.root, "f.txt"), "x\n")
        self.assertIn("RECORDED", self.cli("record", "--title", "t", "--type", "fix", "--areas", "core",
                                           "--fragment", self.frag_path("Fixed: f\n"), "f.txt"))

    def frag_path(self, text):
        p = os.path.join(self.root, ".claude", "runtime", "frag.md")
        write(p, text)
        return p

    def test_never_overwrites_a_foreign_hook(self):
        write(os.path.join(self.root, ".git", "hooks", "commit-msg"), "#!/bin/sh\nexit 0\n")
        out = self.cli("hook", "install", code=1)
        self.assertIn("already has a commit-msg hook", out)
        self.assertIn("commit_msg.py", out)  # the line to add to it
        with open(os.path.join(self.root, ".git", "hooks", "commit-msg"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "#!/bin/sh\nexit 0\n")

    def test_session_start_reminds_when_opted_in_but_missing(self):
        self.set_config(commit_hook=True)
        self.assertIn("dispatcher hook install", self.hook(self.root))
        self.cli("hook", "install")
        self.assertNotIn("dispatcher hook install", self.hook(self.root))


if __name__ == "__main__":
    unittest.main()
