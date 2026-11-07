"""Changelog fragments (tags, severity, Why), folding, releases and `recap --why`.
Unit tests for scripts/changelog.py plus end-to-end runs through the CLI."""
import datetime
import os
import subprocess
import sys
import tempfile
import time
import unittest

import test_dispatcher as td
from test_dispatcher import Base, git, write

sys.path.insert(0, os.path.join(td.PLUGIN, "scripts"))
import changelog as cl  # noqa: E402

TODAY = datetime.date.today().isoformat()


def setUpModule():
    td.setUpModule()


class Fragment(unittest.TestCase):
    def test_plain_line_still_parses(self):
        entries, bad = cl.parse_fragment("- fixed: crash on empty input\n")
        self.assertEqual(bad, [])
        self.assertEqual(entries, [{"cat": "Fixed", "tags": [], "text": "crash on empty input", "details": []}])

    def test_tags_and_details(self):
        entries, bad = cl.parse_fragment(
            "Fixed [major, perf]: payload down to 50B\n"
            "  Why: to_json serialized the whole mask\n"
            "  Missed because: no payload size check\n"
            "Changed [breaking schema]: bev_mask is now bev\n"
            "  Migrate: results.bev = BEVResult(...)\n")
        self.assertEqual(bad, [])
        self.assertEqual(entries[0]["tags"], ["major", "perf"])
        self.assertEqual(entries[0]["details"], [("Why", "to_json serialized the whole mask"),
                                                 ("Missed because", "no payload size check")])
        self.assertEqual(entries[1]["tags"], ["breaking", "schema"])
        self.assertEqual(entries[1]["details"], [("Migrate", "results.bev = BEVResult(...)")])

    def test_rejects(self):
        cases = {
            "Fixed [shiny]: x": "unknown tag",
            "Fixed [major]: x": "Why",
            "Fixed [critical]: x\n  Why:   ": "Why",
            "Added [critical]: x\n  Why: y": "only on Fixed",
            "  Why: orphan": "no entry",
            "Improved: x": "category",
            "Fixed: x\n  Why: a\n  Why: b": "twice",
        }
        for text, reason in cases.items():
            entries, bad = cl.parse_fragment(text)
            self.assertTrue(bad, text)
            self.assertIn(reason, " ".join(bad), text)

    def test_minor_fix_needs_no_why(self):
        self.assertEqual(cl.parse_fragment("Fixed: label alignment")[1], [])


class Fold(unittest.TestCase):
    def test_render_into_new_file(self):
        entries, _ = cl.parse_fragment("Fixed [perf, major]: payload down\n  Why: whole mask serialized\n")
        out = cl.fold_changelog("", entries, "T005", areas=["results"], date="2026-05-03")
        self.assertEqual(out, "# Changelog\n\n## Unreleased\n\n### Fixed\n"
                              "- `results` `major` `perf` payload down (T005, 2026-05-03)\n"
                              "  - Why: whole mask serialized\n")

    def test_appends_after_old_entries_keeping_their_details(self):
        old = ("# Changelog\n\n## Unreleased\n\n### Fixed\n- old thing (T001)\n"
               "- `a` `major` older (T002, 2026-01-01)\n  - Why: because\n\n## [0.1.0] - 2026-01-01\n- x\n")
        entries, _ = cl.parse_fragment("Added: new\nFixed: small\n")
        out = cl.fold_changelog(old, entries, "T003", areas=[], date="2026-02-02")
        self.assertIn("### Added\n- new (T003, 2026-02-02)\n\n### Fixed\n- old thing (T001)\n"
                      "- `a` `major` older (T002, 2026-01-01)\n  - Why: because\n- small (T003, 2026-02-02)\n",
                      out)
        self.assertTrue(out.endswith("## [0.1.0] - 2026-01-01\n- x\n"))

    def test_area_equal_to_tag_is_not_repeated(self):
        entries, _ = cl.parse_fragment("Changed [perf]: faster")
        self.assertIn("- `perf` faster", cl.fold_changelog("", entries, "T1", areas=["perf"], date="d"))


