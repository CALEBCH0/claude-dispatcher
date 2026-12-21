"""End-to-end tests: each test builds throwaway git repos and drives the CLI like the orchestrator.
Stdlib only. Run from the plugin root:  python -m unittest discover tests"""
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
CLI = os.path.join(PLUGIN, "scripts", "dispatcher.py")
HOOK = os.path.join(PLUGIN, "scripts", "session_start.py")
ENV = {}


def setUpModule():
    # Isolate git from the user's config (signing, hooks, autocrlf) and the session's project dir.
    d = os.path.realpath(tempfile.mkdtemp())
    gc = os.path.join(d, "gitconfig")
    with open(gc, "w") as f:
        f.write("[user]\n\tname = t\n\temail = t@t\n[init]\n\tdefaultBranch = main\n"
                "[core]\n\tautocrlf = false\n[commit]\n\tgpgsign = false\n")
    ENV.update(os.environ, GIT_CONFIG_GLOBAL=gc, GIT_CONFIG_NOSYSTEM="1")
    ENV.pop("CLAUDE_PROJECT_DIR", None)


def rmtree(p):
    for base, _, files in os.walk(p):
        for f in files:
            try:
                os.chmod(os.path.join(base, f), stat.S_IWRITE)
            except OSError:
                pass
    shutil.rmtree(p, ignore_errors=True)


def git(cwd, *args):
    r = subprocess.run(["git", *args], cwd=cwd, env=ENV, capture_output=True, text=True)
    if r.returncode:
        raise AssertionError(f"git {args} failed: {r.stderr}")
    return r.stdout.strip()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


