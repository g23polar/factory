"""Tests for stalled autonomous jobs: the retry counter, `job retry`, and the
`failed` stage. `gh`, `git` and Orca are faked, so nothing reaches the network.

Run from the repo root: python3 -m unittest discover -s factory/tests
"""

import importlib.machinery
import importlib.util
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

BIN_JOB = Path(__file__).resolve().parents[1] / "bin" / "job"
HEAD = "a" * 40


def load_job(path=BIN_JOB):
    loader = importlib.machinery.SourceFileLoader("factory_job_retry_failed", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class JobTestCase(unittest.TestCase):
    def setUp(self):
        self.mod = load_job()
        self.mod.JOBS = Path(tempfile.mkdtemp()) / "jobs"
        self.mod.JOBS.mkdir()
        self.mod.CONCURRENCY = 2
        self.mod.AUTONOMY = {"poll_minutes": 10, "retries": 1}
        self.mod.CONFIG = {**self.mod.CONFIG, "max_rounds": 3}
        self.mod.LABELS = {"queue": "factory", "needs_info": "factory:needs-info",
                           "needs_human": "factory:needs-human", "failed": "factory:failed"}
        self.issues = []
        self.calls = []
        self.github = []
        self.sent = []
        self.open_prs = []
        self.label_fails = False
        self.timeline = []
        self.comment_id = 100

        def fake_run(cmd, cwd=None, check=True):
            self.calls.append(cmd)
            if cmd[:3] == ["gh", "issue", "list"]:
                out = json.dumps(self.issues)
            elif cmd[:3] == ["gh", "pr", "list"]:
                out = json.dumps(self.open_prs)
            elif cmd[:3] == ["gh", "pr", "view"] and "state" in cmd:
                out = json.dumps({"state": "MERGED"})
            elif cmd[:3] == ["gh", "pr", "view"] and "isDraft" in cmd:
                out = json.dumps({"isDraft": False})
            elif cmd[:3] == ["gh", "label", "create"]:
                out = ""
            elif cmd[:3] == ["gh", "repo", "view"]:
                out = "octo/factory\n"
            elif cmd[:2] == ["gh", "api"] and "/dependencies/blocked_by" in cmd[2]:
                out = "[]"
            elif cmd[:2] == ["gh", "api"] and cmd[2] == "user":
                out = "me\n"
            elif cmd[:4] == ["gh", "api", "-X", "POST"] and cmd[4].endswith("/comments"):
                # A claim comment: GitHub lists it on the issue's timeline.
                self.comment_id += 1
                self.timeline.append({"event": "commented", "id": self.comment_id,
                                      "body": cmd[-1].removeprefix("body="), "author_association": "OWNER"})
                out = json.dumps({"id": self.comment_id})
            elif cmd[:2] == ["gh", "api"] and "/timeline" in cmd[-1]:
                out = json.dumps([self.timeline])
            elif cmd[:3] == ["git", "fetch", "origin"] or cmd[:2] in (["git", "worktree"], ["git", "branch"]):
                out = ""
            elif cmd[:2] == ["git", "status"]:
                out = ""
            elif cmd[:2] == ["git", "rev-list"]:
                out = "1\n"
            elif cmd[:2] == ["git", "rev-parse"]:
                out = HEAD + "\n"
            else:
                raise AssertionError(f"unexpected command: {cmd}")
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
        self.mod.run = fake_run
        self.mod.fetch_issue = lambda n: {"number": int(n), "title": f"issue {n}", "state": "OPEN",
                                          "url": f"u/{n}", "labels": [{"name": "factory"}],
                                          "author": {"login": "octo"}, "body": "", "comments": []}
        self.mod.notify = lambda title, message: self.sent.append((title, message))

        def fake_label(*a, **k):
            self.github.append(("label", a, k))
            if self.label_fails:
                raise self.mod.Refused("gh label failed")
        self.mod.label = fake_label
        self.mod.comment = lambda *a, **k: self.github.append(("comment", a, k))
        for name in ("assign", "orca_sync", "orca_pane", "make_worktree"):
            setattr(self.mod, name, lambda *a, **k: None)
        self.mod.orca = lambda *a: self.github.append(("orca", a)) or True
        self.mod.cost_usd = lambda job: 0.0
        self.worktree = Path(tempfile.mkdtemp())

    def add_issue(self, n):
        self.issues.append({"number": n, "title": f"issue {n}", "labels": [{"name": "factory"}]})

    def add_job(self, n, stage, round=1, **kw):
        job_id = f"{n:03d}-x"
        d = self.mod.JOBS / job_id
        d.mkdir()
        job = {"id": job_id, "issue": n, "stage": stage, "round": round, "round_limit": 3,
               "pr": None, "pr_url": None, "branch": f"factory/{job_id}", "worktree": str(self.worktree),
               "agents": {"reviewers": ["code", "ui"]}, "intake": None, "gate": None, "reviews": {},
               "started": "2026-01-01T00:00:00Z", "ended": None, "autonomous": True, "retries": 0, **kw}
        if job["round"]:
            (d / f"round-{job['round']}").mkdir()
        (d / "job.json").write_text(json.dumps(job))
        return job

    def blocked_build(self, n=14, **kw):
        job = self.add_job(n, "build", **kw)
        (self.mod.JOBS / job["id"] / "build.md").write_text("STATUS: BLOCKED\n\n## Blocked\nno access\n")
        return job

    def failed_gate(self, n=14, round=3, gate="FAIL", commit=HEAD, **kw):
        job = self.add_job(n, "gate", round=round, **kw)
        (self.mod.JOBS / job["id"] / f"round-{round}" / "checks.md").write_text(
            f"GATE: {gate}\nCOMMIT: {commit}\n\nlog\n")
        return job

    def changes_review(self, n=14, round=3, verdicts=("PASS", "CHANGES"), **kw):
        job = self.add_job(n, "review", round=round, **kw)
        for r, v in zip(("code", "ui"), verdicts):
            if v:
                (self.mod.JOBS / job["id"] / f"round-{round}" / f"review-{r}.md").write_text(f"VERDICT: {v}\n")
        return job

    def saved(self, job_id):
        return json.loads((self.mod.JOBS / job_id / "job.json").read_text())

    def main(self, *argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        real_stdin = self.mod.sys.stdin
        self.mod.sys.stdin = io.StringIO(stdin)
        with redirect_stdout(out), redirect_stderr(err):
            try:
                self.mod.main(list(argv))
            except SystemExit as e:
                code = e.code
            finally:
                self.mod.sys.stdin = real_stdin
        return code, out.getvalue(), err.getvalue()

    def assert_refused(self, job, argv, message, stdin=""):
        before = (self.mod.JOBS / job["id"] / "job.json").read_text()
        files = sorted(p.relative_to(self.mod.JOBS) for p in self.mod.JOBS.rglob("*") if p.name != ".lock")
        code, _, err = self.main(*argv, stdin=stdin)
        self.assertNotEqual(code, 0, argv)
        self.assertIn("job: ", err)
        self.assertIn(message, err)
        self.assertEqual((self.mod.JOBS / job["id"] / "job.json").read_text(), before)
        self.assertEqual(sorted(p.relative_to(self.mod.JOBS) for p in self.mod.JOBS.rglob("*") if p.name != ".lock"), files)
        self.assertEqual([g for g in self.github if g[0] != "orca"], [])


class RetryFailedTest(JobTestCase):
    # ---- the counter

    def test_create_writes_retries_zero(self):
        self.assertEqual(self.main("create", "14", "--auto")[0], 0)
        (d,) = self.mod.JOBS.iterdir()
        self.assertEqual(json.loads((d / "job.json").read_text())["retries"], 0)

    def test_job_without_retries_counts_as_zero(self):
        job = self.blocked_build()
        del job["retries"]
        (self.mod.JOBS / job["id"] / "job.json").write_text(json.dumps(job))
        code, out, _ = self.main("retry", job["id"])
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "014-x: build (round 2), retry 1/1")
        self.assertEqual(self.saved(job["id"])["retries"], 1)

    def test_configured_limit_of_two(self):
        self.mod.AUTONOMY["retries"] = 2
        job = self.blocked_build(retries=1)
        code, out, _ = self.main("retry", job["id"])
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "014-x: build (round 2), retry 2/2")

    def test_limit_of_zero_refuses_every_retry(self):
        self.mod.AUTONOMY["retries"] = 0
        job = self.blocked_build()
        self.assert_refused(job, ["retry", job["id"]], "used 0/0 retries")

    # ---- job retry from each stalled state

    def test_retry_from_blocked_build(self):
        job = self.blocked_build()
        d = self.mod.JOBS / job["id"]
        code, out, _ = self.main("retry", job["id"])
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "014-x: build (round 2), retry 1/1")
        saved = self.saved(job["id"])
        self.assertEqual((saved["stage"], saved["round"], saved["round_limit"], saved["retries"]),
                         ("build", 2, 4, 1))
        self.assertEqual((saved["gate"], saved["reviews"]), (None, {}))
        self.assertFalse((d / "build.md").exists())
        self.assertIn("no access", (d / "round-1" / "build-blocked.md").read_text())
        self.assertTrue((d / "round-2").is_dir())
        self.assertEqual([g for g in self.github if g[0] != "orca"], [])

    def test_retry_from_failed_gate(self):
        job = self.failed_gate()
        code, out, _ = self.main("retry", job["id"])
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "014-x: build (round 4), retry 1/1")
        saved = self.saved(job["id"])
        self.assertEqual((saved["stage"], saved["round"], saved["round_limit"], saved["retries"]),
                         ("build", 4, 6, 1))
        self.assertEqual((saved["gate"], saved["reviews"]), (None, {}))
        self.assertTrue((self.mod.JOBS / job["id"] / "round-3" / "checks.md").exists())
        self.assertFalse((self.mod.JOBS / job["id"] / "round-3" / "build-blocked.md").exists())

    def test_retry_from_review_changes(self):
        job = self.changes_review()
        code, out, _ = self.main("retry", job["id"])
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "014-x: build (round 4), retry 1/1")
        saved = self.saved(job["id"])
        self.assertEqual((saved["stage"], saved["round"], saved["round_limit"], saved["retries"]),
                         ("build", 4, 6, 1))
        self.assertEqual((saved["gate"], saved["reviews"]), (None, {}))
        self.assertEqual([g for g in self.github if g[0] != "orca"], [])

    # ---- job retry refusals

    def test_retry_refuses_non_autonomous(self):
        for n, flag in enumerate(({"autonomous": False}, {"autonomous": None}), start=14):
            with self.subTest(flag=flag):
                job = self.blocked_build(n, **flag)
                self.assert_refused(job, ["retry", job["id"]], "isn't autonomous")

    def test_retry_refuses_a_job_that_isnt_stalled(self):
        cases = [
            ("ready build", lambda n: self.add_job(n, "build"), "not STATUS: BLOCKED"),
            ("gate passed", lambda n: self.failed_gate(n, gate="PASS"), "didn't fail"),
            ("gate not last", lambda n: self.failed_gate(n, round=2), "round 2 of 3"),
            ("gate other commit", lambda n: self.failed_gate(n, commit="b" * 40), "another commit"),
            ("no checks", lambda n: self.add_job(n, "gate", round=3), "run the gate first"),
            ("reviews pending", lambda n: self.changes_review(n, verdicts=("CHANGES", None)), "missing reviews"),
            ("reviews pass", lambda n: self.changes_review(n, verdicts=("PASS", "PASS")), "every review passed"),
            ("review not last", lambda n: self.changes_review(n, round=1), "round 1 of 3"),
            ("spec-review", lambda n: self.add_job(n, "spec-review", round=0), "spec-review"),
        ]
        for n, (name, make, message) in enumerate(cases, start=14):
            with self.subTest(name):
                job = make(n)
                if name == "ready build":
                    (self.mod.JOBS / job["id"] / "build.md").write_text("STATUS: READY\n")
                self.assert_refused(job, ["retry", job["id"]], message)

    def test_retry_refuses_a_used_up_counter(self):
        job = self.failed_gate(retries=1)
        self.assert_refused(job, ["retry", job["id"]], "used 1/1 retries; next: `job advance 014-x failed`")

    def test_second_retry_or_failed_refused_before_a_new_build_md(self):
        self.mod.AUTONOMY["retries"] = 2
        job = self.blocked_build()
        self.assertEqual(self.main("retry", job["id"])[0], 0)
        job = self.saved(job["id"])
        self.assert_refused(job, ["retry", job["id"]], "build.md starts with None")
        self.mod.AUTONOMY["retries"] = 1
        self.assert_refused(job, ["advance", job["id"], "failed"], "build.md starts with None", stdin="why")

    # ---- failed refusals

    def test_failed_refuses_non_autonomous(self):
        job = self.blocked_build(retries=1, autonomous=False)
        self.assert_refused(job, ["advance", job["id"], "failed"], "isn't autonomous", stdin="why")

    def test_failed_refuses_a_job_that_isnt_stalled(self):
        job = self.failed_gate(round=2, retries=1)
        self.assert_refused(job, ["advance", job["id"], "failed"], "round 2 of 3", stdin="why")

    def test_failed_refuses_with_a_retry_left(self):
        job = self.blocked_build()
        self.assert_refused(job, ["advance", job["id"], "failed"], "`job retry 014-x` first", stdin="why")

    def test_failed_refuses_an_empty_reason(self):
        job = self.blocked_build(retries=1)
        self.assert_refused(job, ["advance", job["id"], "failed"], "no reason on stdin", stdin="  \n")

    def test_failed_refused_from_other_stages(self):
        for n, stage in enumerate(("spec", "approve", "needs-human", "spec-review"), start=14):
            with self.subTest(stage=stage):
                job = self.add_job(n, stage, retries=1)
                self.assert_refused(job, ["advance", job["id"], "failed"], "not a legal transition", stdin="why")

    # ---- a successful failed move

    def test_failed_from_blocked_build(self):
        job = self.blocked_build(retries=1)
        self.open_prs = [{"number": 7, "url": "pr/7"}]
        code, out, _ = self.main("advance", job["id"], "failed", stdin="the builder can't reach the API\n")
        self.assertEqual(code, 0, out)
        self.assertEqual(out.strip(), "014-x: failed (round 1)")
        d = self.mod.JOBS / job["id"]
        self.assertEqual((d / "failed.md").read_text(),
                         "FAILED\n\nFrom build in round 1 after 1 of 1 retries.\n\nthe builder can't reach the API\n")
        saved = self.saved(job["id"])
        self.assertEqual((saved["stage"], saved["pr"], saved["pr_url"]), ("failed", 7, "pr/7"))
        self.assertIsNotNone(saved["ended"])
        github = [g for g in self.github if g[0] != "orca"]
        self.assertEqual(github[0], ("comment", ("issue", 14, "### Factory: failed\n\nthe builder can't reach the API"), {}))
        self.assertIn(("label", ("issue", 14), {"add": "factory:failed"}), github)
        self.assertIn(("label", ("pr", 7), {"add": "factory:failed"}), github)
        self.assertNotIn(("orca", ("terminal", "close", "--worktree", f"path:{self.worktree}", "--all")), self.github)
        self.assertIn(["gh", "label", "create", "factory:failed", "--color", "B60205",
                       "--description", "Factory gave up on this job", "--force"], self.calls)
        flat = [" ".join(c) for c in self.calls]
        for forbidden in ("pr ready", "pr close", "--delete", "worktree remove", "branch -D", "--remove-label"):
            self.assertFalse([c for c in flat if forbidden in c], forbidden)
        self.assertTrue(self.worktree.exists())

    def test_failed_from_gate_and_review(self):
        for make, stage in ((self.failed_gate, "gate"), (self.changes_review, "review")):
            with self.subTest(stage=stage):
                job = make(14 if stage == "gate" else 15, retries=1, pr=9)
                code, out, err = self.main("advance", job["id"], "failed", stdin="out of ideas")
                self.assertEqual(code, 0, err)
                self.assertTrue((self.mod.JOBS / job["id"] / "failed.md").read_text().startswith(
                    f"FAILED\n\nFrom {stage} in round 3 after 1 of 1 retries."))
                self.assertEqual(self.saved(job["id"])["stage"], "failed")

    def test_failed_survives_a_label_failure(self):
        job = self.blocked_build(retries=1)
        self.label_fails = True
        code, _, err = self.main("advance", job["id"], "failed", stdin="why")
        self.assertEqual(code, 0)
        self.assertIn("couldn't add factory:failed to issue #14", err)
        self.assertEqual(self.saved(job["id"])["stage"], "failed")

    def test_advance_to_other_stages_does_not_read_stdin(self):
        job = self.add_job(14, "build", pr=7)
        (self.mod.JOBS / job["id"] / "build.md").write_text("STATUS: READY\n")
        self.mod.sys.stdin, real = None, self.mod.sys.stdin  # reading it would raise
        try:
            out = io.StringIO()
            with redirect_stdout(out):
                self.mod.main(["advance", job["id"], "gate"])
        finally:
            self.mod.sys.stdin = real
        self.assertEqual(self.saved("014-x")["stage"], "gate")

    # ---- leaving failed

    def test_failed_to_merged_removes_the_label(self):
        self.add_job(14, "failed", pr=7, retries=1, ended="2026-01-02T00:00:00Z")
        code, out, err = self.main("advance", "014-x", "merged")
        self.assertEqual(code, 0, err)
        self.assertIn(("label", ("issue", 14), {"remove": "factory:failed"}), self.github)
        self.assertIn(("label", ("pr", 7), {"remove": "factory:failed"}), self.github)
        self.assertEqual(self.saved("014-x")["stage"], "merged")

    def test_failed_has_no_other_way_out(self):
        for n, stage in enumerate(("build", "gate", "review", "needs-human", "rejected", "approve"), start=14):
            with self.subTest(stage=stage):
                job = self.add_job(n, "failed", retries=1)
                with self.assertRaises(self.mod.Refused):
                    self.mod.advance(job, stage)
                self.assert_refused(job, ["retry", job["id"]], "is in failed")

    def test_terminal_is_unchanged(self):
        self.assertEqual(self.mod.TERMINAL, {"merged", "rejected"})

    # ---- slots and the queue

    def test_running_excludes_failed(self):
        jobs = [{"id": "1", "stage": "failed"}, {"id": "2", "stage": "build"}]
        self.assertEqual([j["id"] for j in self.mod.running(jobs)], ["2"])

    def test_failed_holds_no_slot(self):
        self.add_job(14, "failed", round=1)
        self.add_job(15, "failed", round=1)
        self.add_job(16, "build", round=1)
        self.mod.require_slot(None)

    def test_queue_shows_failed_as_skip(self):
        for n in (14, 15):
            self.add_issue(n)
        self.add_job(14, "failed")
        self.add_job(16, "failed")  # issue closed: no row
        out = io.StringIO()
        with redirect_stdout(out):
            self.mod.cmd_queue()
        rows = out.getvalue().splitlines()
        self.assertIn("skip\t14\t014-x\tfailed\tfailed; see factory/jobs/014-x/failed.md, "
                      "delete factory/jobs/014-x and remove the locked label to start over", rows)
        self.assertIn("new\t15\t-\t-\tissue 15", rows)
        self.assertFalse([r for r in rows if "\t16\t" in r], rows)

    def test_summary_shows_failed(self):
        self.add_job(14, "failed")
        out = io.StringIO()
        with redirect_stdout(out):
            self.mod.cmd_summary(["014-x"])
        self.assertIn("failed", out.getvalue().splitlines()[1])

    def test_help_lists_retry_and_failed(self):
        _, out, _ = self.main("--help")
        self.assertIn("job retry <job>", out)
        self.assertIn("job advance <job> failed", out)