class Robustness(unittest.TestCase):
    def test_bracketed_unreleased_heading(self):
        old = "# Changelog\n\n## [Unreleased]\n\n### Fixed\n- a (T1)\n\n## [0.1.0] - 2026-01-01\n- x\n"
        entries, _ = cl.parse_fragment("Added: b")
        out = cl.fold_changelog(old, entries, "T2", date="d")
        self.assertEqual(out.count("Unreleased"), 1)
        self.assertIn("## [Unreleased]\n\n### Added\n- b (T2, d)\n", out)
        self.assertEqual(cl.unreleased_body(out)[0], "### Added")
        self.assertIn("## [Unreleased]\n\n## [0.2.0] - 2026-11-06\n", cl.cut_release(out, "0.2.0", "2026-11-06"))

    def test_text_starting_with_a_tag_name_is_rejected(self):
        self.assertIn("reads as a tag", " ".join(cl.parse_fragment("Fixed: `major` field renamed")[1]))
        self.assertEqual(cl.parse_fragment("Fixed: `major_version` field renamed")[1], [])

    def test_line_endings_are_kept(self):
        d = tempfile.mkdtemp()
        self.addCleanup(td.rmtree, d)
        p = os.path.join(d, "c.md")
        with open(p, "wb") as f:
            f.write(b"# Changelog\r\n\r\n## Unreleased\r\n")
        text, eol = cl.read_text(p)
        self.assertEqual((eol, "\r" in text), ("\r\n", False))
        cl.write_text(p, text + "- more\n", eol)
        with open(p, "rb") as f:
            raw = f.read()
        self.assertEqual(raw.count(b"\r\n"), raw.count(b"\n"))
        cl.write_text(p, "a\n", "\n")
        self.assertEqual(cl.read_text(p), ("a\n", "\n"))
        self.assertEqual(cl.read_text(os.path.join(d, "none.md")), ("", "\n"))


LOG = ("# Changelog\n\n## Unreleased\n\n{unreleased}\n"
       "## [0.3.1] - 2026-10-01\n### Fixed\n- `gui` `critical` thread died (T002, 2026-09-30)\n"
       "  - Why: missing import\n  - Missed because: exceptions swallowed\n- tiny (T003, 2026-09-30)\n\n"
       "## [0.3.0] - 2026-09-01\n### Added\n- first (T001, 2026-08-30)\n")


class Versions(unittest.TestCase):
    def log(self, unreleased):
        return LOG.format(unreleased=unreleased)

    def test_current_version_is_newest_heading(self):
        self.assertEqual(cl.current_version(self.log("")), "0.3.1")
        self.assertIsNone(cl.current_version("# Changelog\n\n## Unreleased\n"))

    def test_semver_suggestions(self):
        s = lambda body, cur="1.2.3": cl.suggest_version(self.log(body), "semver", cur, "2026-11-06")[0]
        self.assertEqual(s("### Fixed\n- a (T9, d)\n"), "1.2.4")
        self.assertEqual(s("### Added\n- a (T9, d)\n### Fixed\n- b (T9, d)\n"), "1.3.0")
        self.assertEqual(s("### Changed\n- `core` `breaking` a (T9, d)\n"), "2.0.0")
        self.assertEqual(s("### Changed\n- `breaking` a (T9, d)\n", "0.3.1"), "0.4.0")  # 0.x: minor
        self.assertEqual(s("### Fixed\n- a\n", None), "0.1.0")

    def test_calver_suggestions(self):
        s = lambda cur: cl.suggest_version(self.log("### Fixed\n- a\n"), "calver", cur, "2026-11-06")[0]
        self.assertEqual(s("2026.11.2"), "2026.11.3")
        self.assertEqual(s("2026.10.4"), "2026.11.0")
        self.assertEqual(s(None), "2026.11.0")

    def test_cut_release_moves_unreleased_under_a_heading(self):
        out = cl.cut_release(self.log("### Added\n- new (T9, d)\n"), "0.4.0", "2026-11-06")
        self.assertIn("## Unreleased\n\n## [0.4.0] - 2026-11-06\n\n### Added\n- new (T9, d)\n\n## [0.3.1]", out)
        with self.assertRaises(ValueError):
            cl.cut_release(self.log(""), "0.4.0", "2026-11-06")

    def test_bump_version_files(self):
        for text, want in [('[project]\nname = "x"\nversion = "0.3.1"\n', 'version = "0.4.0"'),
                           ('{\n  "name": "x",\n  "version": "0.3.1"\n}\n', '"version": "0.4.0"'),
                           ('__version__ = "0.3.1"\n', '__version__ = "0.4.0"')]:
            new, old = cl.bump_version(text, "0.4.0")
            self.assertEqual(old, "0.3.1")
            self.assertIn(want, new)
        self.assertEqual(cl.bump_version("name = 'x'\n", "1.0.0"), (None, None))

    def test_why_lists_only_critical_and_major_fixes(self):
        text = self.log("### Fixed\n- `models` `major` logits (T9, d)\n  - Why: no sigmoid\n- small (T10, d)\n")
        out = "\n".join(cl.why_lines(text))
        self.assertIn("Unreleased", out)
        self.assertIn("`major` logits", out)
        self.assertIn("Why: no sigmoid", out)
        self.assertIn("0.3.1", out)
        self.assertIn("Missed because: exceptions swallowed", out)
        self.assertNotIn("small", out)
        self.assertNotIn("tiny", out)
        self.assertNotIn("0.3.0", out)  # no severe fixes there