class Base(unittest.TestCase):
    CONFIG = {}

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(rmtree, self.tmp)
        self.root = os.path.join(self.tmp, "repo")
        os.makedirs(self.root)
        git(self.root, "init", "-q")
        cfg = {"commands": {}, "exclusive_resources": {"db": {"paths": ["db/**"]}},
               "documentation": {"backlog": "docs/BACKLOG.md"}}
        cfg.update(self.CONFIG)
        write(os.path.join(self.root, ".claude", "dispatcher.json"), json.dumps(cfg))
        write(os.path.join(self.root, ".gitignore"), ".claude/runtime/\n.claude/worktrees/\n")
        write(os.path.join(self.root, "docs", "BACKLOG.md"), "- **B001** [core] do thing - why\n")
        write(os.path.join(self.root, "f.txt"), "a\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "init")
        self.agents = 0

    def cli(self, *args, cwd=None, code=0):
        r = subprocess.run([sys.executable, CLI, *args], cwd=cwd or self.root, env=ENV,
                           capture_output=True, text=True, encoding="utf-8")
        if code is not None:
            self.assertEqual(r.returncode, code, f"{args}\nstdout:\n{r.stdout}\nstderr:\n{r.stderr}")
        return r.stdout + r.stderr

    def hook(self, cwd, source="startup", **extra):
        r = subprocess.run([sys.executable, HOOK], input=json.dumps({"cwd": cwd, "source": source, **extra}),
                           env=ENV, capture_output=True, text=True, encoding="utf-8")
        return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout.strip() else None

    def board(self, root=None):
        with open(os.path.join(root or self.root, ".claude", "runtime", "tasks.json"), encoding="utf-8") as f:
            return json.load(f)

    def fake_worker(self, tid, files, root=None):
        """What a worker does: its own checkout under .claude/worktrees, the task branch at the
        recorded base, a commit. Returns the worktree path."""
        root = root or self.root
        self.agents += 1
        wt = os.path.join(root, ".claude", "worktrees", f"agent-{tid}-{self.agents}")
        t = self.board(root)["tasks"][tid]
        git(root, "worktree", "add", "-q", wt, "-b", f"worktree-agent-{tid}-{self.agents}")
        git(wt, "checkout", "-qB", t["branch"], t["base_commit"])
        for name, text in files.items():
            write(os.path.join(wt, name), text)
        git(wt, "add", "-A")
        git(wt, "commit", "-qm", f"feat(core): {tid}")
        return wt

    def commit_main(self, name, text, root=None):
        write(os.path.join(root or self.root, name), text)
        git(root or self.root, "commit", "-qam", f"main {name}")

    def set_config(self, root=None, **kv):
        p = os.path.join(root or self.root, ".claude", "dispatcher.json")
        with open(p, encoding="utf-8") as f:
            cfg = json.load(f)
        cfg.update(kv)
        write(p, json.dumps(cfg))

    def set_local(self, root=None, **kv):
        write(os.path.join(root or self.root, ".claude", "dispatcher.local.json"), json.dumps(kv))


class Spawn(Base):
    def test_dispatch_prints_spawn_and_writes_brief_file(self):
        out = self.cli("dispatch", "add feature x", "--title", "add x")
        self.assertIn("OK T001 RUNNING", out)
        self.assertIn("SPAWN worker T001 model=sonnet", out)
        self.assertNotIn("## Validation budget", out)  # the brief stays out of the orchestrator
        brief = os.path.join(self.root, ".claude", "runtime", "briefs", "T001.md")
        with open(brief, encoding="utf-8") as f:
            text = f.read()
        self.assertIn("## Branch check", text)
        self.assertIn("add feature x", text)

    def test_old_protocol_gets_pointer_after_brief_marker(self):
        out = self.cli("dispatch", "x")
        after = out.split("BRIEF (pass verbatim to dispatcher:worker)", 1)[1]
        self.assertIn("Your brief:", after)
        self.assertIn("brief T001", after)  # fallback command
        self.cli("new", "y")
        self.cli("start", "T002")
        self.assertIn("# Dispatcher task T002", self.cli("brief", "T002"))

    def test_models_by_type_hard_and_inherit(self):
        self.assertIn("model=haiku", self.cli("new", "n", "--type", "idea"))
        self.assertIn("model=sonnet", self.cli("new", "n", "--type", "feature,backlog"))
        self.assertIn("model=opus", self.cli("new", "n", "--hard"))
        self.set_config(models={"worker": None})
        self.assertIn("model=inherit", self.cli("new", "n"))
        self.set_config(models={"worker": "gpt"})
        self.assertIn("models.worker must be one of", self.cli("new", "n", code=1))


class Lifecycle(Base):
    def test_review_revise_pass_integrate(self):
        self.cli("dispatch", "x", "--title", "add x", "--areas", "core")
        wt = self.fake_worker("T001", {"x.txt": "x\n"})
        out = self.cli("worker-done", "T001", "--agent", "a1", "--worktree", wt, "--orig-branch", "o")
        self.assertIn("T001 REVIEW", out)
        self.assertIn("SPAWN reviewer T001 model=sonnet", out)
        self.assertEqual(out.count("SPAWN reviewer"), 1, "next: block must not repeat the spawn")
        out = self.cli("review", "T001", "revise", "fix it")
        self.assertIn("RESUME-WORKER a1 T001: fix it", out)
        self.assertEqual(self.board()["tasks"]["T001"]["status"], "RUNNING")
        self.cli("worker-done", "T001", "--agent", "a1", "--worktree", wt)
        out = self.cli("review", "T001", "pass")
        self.assertIn("T001 READY", out)
        self.assertIn("INTEGRATE T001", out)
        out = self.cli("integrate", "T001")
        self.assertIn("DONE T001", out)
        self.assertEqual(git(self.root, "show", "main:x.txt"), "x")
        self.assertFalse(os.path.exists(os.path.join(self.root, ".claude", "runtime", "briefs", "T001.md")))
        self.assertEqual(self.board()["merged_since_mark"], 1)
        self.assertIn("add x", self.cli("recap"))

    def test_no_qc_goes_straight_to_ready(self):
        self.cli("dispatch", "x", "--no-qc")
        wt = self.fake_worker("T001", {"x.txt": "x\n"})
        out = self.cli("worker-done", "T001", "--agent", "a1", "--worktree", wt)
        self.assertIn("T001 READY", out)
        self.assertNotIn("SPAWN reviewer", out)

    def test_review_block_and_bad_states(self):
        self.cli("dispatch", "x")
        self.cli("new", "queued")
        self.assertIn("expected REVIEW", self.cli("review", "T001", "pass", code=1))
        self.assertIn("expected RUNNING", self.cli("worker-done", "T002", "--agent", "a", "--worktree", "w", code=1))
        wt = self.fake_worker("T001", {"x.txt": "x\n"})
        self.cli("worker-done", "T001", "--agent", "a1", "--worktree", wt)
        self.assertIn("revise needs the issues", self.cli("review", "T001", "revise", code=1))
        self.assertIn("ASK-USER T001", self.cli("review", "T001", "block", "user must decide"))
        self.assertEqual(self.board()["tasks"]["T001"]["status"], "REVIEW")

    def test_conflicts_escalate_to_hard_model(self):
        self.cli("dispatch", "x", "--no-qc")
        wt = self.fake_worker("T001", {"f.txt": "worker\n"})
        self.commit_main("f.txt", "main1\n")
        out = self.cli("worker-done", "T001", "--agent", "a1", "--worktree", wt)
        self.assertIn("CONFLICT T001", out)
        self.assertIn("RESUME-WORKER a1 T001", out)
        self.commit_main("f.txt", "main2\n")
        out = self.cli("worker-done", "T001", "--agent", "a1", "--worktree", wt)
        self.assertIn("RESPAWN T001 (escalated to opus)", out)
        self.assertNotIn("RESUME T001", out)  # next: block must not repeat it
        out = self.cli("respawn", "T001")
        self.assertIn("SPAWN worker T001 model=opus", out)
        self.assertTrue(self.board()["tasks"]["T001"]["resume"])

    def test_restart_respawns_worker_and_reviewer(self):
        self.cli("dispatch", "x")
        self.cli("dispatch", "y")
        wt = self.fake_worker("T002", {"y.txt": "y\n"})
        self.cli("worker-done", "T002", "--agent", "a2", "--worktree", wt)
        self.cli("set", "T002", "reviewer=r2")
        self.cli("reconcile", "--source", "startup")
        out = self.cli("next")
        self.assertIn("RESUME T001 (INTERRUPTED): run `dispatcher respawn T001`", out)
        self.assertIn("SPAWN reviewer T002", out)


class StoppedIntegration(Base):
    """A merge that stops partway must not leave its changelog commit on the task branch: the next
    attempt would refuse it as a worker edit of CHANGELOG.md."""

    def _ready_task(self):
        write(os.path.join(self.root, "CHANGELOG.md"), "# Changelog\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "changelog")
        self.cli("dispatch", "x", "--title", "add x", "--no-qc", "--areas", "core")
        wt = self.fake_worker("T001", {"x.txt": "x\n", ".changes/T001.md": "- Added: add x\n"})
        self.cli("worker-done", "T001", "--agent", "a1", "--worktree", wt)
        return wt

    def test_merge_killed_during_checks_is_undone_and_retried(self):
        # The check sleeps only on its first run, so the test can kill that run and the retry passes.
        marker = os.path.join(self.tmp, "checks-started").replace("\\", "/")
        run = (f'"{sys.executable}" -c "import os,sys,time; p=sys.argv[1]; first=not os.path.exists(p); '
               f"open(p,'a').close(); time.sleep(60 if first else 0)\" \"{marker}\"")
        self.set_config(commands={"integration_check": [{"cwd": ".", "run": run, "timeout": 120}]})
        wt = self._ready_task()

        p = subprocess.Popen([sys.executable, CLI, "integrate", "T001"], cwd=self.root, env=ENV,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             start_new_session=(os.name != "nt"))
        for _ in range(300):
            if os.path.exists(marker) or p.poll() is not None:
                break
            time.sleep(0.1)
        self.addCleanup(p.stdout.close)
        if p.poll() is not None:
            self.fail("integrate ended before its checks started:\n" + p.stdout.read().decode())
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
        else:
            os.killpg(p.pid, signal.SIGKILL)
        p.wait()
        self.assertIn("chore(changelog)", git(wt, "log", "--format=%s", "main..HEAD"))

        self.cli("reconcile", "--source", "startup")
        t = self.board()["tasks"]["T001"]
        self.assertEqual(t["status"], "READY")
        self.assertNotIn("integrate_tip", t)
        self.assertTrue(any("undid the stopped integration" in n for n in t["notes"]), t["notes"])
        self.assertNotIn("chore(changelog)", git(wt, "log", "--format=%s", "main..HEAD"))
        self.assertTrue(os.path.exists(os.path.join(wt, ".changes", "T001.md")))

        self.assertIn("DONE T001", self.cli("integrate", "T001"))
        self.assertEqual(git(self.root, "show", "main:CHANGELOG.md").count("add x"), 1)
        self.assertEqual(len(git(self.root, "show", "main:.claude/history.jsonl").splitlines()), 1)

    def test_set_out_of_integrating_undoes_leftovers(self):
        # What a stop inside _write_metadata leaves: a commit plus uncommitted and untracked files.
        wt = self._ready_task()
        tip = git(wt, "rev-parse", "HEAD")
        p = os.path.join(self.root, ".claude", "runtime", "tasks.json")
        b = self.board()
        b["tasks"]["T001"].update(status="INTEGRATING", integrate_tip=tip)
        write(p, json.dumps(b))
        write(os.path.join(wt, "CHANGELOG.md"), "# Changelog\n- add x\n")
        git(wt, "commit", "-qam", "chore(changelog): fold changelog fragment")
        write(os.path.join(wt, "CHANGELOG.md"), "# Changelog\n- add x\n- again\n")
        write(os.path.join(wt, "stray.txt"), "left by the check run\n")

        self.cli("set", "T001", "status=READY")
        self.assertEqual(git(wt, "rev-parse", "HEAD"), tip)
        self.assertEqual(git(wt, "status", "--porcelain"), "")
        self.assertNotIn("integrate_tip", self.board()["tasks"]["T001"])
        self.assertIn("DONE T001", self.cli("integrate", "T001"))


class Usage(Base):
    def setUp(self):
        super().setUp()
        cfg = os.path.join(self.tmp, "claude-config")
        ENV["CLAUDE_CONFIG_DIR"] = cfg
        self.addCleanup(ENV.pop, "CLAUDE_CONFIG_DIR", None)
        slug = "".join(c if c.isalnum() else "-" for c in os.path.normpath(self.root))
        self.proj = os.path.join(cfg, "projects", slug)

    def transcript(self, rel, prompt, calls, meta=None):
        """calls: [(model, input, cache_read, output)]; each call is written twice, like Claude Code
        writes one line per content block, and its tool result is 400 chars."""
        lines = [{"type": "user", "message": {"role": "user", "content": prompt}}]
        for i, (model, inp, cr, out) in enumerate(calls):
            u = {"input_tokens": inp, "cache_creation_input_tokens": 0, "cache_read_input_tokens": cr,
                 "output_tokens": out}
            msg = {"id": f"m{i}", "model": model, "usage": u,
                   "content": [{"type": "tool_use", "id": f"{rel}{i}", "name": "Bash", "input": {}}]}
            lines += [{"type": "assistant", "message": msg}] * 2
            lines.append({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": f"{rel}{i}", "content": "x" * 400}]}})
        write(os.path.join(self.proj, rel + ".jsonl"), "\n".join(json.dumps(l) for l in lines) + "\n")
        if meta:
            write(os.path.join(self.proj, rel + ".meta.json"), json.dumps(meta))

    def test_report_per_task_role_and_tools(self):
        self.transcript("s1", "hi", [("claude-opus-5-5", 1000, 0, 100)])
        self.transcript("s1/subagents/agent-w", "Dispatcher task T001. Your brief: b.md",
                        [("claude-opus-5-5", 1_000_000, 0, 0), ("claude-opus-5-5", 0, 1_000_000, 1000)])
        self.transcript("s1/subagents/agent-r", "Review dispatcher task T001. Brief: b.md",
                        [("claude-sonnet-5-5", 10, 0, 10)], meta={"agentType": "dispatcher:reviewer"})
        self.transcript("s1/subagents/agent-x", "look into it", [("claude-sonnet-5-5", 10, 0, 10)],
                        meta={"agentType": "dispatcher:researcher", "description": "T002 research"})
        out = self.cli("usage", "--tools")
        worker = next(l for l in out.splitlines() if l.startswith("T001  worker"))
        # 2 calls despite 4 assistant lines; $4 input + $0.20 cache read + $0.02 output
        self.assertRegex(worker, r"opus-5-5\s+1\s+2\s+1\.0M.*4\.22")
        self.assertIn("T001  reviewer", out)
        self.assertIn("T002  researcher", out)
        self.assertIn("-     orchestrator", out)
        self.assertIn("worker: Bash 2x 200 (carried 100)", out)  # first result is re-sent once
        self.assertNotIn("orchestrator", self.cli("usage", "t001"))
        recs = json.loads(self.cli("usage", "T001", "--json"))
        self.assertEqual(sorted(r["role"] for r in recs), ["reviewer", "worker"])

    def test_integrate_records_usage_in_history(self):
        self.cli("dispatch", "x", "--no-qc")
        self.transcript("s1/subagents/agent-w", "Dispatcher task T001. Your brief: b.md",
                        [("claude-haiku-5-5", 100, 0, 10)])
        wt = self.fake_worker("T001", {"x.txt": "x\n"})
        self.cli("worker-done", "T001", "--agent", "a1", "--worktree", wt)
        self.assertIn("DONE T001", self.cli("integrate", "T001"))
        rec = json.loads(git(self.root, "show", "main:.claude/history.jsonl").splitlines()[-1])
        self.assertEqual(rec["usage"]["worker"]["calls"], 1)
        self.assertEqual(rec["usage"]["worker"]["models"], ["claude-haiku-5-5"])

    def test_no_transcripts(self):
        self.assertIn("no Claude Code transcripts", self.cli("usage"))


class Compact(Base):
    CONFIG = {"compact_after": 1}

    def merge_one(self):
        tid = self.cli("dispatch", "x", "--no-qc").split()[1]
        wt = self.fake_worker(tid, {"x.txt": "x\n"})
        self.cli("worker-done", tid, "--agent", "a1", "--worktree", wt)
        return self.cli("integrate", tid)

    def test_suggests_once_then_resets_at_session_start(self):
        self.assertIn("SUGGEST-COMPACT (1 tasks merged", self.merge_one())
        self.assertNotIn("SUGGEST-COMPACT", self.cli("next"))
        self.hook(self.root, "compact")
        self.assertEqual(self.board()["merged_since_mark"], 0)

    def test_not_while_tasks_wait_to_start(self):
        self.cli("new", "queued")
        self.assertNotIn("SUGGEST-COMPACT", self.merge_one())


class SessionStart(Base):
    def test_context_has_protocol_board_and_recap(self):
        write(os.path.join(self.root, ".claude", "history.jsonl"),
              json.dumps({"task": "T900", "title": "old work", "type": ["fix"], "areas": ["core"],
                          "mergedAt": "2026-01-01"}) + "\n")
        ctx = self.hook(self.root)
        self.assertIn("Which branch you serve", ctx)
        self.assertIn("checkout: ", ctx)
        self.assertIn("## Recent work", ctx)
        self.assertIn("T900", ctx)
        self.assertIn("B001", ctx)

    def test_stays_under_hook_limit_on_a_crowded_board(self):
        for i in range(40):
            self.cli("new", "long description " * 10 + str(i), "--claims", "db")
        ctx = self.hook(self.root)
        self.assertLess(len(ctx), 10000)
        self.assertIn("## Rules", ctx)  # the whole protocol survived

    def test_protocol_core_is_small_and_topics_exist(self):
        with open(os.path.join(PLUGIN, "protocol.md"), "rb") as f:  # LF size; a CRLF checkout adds a byte per line
            self.assertLess(len(f.read().replace(b"\r\n", b"\n")), 7000)
        for topic in ("knowledge", "mail", "recovery"):
            self.assertIn("#", self.cli("protocol", topic))
        self.assertIn("topics:", self.cli("protocol", "nope", code=1))

    def test_silent_for_subagents_and_worker_checkouts(self):
        self.assertIsNone(self.hook(self.root, agent_id="x"))
        self.cli("dispatch", "x")
        wt = self.fake_worker("T001", {"x.txt": "x\n"})
        self.assertIsNone(self.hook(wt))
        self.assertIn("worker checkout", self.cli("status", cwd=wt, code=1))


class Mode(Base):
    def test_disable_then_enable(self):
        self.assertIn("dispatcher OFF", self.cli("disable"))
        self.assertIn("already OFF", self.cli("disable"))
        self.assertIn("mode: OFF", self.cli("status"))
        ctx = self.hook(self.root)
        self.assertIn("Dispatcher mode is OFF", ctx)
        self.assertNotIn("Which branch you serve", ctx)
        self.assertIn("dispatcher ON", self.cli("enable"))
        self.assertIn("already ON", self.cli("enable"))
        self.assertNotIn("mode: OFF", self.cli("status"))
        self.assertIn("Which branch you serve", self.hook(self.root))

    def test_refuses_with_live_worker_unless_forced(self):
        self.cli("dispatch", "x")
        self.assertIn("T001 still have a live worker", self.cli("disable", code=1))
        self.assertIn("still live: T001", self.cli("disable", "--force"))

    def test_session_start_reconciles_while_off(self):
        self.cli("dispatch", "x")
        self.cli("disable", "--force")
        self.hook(self.root, "startup")
        self.assertEqual(self.board()["tasks"]["T001"]["status"], "INTERRUPTED")

    def test_needs_config(self):
        os.remove(os.path.join(self.root, ".claude", "dispatcher.json"))
        self.assertIn("no dispatcher config", self.cli("disable", code=1))


class TwoCheckouts(Base):
    """The main checkout on `main` plus a long-lived worktree `wt-b` on branch `b`."""

    def setUp(self):
        super().setUp()
        self.b = os.path.join(self.tmp, "wt-b")
        git(self.root, "worktree", "add", "-q", self.b, "-b", "b")


class Worktrees(TwoCheckouts):
    def test_separate_boards_unique_ids_and_titles(self):
        self.assertIn("T001", self.cli("dispatch", "main work", "--title", "main work"))
        out = self.cli("dispatch", "b work", cwd=self.b)
        self.assertIn("T002", out)
        self.assertIn("target=b", out)
        self.assertNotIn("T002", self.board()["tasks"])
        self.assertIn("T001 main work", self.cli("status", cwd=self.b))

    def test_target_checked_out_elsewhere_is_refused(self):
        write(os.path.join(self.root, ".claude", "dispatcher.local.json"), json.dumps({"target_branch": "b"}))
        self.cli("new", "x")
        self.assertIn("checked out in", self.cli("start", "T001", code=1))

    def test_local_config_inherited_without_target(self):
        write(os.path.join(self.root, ".claude", "dispatcher.local.json"),
              json.dumps({"target_branch": "main", "max_workers": 7}))
        self.assertIn("tasks merge into b", self.cli("status", cwd=self.b))

    def test_integrate_in_worktree_merges_into_its_branch(self):
        self.cli("dispatch", "x", "--no-qc", cwd=self.b)
        wt = self.fake_worker("T001", {"x.txt": "x\n"}, root=self.b)
        self.cli("worker-done", "T001", "--agent", "a", "--worktree", wt, cwd=self.b)
        self.assertIn("DONE T001", self.cli("integrate", "T001", cwd=self.b))
        self.assertEqual(git(self.root, "show", "b:x.txt"), "x")
        self.assertNotIn("x.txt", git(self.root, "ls-tree", "--name-only", "main"))

    def test_integrate_refuses_target_checked_out_elsewhere(self):
        git(self.root, "branch", "c")
        self.set_local(target_branch="c")
        self.cli("dispatch", "x", "--no-qc")
        wt = self.fake_worker("T001", {"x.txt": "x\n"})
        self.cli("worker-done", "T001", "--agent", "a", "--worktree", wt)
        git(self.root, "worktree", "add", "-q", os.path.join(self.tmp, "wt-c"), "c")  # c now lives elsewhere
        self.assertIn("checked out in", self.cli("integrate", "T001", code=2))
        self.assertEqual(self.board()["tasks"]["T001"]["status"], "READY")

    def test_start_warns_when_target_is_not_this_branch(self):
        git(self.root, "branch", "c")
        self.set_local(target_branch="c")
        out = self.cli("dispatch", "x")
        self.assertIn("target=c", out)
        self.assertIn("WARNING: target c is not this checkout's branch main", out)

    def test_reconcile_touches_only_its_own_board(self):
        self.cli("dispatch", "main task")
        self.cli("dispatch", "b task", cwd=self.b)
        self.cli("reconcile", "--source", "startup", cwd=self.b)
        self.assertEqual(self.board(self.b)["tasks"]["T002"]["status"], "INTERRUPTED")
        self.assertEqual(self.board()["tasks"]["T001"]["status"], "RUNNING")

    def test_session_start_in_worktree_shows_its_own_board(self):
        self.cli("dispatch", "main task")
        self.cli("dispatch", "b task", "--title", "b task", cwd=self.b)
        ctx = self.hook(self.b, "clear")
        self.assertIn(f"checkout: {self.b} (branch b; tasks merge into b)", ctx)
        self.assertIn("T002 RUNNING", ctx)
        self.assertNotIn("T001 RUNNING", ctx)  # main's task appears only under other dispatchers
        self.assertIn("T001 main task", ctx)

    def test_placeholders_resolve_per_checkout(self):
        cmd = {"cwd": ".", "run": "echo ${MAIN_ROOT_POSIX} ${PRIMARY_ROOT_POSIX}"}
        self.set_config(root=self.b, commands={"worker_check": [cmd]})
        self.cli("dispatch", "x", cwd=self.b)
        with open(os.path.join(self.b, ".claude", "runtime", "briefs", "T001.md"), encoding="utf-8") as f:
            brief = f.read()
        self.assertIn(f"echo {self.b.replace(os.sep, '/')} {self.root.replace(os.sep, '/')}", brief)


class Environment(Base):
    def test_missing_venv_program_refuses_start(self):
        cmd = {"cwd": ".", "run": '"${MAIN_ROOT_POSIX}/.venv/bin/python" -V'}
        self.set_config(commands={"worker_check": [cmd], "integration_check": [cmd]})
        self.cli("new", "x")
        self.assertIn("worker_check program not found", self.cli("start", "T001", code=1))
        self.assertIn("program not found", self.cli("selftest", code=1))

    def test_missing_venv_hint_at_session_start(self):
        write(os.path.join(self.root, "requirements.txt"), "requests\n")
        self.assertIn("No virtualenv", self.hook(self.root))
        os.makedirs(os.path.join(self.root, ".venv"))
        write(os.path.join(self.root, ".venv", "pyvenv.cfg"), "home = x\n")
        self.assertNotIn("No virtualenv", self.hook(self.root))

    def test_venv_hint_with_single_test_files_command(self):
        # test_files is one command, not a list (the template's shape); session start must not crash
        os.makedirs(os.path.join(self.root, "api"))
        write(os.path.join(self.root, "api", "requirements.txt"), "requests\n")
        self.set_config(commands={"test_files": {"cwd": "api", "run": "pytest {files}"}})
        self.assertIn("No virtualenv in", self.hook(self.root))


class Mail(TwoCheckouts):
    def test_send_read_once_reply_once(self):
        out = self.cli("msg", "send", "--to", "main", "--kind", "request", "--ref", "T001", "bump it", cwd=self.b)
        self.assertIn("SENT M1 to main", out)
        self.assertIn("mail: 1 open to you (M1)", self.cli("status"))
        self.assertIn("MAIL M1 from b (request, re T001): bump it", self.cli("next"))
        self.assertNotIn("MAIL", self.cli("next"))
        self.assertIn("REPLIED M1 accepted", self.cli("msg", "reply", "M1", "accept", "T005"))
        self.assertNotIn("mail:", self.cli("status"))
        self.assertIn("REPLY M1 accepted by main: T005", self.cli("next", cwd=self.b))
        self.assertNotIn("REPLY", self.cli("next", cwd=self.b))

    def test_cannot_mail_self_or_reply_to_others_mail(self):
        self.assertIn("own branch", self.cli("msg", "send", "--to", "main", "x", code=1))
        self.cli("msg", "send", "--to", "main", "x", cwd=self.b)
        self.assertIn("no message M1", self.cli("msg", "reply", "M1", "done", "y", cwd=self.b, code=1))


class Peers(TwoCheckouts):
    def test_add_handshake_ping_and_remove(self):
        self.assertIn("never recorded", self.cli("peer", "candidates"))
        self.assertIn("no checkouts match", self.cli("peer", "add", "--checkout", "nope", "--agent", "z", code=1))
        self.assertIn("OK peer b", self.cli("peer", "add", "--checkout", "wt-b", "--agent", "sessB"))
        self.assertIn("OK peer b", self.cli("peer", "add", "--checkout", "b", "--agent", "sessB"))
        hello = self.cli("peer", "hello", "--agent", "sessA").strip()
        self.assertIn("dispatcher-peer-hello branch=main", hello)
        self.assertIn("ACK: dispatcher-peer-ack branch=b",
                      self.cli("peer", "accept", "--branch", "main", "--checkout", self.root, "--agent", "sessA",
                               cwd=self.b))
        self.assertIn("no checkout of main",
                      self.cli("peer", "accept", "--branch", "main", "--checkout", self.b, "--agent", "x",
                               cwd=self.b, code=1))
        self.assertIn("PING sessB (b): dispatcher mail M1", self.cli("msg", "send", "--to", "b", "fyi"))
        self.assertIn("peers: b -> sessB", self.cli("status"))
        self.assertIn("removed b", self.cli("peer", "rm", "--branch", "b"))
        self.assertIn("no peer session recorded", self.cli("msg", "send", "--to", "b", "fyi"))

    def test_session_start_records_start_time(self):
        self.hook(self.b, "startup")
        self.assertNotIn("never recorded", self.cli("peer", "candidates"))

    def test_other_board_shows_dispatcher_off(self):
        self.cli("new", "y", cwd=self.b)  # gives b a board
        self.cli("disable", cwd=self.b)
        self.assertIn("(b, dispatcher off)", self.cli("status"))
        self.assertNotIn("mode: OFF", self.cli("status"))


if __name__ == "__main__":
    unittest.main()


def new_id(out):
    import re
    return re.search(r"\b(T\d{3})\b", out).group(1)


class Depends(Base):
    def test_unknown_self_cancelled_and_cycle(self):
        self.assertIn("no such task", self.cli("new", "x", "--depends", "T009", code=1))
        self.cli("new", "a")
        self.cli("new", "b", "--depends", "t001")
        self.assertIn("cycle", self.cli("set", "T001", "depends=T002", code=1))
        self.assertIn("itself", self.cli("set", "T001", "depends=T001", code=1))
        self.cli("set", "T001", "status=CANCELLED")
        self.assertIn("ASK-USER T002: depends on T001, which was cancelled", self.cli("next"))
        self.assertIn("was cancelled", self.cli("new", "c", "--depends", "T001", code=1))
        self.cli("set", "T002", "depends=")
        self.assertIn("START T002", self.cli("next"))


class After(Base):
    def done(self, tid, wt):
        return self.cli("worker-done", tid, "--agent", f"a-{tid}", "--worktree", wt)

    def test_starts_now_and_merges_after_upstream(self):
        self.cli("dispatch", "impl", "--no-qc")
        out = self.cli("dispatch", "caller", "--no-qc", "--after", "t001")
        self.assertIn("OK T002 RUNNING", out)  # starts while T001 is still running
        self.assertEqual(self.board()["tasks"]["T002"]["after"], ["T001"])
        self.assertIn("T002 READY", self.done("T002", self.fake_worker("T002", {"c.txt": "c\n"})))
        out = self.cli("next")
        self.assertIn("wait  T002: merges after T001 (RUNNING)", out)
        self.assertNotIn("INTEGRATE T002", out)
        self.assertIn("WAIT T002: merges after T001", self.cli("integrate", "T002", code=2))
        self.assertIn("after=T001", self.cli("status"))
        self.done("T001", self.fake_worker("T001", {"i.txt": "i\n"}))
        self.assertIn("DONE T001", self.cli("integrate", "T001"))
        self.assertIn("INTEGRATE T002", self.cli("next"))
        self.assertIn("DONE T002", self.cli("integrate", "T002"))

    def test_cycle_cancel_and_shared_lock(self):
        self.cli("new", "a", "--claims", "db")
        out = self.cli("new", "b", "--claims", "db", "--after", "T001")
        self.assertIn("WARNING: T002 and T001 both claim db", out)
        self.assertIn("cycle", self.cli("set", "T001", "after=T002", code=1))
        self.assertIn("cycle", self.cli("set", "T001", "depends=T002", code=1))
        self.cli("set", "T001", "status=CANCELLED")
        self.assertIn("ASK-USER T002: merges after T001, which was cancelled", self.cli("next"))
        self.cli("set", "T002", "after=")
        self.assertIn("START T002", self.cli("next"))


class Stacking(Base):
    def done(self, tid, wt):
        return self.cli("worker-done", tid, "--agent", f"a-{tid}", "--worktree", wt)

    def read(self, *parts):
        with open(os.path.join(*parts), encoding="utf-8") as f:
            return f.read()

    def test_depends_starts_on_the_finished_branch_and_merges_only_its_own_commits(self):
        self.cli("dispatch", "store")  # reviewed: its worker-done leaves it in REVIEW
        out = self.cli("dispatch", "service", "--depends", "T001")
        self.assertIn("depends on T001 (RUNNING; starts on its branch once its worker is done)", out)
        out = self.done("T001", self.fake_worker("T001", {"lib.txt": "store\n"}))
        self.assertIn("T001 REVIEW", out)
        self.assertIn("START T002", out)  # no wait for review, approval or merge
        tip = git(self.root, "rev-parse", "dispatch/T001")
        self.assertIn("note: stacked on T001 (REVIEW, not merged yet)", self.cli("start", "T002"))
        t2 = self.board()["tasks"]["T002"]
        self.assertEqual((t2["base_commit"], t2["stack_base"], t2["stack_on"]), (tip, tip, "T001"))
        self.assertIn("## Stacked on T001", self.cli("brief", "T002"))
        self.assertIn("stacked_on=T001", self.cli("status"))
        wt2 = self.fake_worker("T002", {"use.txt": "uses store\n"})
        self.assertEqual(self.read(wt2, "lib.txt"), "store\n")  # builds on T001's unmerged work
        out = self.done("T002", wt2)
        self.assertIn(f"kept on T001's branch at {tip[:10]} until T001 (REVIEW) merges", out)
        self.assertIn(f"Range: {tip}..dispatch/T002", out)  # the reviewer sees only T002's commits
        self.assertEqual(self.cli("check-diff", "T002").strip(), "OK no undeclared exclusive resources")
        self.cli("review", "T002", "pass")
        self.assertIn("wait  T002: merges after T001 (REVIEW)", self.cli("next"))
        self.assertIn("WAIT T002: merges after T001", self.cli("integrate", "T002", code=2))
        self.commit_main("f.txt", "moved\n")  # main moves on meanwhile
        self.cli("review", "T001", "pass")
        self.assertIn("DONE T001", self.cli("integrate", "T001"))
        out = self.cli("integrate", "T002")
        self.assertIn("DONE T002", out)
        files = git(self.root, "show", "--name-only", "--format=", "HEAD").split()
        self.assertIn("use.txt", files)
        self.assertNotIn("lib.txt", files)  # T001's commits were dropped, not replayed over its merge
        self.assertEqual((self.read(self.root, "lib.txt"), self.read(self.root, "f.txt")), ("store\n", "moved\n"))

    def fix_parent(self, wt1, text="v2\n"):
        """T001 is sent back and fixed after T002 stacked on it. Returns T001's new tip."""
        self.cli("reject", "T001", "fix it")
        write(os.path.join(wt1, "lib.txt"), text)
        git(wt1, "commit", "-qam", "fix(core): v2")
        return self.done("T001", wt1), git(self.root, "rev-parse", "dispatch/T001")

    def stacked_pair(self, *child_args):
        self.cli("dispatch", "store", "--no-qc")
        self.cli("new", "service", "--depends", "T001", *child_args)
        wt1 = self.fake_worker("T001", {"lib.txt": "v1\n"})
        self.done("T001", wt1)
        self.cli("start", "T002")
        return wt1, git(self.root, "rev-parse", "dispatch/T001")

    def test_finished_child_is_moved_onto_the_parents_fix_before_merge(self):
        wt1, old = self.stacked_pair("--no-qc")
        wt2 = self.fake_worker("T002", {"use.txt": "u\n"})
        self.done("T002", wt2)
        out, new = self.fix_parent(wt1)
        self.assertIn(f"T002: moved onto T001's new tip {new[:10]}", out)
        self.assertEqual(self.read(wt2, "lib.txt"), "v2\n")  # sees the fix now, not only at merge
        self.assertEqual(self.board()["tasks"]["T002"]["stack_base"], new)
        self.cli("integrate", "T001")
        self.assertIn("DONE T002", self.cli("integrate", "T002"))
        self.assertEqual(self.read(self.root, "lib.txt"), "v2\n")
        self.assertTrue(os.path.exists(os.path.join(self.root, "use.txt")))

    def test_child_in_review_is_moved_and_reviewed_again(self):
        wt1, _ = self.stacked_pair()  # T002 is reviewed
        self.done("T002", self.fake_worker("T002", {"use.txt": "u\n"}))
        out, _ = self.fix_parent(wt1)
        self.assertIn("review restarts (round 2)", out)
        self.assertIn("REVIEW T002 (spawn reviewer)", out)
        self.assertIn("round 1", self.cli("review", "T002", "pass", "--round", "1", code=1))

    def test_running_child_is_told_to_move_and_held_until_it_has(self):
        wt1, old = self.stacked_pair("--no-qc")
        wt2 = self.fake_worker("T002", {"use.txt": "u\n"})
        out, new = self.fix_parent(wt1)
        self.assertIn(f"MESSAGE-WORKER T002: T001 changed after you started on its branch: commit your work, then "
                      f"in your worktree run `git rebase --onto {new} {old}`", out)
        self.assertIn(f"git rebase --onto {new} {old}", self.cli("brief", "T002"))
        t2 = self.board()["tasks"]["T002"]
        self.assertEqual((t2["stack_base"], t2["stack_target"]), (old, new))
        out = self.done("T002", wt2)  # the worker didn't move
        self.assertIn(f"not on T001's new tip {new[:10]} yet", out)
        self.assertEqual(self.board()["tasks"]["T002"]["fail_rounds"], 0)
        git(wt2, "rebase", "-q", "--onto", new, old)
        self.assertIn(f"kept on T001's branch at {new[:10]}", self.done("T002", wt2))
        t2 = self.board()["tasks"]["T002"]
        self.assertEqual((t2["stack_base"], t2.get("stack_target")), (new, None))

    def test_a_moved_child_moves_its_own_stacked_tasks(self):
        wt1, _ = self.stacked_pair("--no-qc")
        self.done("T002", self.fake_worker("T002", {"use.txt": "u\n"}))
        self.cli("new", "command", "--no-qc", "--depends", "T002")
        self.cli("start", "T003")
        wt3 = self.fake_worker("T003", {"cmd.txt": "c\n"})
        old2 = git(self.root, "rev-parse", "dispatch/T002")
        out, _ = self.fix_parent(wt1)
        new2 = git(self.root, "rev-parse", "dispatch/T002")
        self.assertIn("T002: moved onto T001's new tip", out)
        self.assertIn(f"MESSAGE-WORKER T003: T002 changed after you started on its branch: commit your work, then "
                      f"in your worktree run `git rebase --onto {new2} {old2}`", out)
        git(wt3, "rebase", "-q", "--onto", new2, old2)
        self.assertEqual(self.read(wt3, "lib.txt"), "v2\n")

    def test_conflict_with_the_parents_fix_goes_back_to_the_child(self):
        wt1, old = self.stacked_pair("--no-qc")
        wt2 = self.fake_worker("T002", {"lib.txt": "child edit\n"})
        self.done("T002", wt2)
        out, new = self.fix_parent(wt1)
        self.assertIn(f"CONFLICT T002: T001 changed after you built on it, and moving onto its new tip conflicts "
                      f"in lib.txt: in your worktree run `git rebase --onto {new} {old}`", out)
        self.assertIn("RESUME-WORKER a-T002 T002", out)
        self.assertEqual(git(wt2, "status", "--porcelain"), "")  # the failed rebase was undone
        self.assertEqual(self.board()["tasks"]["T002"]["fail_rounds"], 0)

    def test_cancelled_parent_asks_and_dropping_it_merges_without_its_work(self):
        self.cli("dispatch", "store", "--no-qc")
        self.cli("new", "service", "--no-qc", "--depends", "T001")
        self.done("T001", self.fake_worker("T001", {"lib.txt": "store\n"}))
        self.cli("start", "T002")
        self.done("T002", self.fake_worker("T002", {"use.txt": "u\n"}))
        self.cli("set", "T001", "status=CANCELLED")
        self.assertIn("ASK-USER T002: stacked on T001, which was cancelled", self.cli("next"))
        self.cli("set", "T002", "depends=")
        self.assertIn("DONE T002", self.cli("integrate", "T002"))
        self.assertFalse(os.path.exists(os.path.join(self.root, "lib.txt")))
        self.assertTrue(os.path.exists(os.path.join(self.root, "use.txt")))

    def test_only_one_unmerged_dependency_and_never_one_older_than_the_others(self):
        self.cli("dispatch", "a", "--no-qc")
        self.cli("dispatch", "b", "--no-qc")
        self.cli("new", "c", "--no-qc", "--depends", "T001,T002")
        self.done("T001", self.fake_worker("T001", {"a.txt": "a\n"}))
        self.done("T002", self.fake_worker("T002", {"b.txt": "b\n"}))
        self.assertIn("wait  T003: depends on T001 (READY); depends on T002 (READY)", self.cli("next"))
        self.cli("integrate", "T001")
        # T002's branch was made before T001 merged: stacking on it would hide T001's code from T003
        self.assertIn("wait  T003: depends on T002 (READY; its branch predates T001's merge", self.cli("next"))
        self.cli("integrate", "T002")
        self.cli("start", "T003")
        self.assertIsNone(self.board()["tasks"]["T003"].get("stack_base"))

    def test_chain_merges_in_order(self):
        self.cli("dispatch", "a", "--no-qc")
        self.cli("new", "b", "--no-qc", "--depends", "T001")
        self.cli("new", "c", "--no-qc", "--depends", "T002")
        self.done("T001", self.fake_worker("T001", {"a.txt": "a\n"}))
        self.cli("start", "T002")
        self.done("T002", self.fake_worker("T002", {"b.txt": "b\n"}))
        self.cli("start", "T003")
        wt3 = self.fake_worker("T003", {"c.txt": "c\n"})
        self.assertTrue(os.path.exists(os.path.join(wt3, "a.txt")))
        self.done("T003", wt3)
        self.assertIn("wait  T002: merges after T001", self.cli("next"))
        for tid in ("T001", "T002", "T003"):
            self.assertIn(f"DONE {tid}", self.cli("integrate", tid))
        for name in ("a.txt", "b.txt", "c.txt"):
            self.assertTrue(os.path.exists(os.path.join(self.root, name)))
        files = git(self.root, "show", "--name-only", "--format=", "HEAD").split()
        self.assertIn("c.txt", files)
        self.assertFalse({"a.txt", "b.txt"} & set(files))  # T003's merge holds only its own change


class NoStacking(Base):
    CONFIG = {"stacking": False}

    def test_depends_waits_for_the_merge(self):
        self.cli("dispatch", "store", "--no-qc")
        self.cli("new", "service", "--no-qc", "--depends", "T001")
        self.cli("worker-done", "T001", "--agent", "a1", "--worktree", self.fake_worker("T001", {"lib.txt": "s\n"}))
        self.assertIn("wait  T002: depends on T001 (READY)", self.cli("next"))
        self.cli("integrate", "T001")
        self.cli("start", "T002")
        t2 = self.board()["tasks"]["T002"]
        self.assertEqual((t2["base_commit"], t2.get("stack_base")), (git(self.root, "rev-parse", "main"), None))


class AfterApproval(Base):
    CONFIG = {"integration": "confirm"}

    def test_linked_tasks_are_approved_together(self):
        self.cli("dispatch", "impl", "--no-qc", "--areas", "x")
        self.cli("dispatch", "caller", "--no-qc", "--areas", "y", "--after", "T001")
        self.cli("worker-done", "T001", "--agent", "a1", "--worktree", self.fake_worker("T001", {"i.txt": "i\n"}))
        out = self.cli("next")
        self.assertIn("wait  T001: approval waits for T002 (RUNNING) (linked by --after)", out)
        self.assertNotIn("APPROVE", out)
        self.cli("worker-done", "T002", "--agent", "a2", "--worktree", self.fake_worker("T002", {"c.txt": "c\n"}))
        self.assertIn("APPROVE T001,T002: impl; caller", self.cli("next"))


class AfterLocks(Base):
    """A task that merges after another must never sit on a lock that the other still needs."""

    def test_caller_first_cannot_take_a_lock_its_upstream_needs(self):
        self.cli("new", "impl", "--claims", "db")  # queued, not started yet
        out = self.cli("dispatch", "caller", "--claims", "db", "--after", "T001")
        self.assertIn("WAIT T002: db reserved for T001 (merges first)", out)
        self.assertIn("OK T001 RUNNING", self.cli("start", "T001"))
        self.assertIn("wait  T002: db held by T001", self.cli("next"))

    def test_upstream_first_holds_the_lock_and_caller_waits(self):
        self.cli("dispatch", "impl", "--claims", "db")
        out = self.cli("dispatch", "caller", "--claims", "db", "--after", "T001")
        self.assertIn("WAIT T002: db held by T001", out)
        self.assertIn("WARNING: T002 and T001 both claim db", out)

    def test_late_claim_by_caller_is_reserved_for_upstream(self):
        self.cli("new", "impl", "--claims", "db")
        self.cli("dispatch", "caller", "--after", "T001")
        self.assertIn("WAIT T002: db reserved for T001 (merges first) -> BLOCKED", self.cli("claim", "T002", "db"))
        self.assertNotIn("CLAIM T002", self.cli("next"))  # db is free, but T001 needs it first

    def test_mixed_chain_reserves_for_every_prerequisite(self):
        self.cli("new", "base", "--claims", "db")
        self.cli("new", "middle", "--depends", "T001")
        out = self.cli("dispatch", "top", "--claims", "db", "--after", "T002")
        self.assertIn("WAIT T003: db reserved for T001 (merges first)", out)

    def test_late_claim_by_upstream_held_by_caller_asks_the_user(self):
        self.cli("dispatch", "impl")
        self.cli("dispatch", "caller", "--claims", "db", "--after", "T001")  # T001 claimed nothing
        out = self.cli("claim", "T001", "db")
        self.assertIn("WAIT T001: db held by T002 -> BLOCKED", out)
        self.assertIn("ASK-USER T001: needs db, held by T002, which can only merge after T001", out)
        self.assertIn("ASK-USER T001: needs db", self.cli("next"))
        self.assertIn("OK T001 now holds db", self.cli("claim", "T001", "db", "--force"))

    def test_queued_upstream_behind_its_own_caller_asks_the_user(self):
        self.cli("new", "impl", "--claims", "db")
        self.cli("dispatch", "caller", "--claims", "db")  # takes db before the link exists
        self.cli("set", "T002", "after=T001")
        self.assertIn("ASK-USER T001: needs db, held by T002", self.cli("next"))
        self.assertIn("dispatcher start T001 --force", self.cli("start", "T001"))
        self.assertIn("OK T001 RUNNING", self.cli("start", "T001", "--force"))


class AfterLocksApproval(Base):
    CONFIG = {"integration": "confirm"}

    def test_upstream_with_shared_lock_is_approved_without_waiting_for_its_caller(self):
        self.cli("dispatch", "impl", "--no-qc", "--claims", "db")
        self.assertIn("WAIT T002", self.cli("dispatch", "caller", "--no-qc", "--claims", "db", "--after", "T001"))
        self.cli("worker-done", "T001", "--agent", "a1", "--worktree", self.fake_worker("T001", {"i.txt": "i\n"}))
        out = self.cli("next")
        self.assertIn("APPROVE T001", out)  # T002 is queued on T001's lock: waiting for it would deadlock
        self.assertNotIn("approval waits", out)


CONTRACT = '''## Contract C1
def f(x: int) -> int:
    """x: any int. Returns x + 1. Never raises."""
'''


class Contracts(Base):
    def contract_file(self, text=CONTRACT, name="c.md"):
        path = os.path.join(self.tmp, name)
        write(path, text)
        return path

    def test_add_writes_briefs_and_change_reaches_every_task(self):
        self.cli("new", "impl", "--no-qc")
        self.cli("new", "caller", "--no-qc")
        out = self.cli("contract", "add", self.contract_file(), "--implementer", "T001", "--callers", "T002")
        self.assertIn("OK C1 v1: T001 implements, T002 call", out)
        self.assertIn("T002 now merges after T001 (it calls the contract)", out)
        self.assertEqual(self.board()["tasks"]["T002"]["after"], [])  # the contract itself keeps the order
        self.assertIn("after=T001", self.cli("status"))
        self.cli("start", "T001")
        self.cli("start", "T002")
        b1, b2 = self.cli("brief", "T001"), self.cli("brief", "T002")
        self.assertIn("## Contract you implement: C1 v1", b1)
        self.assertIn("Called by T002", b1)
        self.assertIn("def f(x: int) -> int:", b1)
        self.assertIn("## Contract you code against: C1 v1 (implemented by T001, RUNNING)", b2)
        self.assertIn("NOT in your worktree", b2)
        self.cli("worker-done", "T002", "--agent", "a2", "--worktree", self.fake_worker("T002", {"c.txt": "c\n"}))
        out = self.cli("contract", "set", "C1", self.contract_file(CONTRACT.replace("x + 1", "x + 2"), "c2.md"))
        self.assertIn("OK C1 v2 recorded", out)
        self.assertIn("MESSAGE-WORKER T001: contract C1 changed to v2", out)  # running, agent not known yet
        self.assertIn("RESUME-WORKER a2 T002: contract C1 changed to v2", out)  # was READY: back to its worker
        self.assertEqual(self.board()["tasks"]["T002"]["status"], "RUNNING")
        with open(os.path.join(self.root, ".claude", "runtime", "briefs", "T002.md"), encoding="utf-8") as f:
            self.assertIn("C1 v2", f.read())  # rewritten before the worker was told to re-read it
        self.assertIn("C1 v2", self.cli("brief", "T001"))
        self.assertIn("x + 2", self.cli("contract", "show", "C1"))
        self.assertEqual(self.board()["contracts"]["C1"]["history"][0]["version"], 1)

    def test_refusals(self):
        self.cli("dispatch", "impl")
        self.cli("dispatch", "caller")
        f = self.contract_file()
        self.assertIn("already started", self.cli("contract", "add", f, "--implementer", "T001", "--callers",
                                                  "T002", "--stubs", code=1))
        self.assertIn("own contract", self.cli("contract", "add", f, "--implementer", "T001", "--callers",
                                               "T001", code=1))
        self.assertIn("implements no --stubs", self.cli("stubs-done", "T001", "--commit", "HEAD", "--agent", "a",
                                                        code=1))


class ContractOrder(Contracts):
    def pair(self, *caller_args):
        self.cli("new", "impl", "--no-qc")
        self.cli("new", "caller", "--no-qc", *caller_args)
        self.cli("contract", "add", self.contract_file(), "--implementer", "T001", "--callers", "T002")

    def test_editing_after_cannot_drop_the_order_a_contract_needs(self):
        self.pair()
        self.cli("start", "T001")
        self.cli("start", "T002")
        self.cli("worker-done", "T002", "--agent", "a2", "--worktree", self.fake_worker("T002", {"c.txt": "c\n"}))
        self.cli("set", "T002", "after=")
        self.assertIn("wait  T002: merges after T001 (RUNNING)", self.cli("next"))
        self.assertIn("WAIT T002: merges after T001", self.cli("integrate", "T002", code=2))

    def test_cancelled_implementer_is_dropped_by_detach_only(self):
        self.cli("new", "other")
        self.cli("new", "impl")
        self.cli("new", "caller", "--after", "T001")
        self.cli("contract", "add", self.contract_file(), "--implementer", "T002", "--callers", "T003")
        self.cli("set", "T002", "status=CANCELLED")
        out = self.cli("next")
        self.assertIn("ASK-USER T003: merges after T002, which was cancelled; drop that link "
                      "(`dispatcher contract detach C1 T003`)", out)
        self.assertNotIn("after=", out.split("ASK-USER T003")[1].splitlines()[0])  # T001 link untouched
        self.assertIn("OK T003 no longer calls C1; it still merges after T001", self.cli("contract", "detach", "C1", "T003"))
        self.assertNotIn("ASK-USER T003", self.cli("next"))
        self.assertNotIn("Contract you code against", self.cli("brief", "T003"))

    def test_cancel_prompt_keeps_the_other_links(self):
        self.cli("new", "a")
        self.cli("new", "b")
        self.cli("new", "c", "--after", "T001,T002")
        self.cli("set", "T001", "status=CANCELLED")
        self.assertIn("`dispatcher set T003 after=T002`", self.cli("next"))

    def test_two_cancelled_links_can_be_removed_one_list_at_a_time(self):
        self.cli("new", "a")
        self.cli("new", "b")
        self.cli("new", "c", "--depends", "T001", "--after", "T002")
        self.cli("set", "T001", "status=CANCELLED")
        self.cli("set", "T002", "status=CANCELLED")
        self.cli("set", "T003", "after=")
        self.cli("set", "T003", "depends=")
        self.assertIn("START T003", self.cli("next"))

    def test_contract_change_respawns_a_task_once(self):
        self.pair()
        self.cli("start", "T001")
        self.cli("start", "T002")
        self.cli("worker-done", "T002", "--agent", "a2", "--worktree", self.fake_worker("T002", {"c.txt": "c\n"}))
        self.cli("set", "T002", "agent=")  # its worker is gone
        out = self.cli("contract", "set", "C1", self.contract_file(CONTRACT.replace("x + 1", "x + 2"), "c2.md"))
        self.assertIn("RESPAWN T002", out)
        self.assertNotIn("RESUME T002", out)

    def test_verdict_from_an_older_review_round_is_refused(self):
        self.cli("new", "impl", "--no-qc")
        self.cli("new", "caller")  # reviewed
        self.cli("contract", "add", self.contract_file(), "--implementer", "T001", "--callers", "T002")
        self.cli("start", "T001")
        self.cli("start", "T002")
        wt = self.fake_worker("T002", {"c.txt": "c\n"})
        self.assertIn("round 1", self.cli("worker-done", "T002", "--agent", "a2", "--worktree", wt))
        self.cli("contract", "set", "C1", self.contract_file(CONTRACT.replace("x + 1", "x + 2"), "c2.md"))
        self.assertIn("round 2", self.cli("worker-done", "T002", "--agent", "a2", "--worktree", wt))
        self.assertIn("from review round 1", self.cli("review", "T002", "pass", "--round", "1", code=1))
        self.assertIn("T002 READY", self.cli("review", "T002", "pass", "--round", "2"))

    def test_set_refused_while_integrating_or_file_missing(self):
        self.pair()
        self.cli("set", "T002", "status=INTEGRATING")
        f2 = self.contract_file(CONTRACT.replace("x + 1", "x + 2"), "c2.md")
        self.assertIn("T002 is integrating with C1 v1", self.cli("contract", "set", "C1", f2, code=1))
        self.cli("set", "T002", "status=QUEUED")
        self.assertIn("cannot read", self.cli("contract", "set", "C1", os.path.join(self.tmp, "nope.md"), code=1))
        self.assertEqual(self.board()["contracts"]["C1"]["version"], 1)


class StubHelpers(Base):
    def commit_in(self, wt, files, msg):
        for name, text in files.items():
            write(os.path.join(wt, name), text)
        git(wt, "add", "-A")
        git(wt, "commit", "-qm", msg)
        return git(wt, "rev-parse", "HEAD")

    def stub_pair(self):
        self.cli("new", "impl", "--no-qc")
        self.cli("new", "caller", "--no-qc")
        path = os.path.join(self.tmp, "c.md")
        write(path, CONTRACT)
        self.cli("contract", "add", path, "--implementer", "T001", "--callers", "T002", "--stubs")

    def worktree(self, tid, resume=False):
        """A worker's worktree: on the task branch at its base commit, or on the existing branch."""
        self.agents += 1
        wt = os.path.join(self.root, ".claude", "worktrees", f"agent-{tid}-{self.agents}")
        t = self.board()["tasks"][tid]
        git(self.root, "worktree", "add", "-q", wt, "-b", f"worktree-agent-{tid}-{self.agents}")
        if resume:
            git(wt, "checkout", "-q", t["branch"])
        else:
            git(wt, "checkout", "-qB", t["branch"], t["base_commit"])
        return wt

    def read(self, *parts):
        with open(os.path.join(*parts), encoding="utf-8") as f:
            return f.read()


class Stubs(StubHelpers):
    def test_caller_starts_from_stub_commit_and_merges_without_it(self):
        self.stub_pair()
        self.assertIn("Stubs first", self.cli("brief", "T001"))
        self.assertIn("wait  T002: waiting for C1 v1 stubs from T001", self.cli("next"))
        self.cli("start", "T001")
        wt1 = self.fake_worker("T001", {"lib.txt": "stub\n"})
        stub = git(wt1, "rev-parse", "HEAD")
        out = self.cli("stubs-done", "T001", "--commit", stub[:10], "--agent", "a1", "--worktree", wt1)
        self.assertIn(f"OK T001: stub commit {stub[:10]} recorded for C1", out)
        self.assertIn("RESUME-WORKER a1 T001: stub commit recorded", out)
        self.assertIn("START T002", out)
        self.cli("start", "T002")
        t2 = self.board()["tasks"]["T002"]
        self.assertEqual((t2["base_commit"], t2["stub_base"]), (stub, stub))
        self.assertIn("## Stub base", self.cli("brief", "T002"))
        self.assertIn(f"stub commit is {stub[:10]}", self.cli("brief", "T001"))
        wt2 = self.fake_worker("T002", {"use.txt": "uses f\n"})  # starts from the stub commit
        self.assertTrue(os.path.exists(os.path.join(wt2, "lib.txt")))
        out = self.cli("worker-done", "T002", "--agent", "a2", "--worktree", wt2)
        self.assertIn(f"kept on stub commit {stub[:10]} until T001 (RUNNING) merges", out)
        self.assertIn("T002 READY", out)
        self.assertEqual(self.cli("check-diff", "T002").strip(), "OK no undeclared exclusive resources")
        self.commit_in(wt1, {"lib.txt": "real\n"}, "feat(core): real f")
        self.commit_main("f.txt", "moved\n")  # main moves on while both work
        self.cli("worker-done", "T001", "--agent", "a1", "--worktree", wt1)
        self.assertIn("DONE T001", self.cli("integrate", "T001"))
        self.assertIn("DONE T002", self.cli("integrate", "T002"))
        with open(os.path.join(self.root, "lib.txt"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "real\n")
        self.assertTrue(os.path.exists(os.path.join(self.root, "use.txt")))
        files = git(self.root, "show", "--name-only", "--format=", "HEAD").split()
        self.assertIn("use.txt", files)
        self.assertNotIn("lib.txt", files)  # the stub commit was dropped, not replayed over the real code

    def test_moved_stubs_tell_running_callers_to_rebase(self):
        self.stub_pair()
        self.cli("start", "T001")
        wt1 = self.fake_worker("T001", {"lib.txt": "stub\n"})
        old = git(wt1, "rev-parse", "HEAD")
        self.cli("stubs-done", "T001", "--commit", old, "--agent", "a1", "--worktree", wt1)
        self.cli("start", "T002")
        new = self.commit_in(wt1, {"lib.txt": "stub v2\n"}, "chore(core): stubs for C1 v2")
        out = self.cli("stubs-done", "T001", "--commit", new, "--agent", "a1", "--worktree", wt1)
        self.assertIn(f"MESSAGE-WORKER T002: C1 stubs moved to {new[:10]}: in your worktree run "
                      f"`git rebase --onto {new} {old}`", out)
        t2 = self.board()["tasks"]["T002"]  # asked to move; the board records the move once it happened
        self.assertEqual((t2["stub_base"], t2["stub_target"]), (old, new))


class StubsStage3(StubHelpers):
    def test_three_task_chain_merges_in_order_without_any_stubs(self):
        for name in ("store", "service", "command"):
            self.cli("new", name, "--no-qc")
        f = os.path.join(self.tmp, "c.md")
        write(f, CONTRACT)
        self.cli("contract", "add", f, "--implementer", "T001", "--callers", "T002", "--stubs")
        self.cli("contract", "add", f, "--implementer", "T002", "--callers", "T003", "--stubs")
        self.cli("start", "T001")
        wt1 = self.fake_worker("T001", {"lib1.txt": "stub\n"})
        self.cli("stubs-done", "T001", "--commit", git(wt1, "rev-parse", "HEAD"), "--agent", "a1", "--worktree", wt1)
        self.assertIn("waiting for C2 v1 stubs from T002", self.cli("next"))
        self.cli("start", "T002")
        wt2 = self.fake_worker("T002", {"lib2.txt": "stub\n"})
        s2 = git(wt2, "rev-parse", "HEAD")
        self.cli("stubs-done", "T002", "--commit", s2, "--agent", "a2", "--worktree", wt2)
        self.cli("start", "T003")
        self.assertEqual(self.board()["tasks"]["T003"]["stub_base"], s2)
        wt3 = self.fake_worker("T003", {"use.txt": "uses both\n"})
        self.assertTrue(os.path.exists(os.path.join(wt3, "lib1.txt")) and os.path.exists(os.path.join(wt3, "lib2.txt")))
        self.commit_in(wt1, {"lib1.txt": "real1\n"}, "feat(core): real 1")
        self.commit_in(wt2, {"lib2.txt": "real2\n"}, "feat(core): real 2")
        self.commit_main("f.txt", "moved\n")
        self.assertIn("until T002 (RUNNING) merges", self.cli("worker-done", "T003", "--agent", "a3", "--worktree", wt3))
        self.assertIn("until T001 (RUNNING) merges", self.cli("worker-done", "T002", "--agent", "a2", "--worktree", wt2))
        self.cli("worker-done", "T001", "--agent", "a1", "--worktree", wt1)
        self.assertIn("wait  T003: merges after T002", self.cli("next"))
        for tid in ("T001", "T002", "T003"):
            self.assertIn(f"DONE {tid}", self.cli("integrate", tid))
        self.assertEqual((self.read(self.root, "lib1.txt"), self.read(self.root, "lib2.txt")), ("real1\n", "real2\n"))
        files = git(self.root, "show", "--name-only", "--format=", "HEAD").split()
        self.assertIn("use.txt", files)
        self.assertFalse({"lib1.txt", "lib2.txt"} & set(files))
        self.assertIn("refs/dispatcher/stubs/C1-v1", git(self.root, "for-each-ref", "refs/dispatcher"))
        self.cli("cleanup")
        self.assertEqual(git(self.root, "for-each-ref", "refs/dispatcher"), "")

    def test_contract_change_after_the_implementers_branch_was_rebased(self):
        self.stub_pair()
        self.cli("start", "T001")
        wt1 = self.fake_worker("T001", {"lib.txt": "stub\n"})
        s1 = git(wt1, "rev-parse", "HEAD")
        self.cli("stubs-done", "T001", "--commit", s1, "--agent", "a1", "--worktree", wt1)
        self.cli("start", "T002")
        wt2 = self.fake_worker("T002", {"use.txt": "uses f\n"})
        self.commit_in(wt1, {"lib.txt": "real v1\n"}, "feat(core): real f")
        self.commit_main("f.txt", "moved\n")
        self.cli("worker-done", "T001", "--agent", "a1", "--worktree", wt1)  # rebased onto main: S1 rewritten
        self.assertNotIn(s1, git(self.root, "rev-list", "dispatch/T001"))
        f2 = os.path.join(self.tmp, "c2.md")
        write(f2, CONTRACT.replace("x + 1", "x + 2"))
        out = self.cli("contract", "set", "C1", f2)
        self.assertIn("RESUME-WORKER a1 T001: contract C1 changed to v2", out)  # READY -> back to its worker
        self.assertIn("report `STATUS: STUBS`", out)
        s1v2 = self.commit_in(wt1, {"lib.txt": "real v2\n"}, "chore(core): stubs for C1 v2")
        out = self.cli("stubs-done", "T001", "--commit", s1v2, "--agent", "a1", "--worktree", wt1)
        # T002 still sits on the ORIGINAL stub commit, which T001's branch no longer contains
        self.assertIn(f"MESSAGE-WORKER T002: C1 stubs moved to {s1v2[:10]}: in your worktree run "
                      f"`git rebase --onto {s1v2} {s1}`", out)
        self.assertEqual(self.board()["tasks"]["T002"]["stub_base"], s1)
        git(wt2, "rebase", "-q", "--onto", s1v2, s1)
        self.assertIn(f"kept on stub commit {s1v2[:10]}", self.cli("worker-done", "T002", "--agent", "a2", "--worktree", wt2))
        self.cli("worker-done", "T001", "--agent", "a1", "--worktree", wt1)
        self.assertIn("DONE T001", self.cli("integrate", "T001"))
        self.assertIn("DONE T002", self.cli("integrate", "T002"))
        self.assertEqual(self.read(self.root, "lib.txt"), "real v2\n")
        files = git(self.root, "show", "--name-only", "--format=", "HEAD").split()
        self.assertIn("use.txt", files)
        self.assertNotIn("lib.txt", files)  # neither stub commit was replayed

    def test_chain_caller_moves_only_after_the_middle_implementer_republishes(self):
        for name in ("store", "service", "command", "command2"):
            self.cli("new", name, "--no-qc")
        f = os.path.join(self.tmp, "c.md")
        write(f, CONTRACT)
        self.cli("contract", "add", f, "--implementer", "T001", "--callers", "T002,T003,T004", "--stubs")
        self.cli("contract", "add", f, "--implementer", "T002", "--callers", "T003,T004", "--stubs")
        self.cli("start", "T001")
        wt1 = self.fake_worker("T001", {"lib1.txt": "stub\n"})
        s1 = git(wt1, "rev-parse", "HEAD")
        self.cli("stubs-done", "T001", "--commit", s1, "--agent", "a1", "--worktree", wt1)
        self.cli("start", "T002")
        wt2 = self.fake_worker("T002", {"lib2.txt": "stub\n"})
        s2 = git(wt2, "rev-parse", "HEAD")
        self.cli("stubs-done", "T002", "--commit", s2, "--agent", "a2", "--worktree", wt2)
        self.cli("start", "T003")
        wt3 = self.fake_worker("T003", {"use.txt": "u\n"})
        f2 = os.path.join(self.tmp, "c2.md")
        write(f2, CONTRACT.replace("x + 1", "x + 2"))
        self.cli("contract", "set", "C1", f2)
        s1v2 = self.commit_in(wt1, {"lib1.txt": "stub v2\n"}, "chore(core): stubs for C1 v2")
        out = self.cli("stubs-done", "T001", "--commit", s1v2, "--agent", "a1", "--worktree", wt1)
        self.assertIn(f"RESUME-WORKER a2 T002: C1 stubs moved to {s1v2[:10]}: in your worktree run "
                      f"`git rebase --onto {s1v2} {s1}`", out)
        self.assertIn("report `STATUS: STUBS` again", out)
        self.assertNotIn("T003: C1 stubs moved", out)  # its base is T002's stub commit: moving it now drops C2
        self.assertIn("wait  T004: stubs of C1, C2 are not in one line yet", self.cli("next"))
        git(wt2, "rebase", "-q", "--onto", s1v2, s1)
        s2b = git(wt2, "rev-parse", "HEAD")
        out = self.cli("stubs-done", "T002", "--commit", s2b, "--agent", "a2", "--worktree", wt2)
        self.assertIn(f"`git rebase --onto {s2b} {s2}`", out)
        self.assertIn("START T004", out)
        git(wt3, "rebase", "-q", "--onto", s2b, s2)
        self.assertIn(f"kept on stub commit {s2b[:10]}", self.cli("worker-done", "T003", "--agent", "a3", "--worktree", wt3))
        self.assertEqual((self.read(wt3, "lib1.txt"), self.read(wt3, "lib2.txt")), ("stub v2\n", "stub\n"))
        self.cli("start", "T004")
        self.assertEqual(self.board()["tasks"]["T004"]["stub_base"], s2b)

    def test_callers_of_a_merged_implementer_start_from_the_target(self):
        self.stub_pair()
        self.cli("start", "T001")
        wt1 = self.fake_worker("T001", {"lib.txt": "real\n"})  # skipped the stubs step
        self.assertIn("WARNING: T001 finished without a stub commit for C1",
                      self.cli("worker-done", "T001", "--agent", "a1", "--worktree", wt1))
        self.cli("integrate", "T001")
        self.assertIn("START T002", self.cli("next"))
        self.cli("start", "T002")
        t2 = self.board()["tasks"]["T002"]
        self.assertEqual((t2["base_commit"], t2.get("stub_base")), (git(self.root, "rev-parse", "main"), None))

    def test_stub_move_is_recorded_only_once_the_caller_moved(self):
        self.stub_pair()
        self.cli("start", "T001")
        wt1 = self.fake_worker("T001", {"lib.txt": "stub\n"})
        old = git(wt1, "rev-parse", "HEAD")
        self.cli("stubs-done", "T001", "--commit", old, "--agent", "a1", "--worktree", wt1)
        self.cli("start", "T002")
        wt2 = self.fake_worker("T002", {"use.txt": "u\n"})
        new = self.commit_in(wt1, {"lib.txt": "stub v2\n"}, "chore(core): stubs for C1 v2")
        self.cli("stubs-done", "T001", "--commit", new, "--agent", "a1", "--worktree", wt1)
        t2 = self.board()["tasks"]["T002"]
        self.assertEqual((t2["stub_base"], t2["stub_target"]), (old, new))
        out = self.cli("worker-done", "T002", "--agent", "a2", "--worktree", wt2)
        self.assertIn(f"not on the new stub commit {new[:10]} yet", out)
        self.assertIn("RESUME-WORKER a2 T002", out)
        self.assertEqual(self.board()["tasks"]["T002"]["fail_rounds"], 0)
        git(wt2, "rebase", "-q", "--onto", new, old)
        out = self.cli("worker-done", "T002", "--agent", "a2", "--worktree", wt2)
        self.assertIn(f"kept on stub commit {new[:10]}", out)
        t2 = self.board()["tasks"]["T002"]
        self.assertEqual((t2["stub_base"], t2.get("stub_target")), (new, None))

    def test_queued_caller_waits_for_stubs_of_the_new_version(self):
        self.stub_pair()
        self.cli("start", "T001")
        wt1 = self.fake_worker("T001", {"lib.txt": "stub\n"})
        self.cli("stubs-done", "T001", "--commit", git(wt1, "rev-parse", "HEAD"), "--agent", "a1", "--worktree", wt1)
        f2 = os.path.join(self.tmp, "c2.md")
        write(f2, CONTRACT.replace("x + 1", "x + 2"))
        self.assertIn("report `STATUS: STUBS`", self.cli("contract", "set", "C1", f2))
        self.assertIn("wait  T002: waiting for C1 v2 stubs from T001", self.cli("next"))

    def test_refusals_before_dispatch(self):
        for name in ("a", "b", "c"):
            self.cli("new", name)
        f = os.path.join(self.tmp, "c.md")
        write(f, CONTRACT)
        self.cli("contract", "add", f, "--implementer", "T001", "--callers", "T003", "--stubs")
        self.assertIn("two unrelated stub commits",
                      self.cli("contract", "add", f, "--implementer", "T002", "--callers", "T003", "--stubs", code=1))
        self.cli("start", "T002")
        self.cli("new", "d")
        self.assertIn("T002 already started",
                      self.cli("contract", "add", f, "--implementer", "T002", "--callers", "T004", "--stubs", code=1))

    def test_stubs_older_than_a_depends_merge_wait_for_the_implementer(self):
        self.cli("new", "impl", "--no-qc")
        self.cli("dispatch", "other", "--no-qc")
        self.cli("new", "caller", "--no-qc", "--depends", "T002")
        f = os.path.join(self.tmp, "c.md")
        write(f, CONTRACT)
        self.cli("contract", "add", f, "--implementer", "T001", "--callers", "T003", "--stubs")
        self.cli("start", "T001")
        wt1 = self.fake_worker("T001", {"lib.txt": "stub\n"})
        self.cli("stubs-done", "T001", "--commit", git(wt1, "rev-parse", "HEAD"), "--agent", "a1", "--worktree", wt1)
        self.cli("worker-done", "T002", "--agent", "a2", "--worktree", self.fake_worker("T002", {"o.txt": "o\n"}))
        self.cli("integrate", "T002")
        self.assertIn("wait  T003: C1 stubs predate T002's merge", self.cli("next"))

    def test_every_path_keeps_stubs_until_the_implementer_merges(self):
        self.stub_pair()
        self.cli("start", "T001")
        wt1 = self.fake_worker("T001", {"lib.txt": "stub\n"})
        stub = git(wt1, "rev-parse", "HEAD")
        self.cli("stubs-done", "T001", "--commit", stub, "--agent", "a1", "--worktree", wt1)
        self.cli("start", "T002")
        wt2 = self.fake_worker("T002", {"lib.txt": "caller edited the stub\n"})
        write(os.path.join(wt2, "loose.txt"), "not committed\n")
        self.assertIn("uncommitted change", self.cli("worker-done", "T002", "--agent", "a2", "--worktree", wt2))
        os.remove(os.path.join(wt2, "loose.txt"))
        self.cli("worker-done", "T002", "--agent", "a2", "--worktree", wt2)
        self.assertIn(f"kept on stub commit {stub[:10]}", self.cli("rebase", "T002"))
        self.assertTrue(os.path.exists(os.path.join(wt2, "lib.txt")))
        self.commit_in(wt1, {"lib.txt": "real\n"}, "feat(core): real")
        self.cli("worker-done", "T001", "--agent", "a1", "--worktree", wt1)
        self.cli("integrate", "T001")
        out = self.cli("integrate", "T002", code=None)  # T002 edited T001's file: conflict
        self.assertIn(f"git rebase --onto main {stub[:10]}", out)

    def test_recovery_before_stubs_done(self):
        self.stub_pair()
        self.cli("start", "T001")
        self.cli("pause", "--reason", "quota", "--interrupt", "T001")
        self.assertIn("RESUME T001", self.cli("unpause"))
        self.assertIn("wait  T002: waiting for C1 v1 stubs from T001", self.cli("next"))
        self.assertIn("SPAWN worker T001", self.cli("respawn", "T001"))
        self.assertIn("Stubs first", self.cli("brief", "T001"))

    def test_recovery_after_stubs_done(self):
        self.stub_pair()
        self.cli("start", "T001")
        wt1 = self.fake_worker("T001", {"lib.txt": "stub\n"})
        stub = git(wt1, "rev-parse", "HEAD")
        self.cli("stubs-done", "T001", "--commit", stub, "--agent", "a1", "--worktree", wt1)
        self.cli("start", "T002")
        wt2 = self.fake_worker("T002", {"use.txt": "u\n"})
        self.cli("pause", "--reason", "quota", "--interrupt", "T001,T002")
        self.cli("unpause")
        self.cli("respawn", "T001")
        self.cli("respawn", "T002")
        self.assertIn(f"stub commit is {stub[:10]}", self.cli("brief", "T001"))
        b2 = self.cli("brief", "T002")
        self.assertIn("## Stub base", b2)
        self.assertIn("git checkout dispatch/T002", b2)
        wt1 = self.worktree("T001", resume=True)  # the respawned worker
        self.commit_in(wt1, {"lib.txt": "real\n"}, "feat(core): real")
        self.assertIn("until T001 (RUNNING) merges", self.cli("worker-done", "T002", "--agent", "b2", "--worktree", wt2))
        self.cli("worker-done", "T001", "--agent", "b1", "--worktree", wt1)
        self.assertIn("DONE T001", self.cli("integrate", "T001"))
        self.assertIn("DONE T002", self.cli("integrate", "T002"))
        self.assertEqual(self.read(self.root, "lib.txt"), "real\n")


class StubsTestFirst(StubHelpers):
    CONFIG = {"tdd": {"test_paths": ["tests/**"]}}

    def test_stubs_then_failing_tests_then_change(self):
        self.cli("new", "impl", "--no-qc", "--tdd")
        self.cli("new", "caller", "--no-qc")
        f = os.path.join(self.tmp, "c.md")
        write(f, CONTRACT)
        self.cli("contract", "add", f, "--implementer", "T001", "--callers", "T002", "--stubs")
        brief = self.cli("brief", "T001")
        self.assertIn("failing-tests commit comes right after the stub commit", brief)
        self.assertIn("first commit on the branch after your stub commit", brief)
        self.cli("start", "T001")
        wt = self.worktree("T001")
        stub = self.commit_in(wt, {"lib.txt": "stub\n"}, "chore(core): stubs for C1")
        self.cli("stubs-done", "T001", "--commit", stub, "--agent", "a1", "--worktree", wt)
        self.commit_in(wt, {"tests/t.txt": "test\n"}, "test(core): f")
        self.commit_in(wt, {"lib.txt": "real\n"}, "feat(core): f")
        self.cli("worker-done", "T001", "--agent", "a1", "--worktree", wt)
        self.assertIn("DONE T001", self.cli("integrate", "T001"))


class Cleanup(Base):
    def test_keeps_dirty_worktree_and_unmerged_cancelled_branch(self):
        self.cli("dispatch", "x")
        wt = self.fake_worker("T001", {"x.txt": "x\n"})
        self.cli("set", "T001", f"worktree={wt}", "status=CANCELLED")
        write(os.path.join(wt, "y.txt"), "dirty\n")
        out = self.cli("cleanup")
        self.assertIn("FAILED has 1 uncommitted change(s)", out)
        self.assertIn("kept dispatch/T001", out)
        self.assertTrue(os.path.isdir(wt))
        self.cli("cleanup", "--force")
        self.assertFalse(os.path.isdir(wt))
        self.assertEqual(git(self.root, "branch", "--list", "dispatch/T001"), "")


class Pause(Base):
    def test_pause_interrupts_and_holds_spawns_until_unpause(self):
        self.cli("dispatch", "x")
        self.cli("new", "y")
        self.assertIn("PAUSED (quota)", self.cli("pause", "--reason", "quota", "--interrupt", "T001"))
        t = self.board()["tasks"]["T001"]
        self.assertEqual((t["status"], t["fail_rounds"], t["agent"]), ("INTERRUPTED", 0, None))
        out = self.cli("next")
        self.assertIn("PAUSED (quota", out)
        self.assertNotIn("START", out)
        self.assertNotIn("RESUME", out)
        self.assertIn("WAIT T002: dispatcher paused", self.cli("start", "T002"))
        self.assertIn("dispatcher paused", self.cli("respawn", "T001", code=1))
        self.assertIn("mode: PAUSED (quota", self.cli("status"))
        out = self.cli("unpause")
        self.assertIn("START T002", out)
        self.assertIn("RESUME T001 (INTERRUPTED)", out)

    def test_review_spawns_after_unpause(self):
        self.cli("dispatch", "x")
        wt = self.fake_worker("T001", {"x.txt": "x\n"})
        self.cli("pause")
        out = self.cli("worker-done", "T001", "--agent", "a1", "--worktree", wt)
        self.assertIn("T001 REVIEW", out)
        self.assertNotIn("SPAWN reviewer", out)
        self.assertIn("SPAWN reviewer T001", self.cli("unpause"))


class Approval(Base):
    CONFIG = {"integration": "confirm"}

    def ready(self, desc, files, *args):
        tid = new_id(self.cli("dispatch", desc, "--no-qc", *args))
        wt = self.fake_worker(tid, files)
        self.assertIn(f"{tid} READY", self.cli("worker-done", tid, "--agent", f"a-{tid}", "--worktree", wt))
        return tid

    def test_group_by_area_approve_then_integrate(self):
        self.ready("a", {"a.txt": "a\n"}, "--areas", "core")
        self.ready("b", {"b.txt": "b\n"}, "--areas", "core")
        out = self.cli("next")
        self.assertIn("APPROVE T001,T002: a; b (+2 -0, 2 files)", out)
        self.assertNotIn("INTEGRATE", out)
        self.assertIn("waiting for the user's approval", self.cli("integrate", "T001", code=2))
        self.assertIn("READY (awaiting approval)", self.cli("status"))
        self.assertIn("INTEGRATE T001", self.cli("approve", "T001", "T002"))
        self.assertIn("DONE T001", self.cli("integrate", "T001"))
        self.assertIn("DONE T002", self.cli("integrate", "T002"))

    def test_same_backlog_entry_waits_for_its_siblings(self):
        self.ready("a", {"a.txt": "a\n"}, "--backlog", "B001")
        self.cli("dispatch", "b", "--backlog", "B001")
        out = self.cli("next")
        self.assertIn("wait  T001: approval waits for T002 (RUNNING) (same backlog entry)", out)
        self.assertNotIn("APPROVE", out)

    def test_reject_sends_it_back_and_clears_approval(self):
        self.ready("a", {"a.txt": "a\n"})
        self.cli("approve", "T001")
        self.assertIn("RESUME-WORKER a-T001 T001: rename it", self.cli("reject", "T001", "rename it"))
        t = self.board()["tasks"]["T001"]
        self.assertEqual((t["status"], t["approved"]), ("RUNNING", False))


class TddConfig(Base):
    def test_false_turns_test_first_off_and_other_values_are_refused(self):
        self.set_config(tdd=False)
        self.cli("status")  # used to crash every command
        self.assertNotIn("tdd=yes", self.cli("new", "x", "--type", "fix"))
        self.set_config(tdd="yes")
        self.assertIn("tdd must be an object", self.cli("status", code=1))
        self.set_local(tdd=False)  # the local file wins: off on this machine
        self.cli("status")


class TestFirst(Base):
    CONFIG = {"tdd": {"test_paths": ["tests/**"]}}

    def setUp(self):
        super().setUp()
        # A test file names the file the change must create; it passes once that file exists.
        write(os.path.join(self.root, "check.py"),
              "import os, sys\nsys.exit(0 if all(os.path.exists(open(f).read().strip()) for f in sys.argv[1:]) else 1)\n")
        git(self.root, "add", "check.py")
        git(self.root, "commit", "-qm", "check")
        self.set_config(commands={"test_files": {"cwd": ".", "run": f'"{sys.executable}" check.py {{files}}'}})

    def worker(self, tid, *commits):
        self.agents += 1
        wt = os.path.join(self.root, ".claude", "worktrees", f"agent-{tid}-{self.agents}")
        t = self.board()["tasks"][tid]
        git(self.root, "worktree", "add", "-q", wt, "-b", f"worktree-agent-{tid}-{self.agents}")
        git(wt, "checkout", "-qB", t["branch"], t["base_commit"])
        for i, files in enumerate(commits):
            for name, text in files.items():
                write(os.path.join(wt, name), text)
            git(wt, "add", "-A")
            git(wt, "commit", "-qm", f"step {i}")
        self.cli("worker-done", tid, "--agent", "a1", "--worktree", wt)
        return wt

    def test_fixes_default_on_others_opt_in(self):
        self.assertIn("tdd=yes", self.cli("new", "x", "--type", "fix"))
        self.assertNotIn("tdd=yes", self.cli("new", "x"))
        self.assertIn("tdd=yes", self.cli("new", "x", "--tdd"))
        self.assertNotIn("tdd=yes", self.cli("new", "x", "--type", "fix", "--no-tdd"))
        self.cli("start", "T001")
        brief = self.cli("brief", "T001")
        self.assertIn("## Test first", brief)
        self.assertIn("check.py {files}", brief)
        self.assertNotIn("## Test first", self.cli("brief", "T002"))

    def test_red_then_green_merges(self):
        self.cli("dispatch", "fix it", "--type", "fix", "--no-qc")
        self.worker("T001", {"tests/t.txt": "impl.txt\n"}, {"impl.txt": "done\n"})
        self.assertIn("DONE T001", self.cli("integrate", "T001"))

    def test_mixed_first_commit_or_passing_tests_go_back(self):
        self.cli("dispatch", "fix a", "--type", "fix", "--no-qc")
        self.worker("T001", {"tests/t.txt": "impl.txt\n", "impl.txt": "x\n"}, {"other.txt": "y\n"})
        self.assertIn("must contain only the new failing tests", self.cli("integrate", "T001", code=1))
        self.cli("dispatch", "fix b", "--type", "fix", "--no-qc")
        wt = self.worker("T002", {"tests/u.txt": "f.txt\n"}, {"g.txt": "g\n"})
        self.assertIn("already pass without the change", self.cli("integrate", "T002", code=1))
        self.assertEqual(git(wt, "rev-parse", "--abbrev-ref", "HEAD"), "dispatch/T002")

    def test_files_left_by_the_test_run_dont_strand_the_task(self):
        # The test command writes result.txt and fails; the change commit adds result.txt. Switching
        # back from the tests commit used to fail on the leftover file and leave T001 INTEGRATING.
        write(os.path.join(self.root, "leave.py"), "open('result.txt', 'w').write('x')\nraise SystemExit(1)\n")
        git(self.root, "add", "leave.py")
        git(self.root, "commit", "-qm", "leave")
        self.set_config(commands={"test_files": {"cwd": ".", "run": f'"{sys.executable}" leave.py {{files}}'}})
        self.cli("dispatch", "fix it", "--type", "fix", "--no-qc")
        self.worker("T001", {"tests/t.txt": "x\n"}, {"result.txt": "real\n"})
        self.assertIn("DONE T001", self.cli("integrate", "T001"))
        self.assertEqual(git(self.root, "show", "main:result.txt"), "real")

    def test_without_test_command_only_the_shape_is_checked(self):
        self.set_config(commands={})
        self.cli("dispatch", "fix it", "--type", "fix", "--no-qc")
        self.worker("T001", {"tests/t.txt": "f.txt\n"}, {"g.txt": "g\n"})
        out = self.cli("integrate", "T001")
        self.assertIn("run check skipped", out)
        self.assertIn("DONE T001", out)

    def test_tdd_flag_needs_config(self):
        self.set_config(tdd=None)
        self.assertIn("tdd is not configured", self.cli("new", "x", "--tdd", code=1))


class Notes(Base):
    def test_reviewer_rules_are_embedded_uncapped(self):
        rules = "Search existing validators before adding one.\n" * 50 + "FINAL REVIEW RULE"
        write(os.path.join(self.root, ".claude", "dispatcher.md"),
              "## Workers\nWorker guidance.\n\n## Reviewers\n" + rules +
              "\n\n## Orchestrator\nPRIVATE RULE\n")
        self.cli("dispatch", "x")
        brief = self.cli("brief", "T001")
        self.assertIn("## Reviewer rules (workers self-check; reviewers enforce)\n" + rules, brief)
        self.assertIn("Worker guidance.", brief)
        self.assertNotIn("PRIVATE RULE", brief)
        self.assertNotIn("[truncated:", brief)

    def test_no_reviewer_section_means_no_reviewer_rules_in_brief(self):
        for notes in (None, "## Workers\nWorker guidance.\n", "## Reviewers\n\n## Workers\nGuidance."):
            with self.subTest(notes=notes):
                if notes is not None:
                    write(os.path.join(self.root, ".claude", "dispatcher.md"), notes)
                tid = new_id(self.cli("dispatch", "x"))
                self.assertNotIn("## Reviewer rules", self.cli("brief", tid))

    def test_worker_notes_keep_the_800_character_cap(self):
        workers = "w" * 800 + "WORKER TAIL MUST BE OMITTED"
        write(os.path.join(self.root, ".claude", "dispatcher.md"),
              "## Workers\n" + workers + "\n\n## Reviewers\nReviewer guidance.")
        self.cli("dispatch", "x")
        brief = self.cli("brief", "T001")
        self.assertIn("w" * 800 + "\n[truncated: read .claude/dispatcher.md]", brief)
        self.assertNotIn("WORKER TAIL MUST BE OMITTED", brief)
        self.assertIn("## Reviewer rules", brief)
        self.assertIn("Reviewer guidance.", brief)

    def test_session_gets_all_notes_workers_get_their_section(self):
        write(os.path.join(self.root, ".claude", "dispatcher.md"),
              "Orchestrator rule ZETA.\n\n## Workers\nWorker rule OMEGA.\n")
        ctx = self.hook(self.root)
        self.assertIn("## Project dispatcher notes", ctx)
        self.assertIn("ZETA", ctx)
        self.assertLessEqual(len(ctx), 9500)
        self.cli("dispatch", "x")
        brief = self.cli("brief", "T001")
        self.assertIn("Worker rule OMEGA.", brief)
        self.assertNotIn("ZETA", brief)
        self.assertIn("notes: .claude/dispatcher.md", self.cli("status"))

    def test_long_notes_are_capped(self):
        write(os.path.join(self.root, ".claude", "dispatcher.md"), "word " * 2000)
        ctx = self.hook(self.root)
        self.assertIn("[truncated: read .claude/dispatcher.md]", ctx)
        self.assertLessEqual(len(ctx), 9500)


class Recall(Base):
    def test_related_past_work_in_brief(self):
        recs = [{"task": "T101", "title": "cache user sessions in redis", "type": ["feature"], "areas": ["core"],
                 "mergedAt": "2026-10-01T10:00:00"},
                {"task": "T102", "title": "fix login page colors", "type": ["fix"], "areas": ["ui"],
                 "mergedAt": "2026-10-02T10:00:00"}]
        write(os.path.join(self.root, ".claude", "history.jsonl"), "".join(json.dumps(r) + "\n" for r in recs))
        tid = new_id(self.cli("dispatch", "speed up the user sessions lookup", "--areas", "api"))
        brief = self.cli("brief", tid)
        self.assertIn("## Related past work", brief)
        self.assertIn("- T101 2026-10-01 feat(core): cache user sessions in redis", brief)
        self.assertNotIn("login page", brief)

    def test_no_history_no_section(self):
        self.cli("dispatch", "x")
        self.assertNotIn("Related past work", self.cli("brief", "T001"))


class Agents(unittest.TestCase):
    def test_worker_has_a_tool_allowlist_without_agent(self):
        with open(os.path.join(PLUGIN, "agents", "worker.md"), encoding="utf-8") as f:
            head = f.read().split("---")[1]
        tools = [l for l in head.splitlines() if l.startswith("tools:")]
        self.assertEqual(len(tools), 1)
        self.assertIn("Edit", tools[0])
        self.assertNotIn("Agent", tools[0])