class NonAutonomousUnchangedTest(JobTestCase):
    """A job without --auto keeps today's moves out of build, gate and review."""

    def test_build_ready_goes_to_gate(self):
        job = self.add_job(14, "build", autonomous=False, pr=7)
        (self.mod.JOBS / job["id"] / "build.md").write_text("STATUS: READY\n")
        self.mod.advance(job, "gate")
        self.assertEqual(job["stage"], "gate")

    def test_build_blocked_goes_to_needs_human(self):
        job = self.blocked_build(autonomous=False)
        self.mod.advance(job, "needs-human")
        self.assertEqual(job["stage"], "needs-human")
        self.assertIn(("label", ("issue", 14), {"add": "factory:needs-human"}), self.github)
        self.assertTrue((self.mod.JOBS / job["id"] / "decision.md").read_text().startswith("ESCALATE"))

    def test_gate_fail_in_last_round_goes_to_needs_human(self):
        job = self.failed_gate(autonomous=False)
        self.mod.advance(job, "needs-human")
        self.assertEqual(job["stage"], "needs-human")

    def test_gate_fail_earlier_goes_to_build(self):
        job = self.failed_gate(round=2, autonomous=False)
        self.mod.advance(job, "build")
        self.assertEqual((job["stage"], job["round"], job["round_limit"]), ("build", 3, 3))

    def test_review_changes_in_last_round_goes_to_needs_human(self):
        job = self.changes_review(autonomous=False)
        self.mod.sync(job)
        self.mod.advance(job, "needs-human")
        self.assertEqual(job["stage"], "needs-human")

    def test_retry_and_failed_refused(self):
        for n, make in enumerate((self.blocked_build, self.failed_gate, self.changes_review), start=20):
            job = make(n, autonomous=False, retries=1)
            self.assert_refused(job, ["retry", job["id"]], "isn't autonomous")
            self.assert_refused(job, ["advance", job["id"], "failed"], "isn't autonomous", stdin="why")


class RetryLimitConfigTest(unittest.TestCase):
    """AUTONOMY is read at import, so each case loads bin/job next to its own config.json."""

    def retries(self, config):
        root = Path(tempfile.mkdtemp())
        (root / "factory" / "bin").mkdir(parents=True)
        shutil.copy(BIN_JOB, root / "factory" / "bin" / "job")
        base = json.loads((BIN_JOB.parents[1] / "config.json").read_text())
        base.pop("autonomy", None)
        (root / "factory" / "config.json").write_text(json.dumps({**base, **config}))
        return load_job(root / "factory" / "bin" / "job").AUTONOMY["retries"]

    def test_default_limit_is_one(self):
        self.assertEqual(self.retries({}), 1)

    def test_missing_key_falls_back_to_one(self):
        self.assertEqual(self.retries({"autonomy": {"poll_minutes": 5}}), 1)

    def test_configured_limits(self):
        self.assertEqual(self.retries({"autonomy": {"retries": 2}}), 2)
        self.assertEqual(self.retries({"autonomy": {"retries": 0}}), 0)


if __name__ == "__main__":
    unittest.main()