class Integrate(Base):
    def merge(self, fragment, areas="core"):
        self.cli("dispatch", "fix x", "--no-qc", "--no-tdd", "--type", "fix", "--areas", areas)
        wt = self.fake_worker("T001", {"x.txt": "x\n", ".changes/T001.md": fragment})
        self.cli("worker-done", "T001", "--agent", "a1", "--worktree", wt)
        return self.cli("integrate", "T001", code=None)

    def test_fragment_with_tags_and_why_lands_in_changelog(self):
        out = self.merge("Fixed [major]: lane confidences are probabilities\n  Why: sigmoid was missing\n")
        self.assertIn("DONE T001", out)
        log = git(self.root, "show", "main:CHANGELOG.md")
        self.assertIn(f"- `core` `major` lane confidences are probabilities (T001, {TODAY})\n"
                      "  - Why: sigmoid was missing", log)
        self.assertFalse(os.path.exists(os.path.join(self.root, ".changes", "T001.md")))

    def test_major_fix_without_why_goes_back(self):
        out = self.merge("Fixed [major]: lane confidences are probabilities\n")
        self.assertIn("NEEDS_FIX T001", out)
        self.assertIn("Why", out)

    def test_crlf_changelog_stays_crlf(self):
        with open(os.path.join(self.root, "CHANGELOG.md"), "wb") as f:
            f.write(b"# Changelog\r\n\r\n## Unreleased\r\n\r\n### Fixed\r\n- old (T0)\r\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "crlf")
        self.assertIn("DONE T001", self.merge("Fixed: new fix\n"))
        raw = subprocess.run(["git", "show", "main:CHANGELOG.md"], cwd=self.root, env=td.ENV,
                             capture_output=True).stdout
        self.assertIn(b"new fix", raw)
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))

    def test_brief_explains_tags_and_why(self):
        self.cli("dispatch", "fix x", "--type", "fix")
        brief = self.cli("brief", "T001")
        for word in ("critical", "major", "Why:", "Missed because:", "breaking", "Migrate:"):
            self.assertIn(word, brief)


