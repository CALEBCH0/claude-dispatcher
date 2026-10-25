"""End-to-end tests: each test builds throwaway git repos and drives the CLI like the orchestrator.
Stdlib only. Run from the plugin root:  python -m unittest discover tests"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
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
        self.assertLess(os.path.getsize(os.path.join(PLUGIN, "protocol.md")), 7000)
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