class Release(Base):
    CONFIG = {"versioning": {"scheme": "semver", "files": ["pyproject.toml"], "tag": True}}

    def setUp(self):
        super().setUp()
        write(os.path.join(self.root, "CHANGELOG.md"),
              LOG.format(unreleased="### Added\n- `core` new thing (T009, 2026-11-01)\n"))
        write(os.path.join(self.root, "pyproject.toml"), '[project]\nname = "x"\nversion = "0.3.1"\n')
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "seed")

    def test_preview_then_confirm(self):
        head = git(self.root, "rev-parse", "HEAD")
        out = self.cli("release")
        self.assertIn("RELEASE 0.4.0", out)
        self.assertIn("new thing", out)
        self.assertIn("dispatcher release 0.4.0 --yes", out)
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), head)  # preview changes nothing
        out = self.cli("release", "0.4.0", "--yes")
        self.assertIn("RELEASED 0.4.0", out)
        self.assertEqual(git(self.root, "log", "-1", "--format=%s"), "chore(release): 0.4.0")
        log = git(self.root, "show", "HEAD:CHANGELOG.md")
        self.assertIn("## Unreleased\n\n## [0.4.0] - " + TODAY, log)
        self.assertIn('version = "0.4.0"', git(self.root, "show", "HEAD:pyproject.toml"))
        self.assertEqual(git(self.root, "tag", "--list"), "v0.4.0")
        self.assertEqual(git(self.root, "status", "--porcelain"), "")
        self.assertIn("nothing to release", self.cli("release", "--yes", code=1))

    def test_level_and_explicit_versions(self):
        self.assertIn("RELEASE 0.3.2", self.cli("release", "patch"))
        self.assertIn("RELEASE 1.0.0", self.cli("release", "1.0.0"))
        self.assertIn("not newer than 0.3.1", self.cli("release", "0.3.0", code=1))
        self.assertIn("major, minor, patch", self.cli("release", "huge", code=1))

    def test_refuses_dirty_files_and_running_integration(self):
        write(os.path.join(self.root, "pyproject.toml"), '[project]\nversion = "0.3.1"\n# edit\n')
        self.assertIn("uncommitted changes", self.cli("release", "--yes", code=1))
        git(self.root, "checkout", "--", "pyproject.toml")
        self.cli("dispatch", "x")
        self.cli("set", "T001", "status=INTEGRATING")
        self.assertIn("integrating", self.cli("release", "--yes", code=1))

    def test_reads_the_changelog_after_taking_the_board_lock(self):
        lock = os.path.join(self.root, ".claude", "runtime", "tasks.lock")
        os.makedirs(os.path.dirname(lock), exist_ok=True)
        write(lock, "1")  # an integration holds the board
        proc = subprocess.Popen([sys.executable, td.CLI, "release", "0.4.0", "--yes"], cwd=self.root, env=td.ENV,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8")
        time.sleep(1.5)
        # ...and merges an entry before releasing the lock
        write(os.path.join(self.root, "CHANGELOG.md"), LOG.format(
            unreleased="### Added\n- `core` new thing (T009, 2026-11-01)\n- merged meanwhile (T010, 2026-11-02)\n"))
        git(self.root, "commit", "-qam", "merge T010")
        os.remove(lock)
        out = proc.communicate(timeout=60)[0]
        self.assertEqual(proc.returncode, 0, out)
        release = git(self.root, "show", "HEAD:CHANGELOG.md").split("## [0.4.0]", 1)[1].split("## [0.3.1]")[0]
        self.assertIn("merged meanwhile", release)

    def test_failed_commit_restores_the_files(self):
        write(os.path.join(self.root, ".git", "hooks", "pre-commit"), "#!/bin/sh\nexit 1\n")
        self.assertIn("files restored", self.cli("release", "0.4.0", "--yes", code=1))
        self.assertEqual(git(self.root, "status", "--porcelain"), "")
        self.assertEqual(git(self.root, "tag", "--list"), "")

    def test_needs_versioning_config(self):
        self.set_config(versioning=None)
        self.assertIn("versioning is not configured", self.cli("release", code=1))
        self.set_config(versioning={"scheme": "romver"})
        self.assertIn("versioning.scheme", self.cli("status", code=1))
        self.set_config(versioning=True)
        self.assertIn("versioning must be an object", self.cli("status", code=1))


class RecapWhy(Base):
    def test_recap_why(self):
        write(os.path.join(self.root, "CHANGELOG.md"),
              LOG.format(unreleased="### Fixed\n- `m` `major` logits (T9, d)\n  - Why: no sigmoid\n"))
        out = self.cli("recap", "--why")
        self.assertIn("Why: no sigmoid", out)
        self.assertIn("Missed because: exceptions swallowed", out)
        self.assertNotIn("tiny", out)
        os.remove(os.path.join(self.root, "CHANGELOG.md"))
        self.assertIn("no critical or major fixes", self.cli("recap", "--why"))


if __name__ == "__main__":
    unittest.main()
