"""Tests for autonomous jobs: `job create --auto`, the spec-review stage that
waits for the user after the spec, `job approve-spec`, and the `autonomy`
config defaults. `gh` and Orca are faked, so nothing reaches the network.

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


def load_job(path=BIN_JOB):
    loader = importlib.machinery.SourceFileLoader("factory_job_spec_review", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class SpecReviewTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_job()
        self.mod.JOBS = Path(tempfile.mkdtemp()) / "jobs"
        self.mod.JOBS.mkdir()
        self.mod.CONCURRENCY = 2
        self.issues = []
        self.calls = []
        self.github = []
        self.sent = []

        def fake_run(cmd, cwd=None, check=True):
            self.calls.append(cmd)
            if cmd[:3] == ["gh", "issue", "list"]:
                out = json.dumps(self.issues)
            elif cmd[:3] == ["gh", "repo", "view"]:
                out = "octo/factory\n"
            elif cmd[:2] == ["gh", "api"] and "/dependencies/blocked_by" in cmd[2]:
                out = "[]"
            elif cmd[:2] == ["gh", "api"] and cmd[2] == "user":
                out = "me\n"
            elif cmd[:3] == ["gh", "label", "create"]:
                out = ""
            elif cmd[:4] == ["gh", "api", "-X", "POST"]:
                out = '{"id": 1}'
            elif cmd[:2] == ["gh", "api"] and "/timeline" in cmd[-1]:
                out = json.dumps([[{"event": "commented", "id": 1, "body": "<!-- factory-lock -->",
                                    "author_association": "OWNER"}]])
            elif cmd[:3] == ["git", "fetch", "origin"] or cmd[:3] == ["git", "worktree", "add"]:
                out = ""
            else:
                raise AssertionError(f"unexpected command: {cmd}")
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
        self.mod.run = fake_run
        self.mod.fetch_issue = lambda n: {"number": int(n), "title": f"issue {n}", "state": "OPEN",
                                          "url": f"u/{n}", "labels": [{"name": "factory"}],
                                          "author": {"login": "octo"}, "body": "", "comments": []}
        self.mod.notify = lambda title, message: self.sent.append((title, message))
        self.mod.label = lambda *a, **k: self.github.append(("label", a, k))
        self.mod.comment = lambda *a, **k: self.github.append(("comment", a, k))
        for name in ("assign", "orca_sync", "orca_pane", "make_worktree"):
            setattr(self.mod, name, lambda *a, **k: None)
        self.mod.cost_usd = lambda job: 0.0

    def add_issue(self, n):
        self.issues.append({"number": n, "title": f"issue {n}", "labels": [{"name": "factory"}]})

    def add_job(self, n, stage, round=0, spec=True, **kw):
        job_id = f"{n:03d}-x"
        d = self.mod.JOBS / job_id
        d.mkdir()
        job = {"id": job_id, "issue": n, "stage": stage, "round": round, "round_limit": 3,
               "pr": None, "branch": f"factory/{job_id}", "worktree": "/nonexistent",
               "agents": None, "intake": None, "gate": None, "reviews": {},
               "started": "2026-01-01T00:00:00Z", "ended": None, **kw}
        (d / "job.json").write_text(json.dumps(job))
        if spec:
            (d / "spec.md").write_text("# Spec\n")
        return job

    def saved(self, job_id):
        return json.loads((self.mod.JOBS / job_id / "job.json").read_text())

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with redirect_stdout(out), redirect_stderr(err):
            try:
                self.mod.main(list(argv))
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    # ---- job create --auto

    def test_create_auto_records_the_flag(self):
        self.assertEqual(self.main("create", "14", "--auto")[0], 0)
        (d,) = self.mod.JOBS.iterdir()
        self.assertIs(json.loads((d / "job.json").read_text())["autonomous"], True)

    def test_create_without_auto_records_false(self):
        self.assertEqual(self.main("create", "14")[0], 0)
        (d,) = self.mod.JOBS.iterdir()
        self.assertIs(json.loads((d / "job.json").read_text())["autonomous"], False)

    def test_create_refuses_other_arguments(self):
        for argv in (["create", "14", "--fast"], ["create", "--auto", "14"], ["create", "14", "--auto", "x"]):
            code, _, err = self.main(*argv)
            self.assertNotEqual(code, 0, argv)
            self.assertIn("bad arguments", err)
        self.assertEqual(list(self.mod.JOBS.iterdir()), [])

    # ---- spec → spec-review / build

    def test_autonomous_spec_goes_to_spec_review(self):
        job = self.add_job(14, "spec", autonomous=True)
        self.mod.advance(job, "spec-review")
        self.assertEqual(job["stage"], "spec-review")
        self.assertEqual(job["round"], 0)
        self.assertIsNotNone(job["ended"])
        self.assertFalse((self.mod.JOBS / "014-x" / "round-1").exists())
        self.assertEqual(self.github, [])

    def test_autonomous_spec_to_build_is_refused(self):
        job = self.add_job(14, "spec", autonomous=True)
        with self.assertRaises(self.mod.Refused) as e:
            self.mod.advance(job, "build")
        self.assertIn("approve-spec", str(e.exception))
        self.assertEqual((job["stage"], job["round"]), ("spec", 0))

    def test_spec_review_needs_spec_md(self):
        job = self.add_job(14, "spec", spec=False, autonomous=True)
        with self.assertRaises(self.mod.Refused) as e:
            self.mod.advance(job, "spec-review")
        self.assertIn("spec.md", str(e.exception))
        self.assertEqual(self.sent, [])

    def test_non_autonomous_spec_goes_to_build(self):
        for flag in ({"autonomous": False}, {}):
            with self.subTest(flag=flag):
                job = self.add_job(14 + len(flag), "spec", **flag)
                self.mod.advance(job, "build")
                self.assertEqual((job["stage"], job["round"]), ("build", 1))
                self.assertTrue((self.mod.JOBS / job["id"] / "round-1").is_dir())

    def test_non_autonomous_spec_to_spec_review_is_refused(self):
        for flag in ({"autonomous": False}, {}):
            with self.subTest(flag=flag):
                job = self.add_job(14 + len(flag), "spec", **flag)
                with self.assertRaises(self.mod.Refused):
                    self.mod.advance(job, "spec-review")
                self.assertEqual(job["stage"], "spec")
        self.assertEqual(self.sent, [])

    # ---- leaving spec-review

    def test_approve_spec_starts_round_one(self):
        self.add_job(14, "spec-review", autonomous=True, ended="2026-01-01T01:00:00Z")
        code, out, _ = self.main("approve-spec", "014-x")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "014-x: build (round 1)")
        saved = self.saved("014-x")
        self.assertEqual((saved["stage"], saved["round"], saved["ended"]), ("build", 1, None))
        self.assertTrue((self.mod.JOBS / "014-x" / "round-1").is_dir())

    def test_approve_spec_resolves_an_issue_number(self):
        self.add_job(14, "spec-review", autonomous=True)
        self.assertEqual(self.main("approve-spec", "14")[0], 0)
        self.assertEqual(self.saved("014-x")["stage"], "build")

    def test_approve_spec_refused_from_other_stages(self):
        for n, (stage, round) in enumerate([("spec", 0), ("build", 1), ("needs-human", 2)], start=14):
            with self.subTest(stage=stage):
                job = self.add_job(n, stage, round=round, autonomous=True)
                code, _, err = self.main("approve-spec", job["id"])
                self.assertNotEqual(code, 0)
                self.assertIn(f"{job['id']} is in {stage}, not spec-review", err)
                self.assertEqual(self.saved(job["id"]), job)

    def test_approve_spec_refused_when_slots_are_full(self):
        self.add_job(14, "spec-review", autonomous=True)
        self.add_job(15, "build", round=1)
        self.add_job(16, "review", round=1)
        code, _, err = self.main("approve-spec", "014-x")
        self.assertNotEqual(code, 0)
        self.assertIn("concurrency 2 reached", err)
        saved = self.saved("014-x")
        self.assertEqual((saved["stage"], saved["round"]), ("spec-review", 0))
        self.assertFalse((self.mod.JOBS / "014-x" / "round-1").exists())

    def test_approve_spec_needs_spec_md(self):
        self.add_job(14, "spec-review", spec=False, autonomous=True)
        code, _, err = self.main("approve-spec", "014-x")
        self.assertNotEqual(code, 0)
        self.assertIn("spec.md", err)
        self.assertEqual(self.saved("014-x")["stage"], "spec-review")

    def test_advance_build_from_spec_review_is_refused(self):
        job = self.add_job(14, "spec-review", autonomous=True)
        with self.assertRaises(self.mod.Refused) as e:
            self.mod.advance(job, "build")
        self.assertIn("approve-spec", str(e.exception))
        code, _, err = self.main("advance", "014-x", "build")
        self.assertNotEqual(code, 0)
        self.assertIn("approve-spec", err)
        self.assertEqual(self.saved("014-x")["stage"], "spec-review")

    def test_spec_review_can_only_leave_for_build_or_merged(self):
        for stage in ("spec", "gate", "review", "needs-human", "rejected"):
            job = self.add_job(14, "spec-review", autonomous=True)
            with self.assertRaises(self.mod.Refused, msg=stage):
                self.mod.advance(job, stage)
            shutil.rmtree(self.mod.JOBS / "014-x")

    def test_spec_review_is_not_rejectable(self):
        job = self.add_job(14, "spec-review", autonomous=True)
        self.mod.operator = lambda: "me"
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), self.assertRaises(SystemExit) as e:
            self.mod.cmd_reject(job, "not wanted")
        self.assertNotEqual(e.exception.code, 0)
        self.assertIn("not needs-info or needs-human", err.getvalue())
        self.assertFalse((self.mod.JOBS / "014-x" / "rejection.md").exists())
        self.assertEqual(self.saved("014-x")["stage"], "spec-review")
        self.assertEqual(self.github, [])

    # ---- waiting

    def test_running_excludes_spec_review(self):
        jobs = [{"id": "1", "stage": "spec-review"}, {"id": "2", "stage": "build"},
                {"id": "3", "stage": "spec"}]
        self.assertEqual([j["id"] for j in self.mod.running(jobs)], ["2", "3"])

    def test_entering_spec_review_notifies_without_decision_md(self):
        job = self.add_job(14, "spec", autonomous=True)
        self.assertFalse((self.mod.JOBS / "014-x" / "decision.md").exists())
        self.mod.advance(job, "spec-review")
        ((title, message),) = self.sent
        self.assertEqual(title, "Factory: spec awaiting approval")
        self.assertIn("#14", message)
        self.assertIn("014-x", message)
        self.assertIn("job approve-spec", message)

    def test_queue_shows_spec_review_as_wait_and_keeps_a_slot(self):
        for n in (14, 15, 16, 17):
            self.add_issue(n)
        self.add_job(14, "build", round=1)
        self.add_job(15, "spec-review", autonomous=True)
        self.add_job(16, "spec-review", autonomous=True)
        out = io.StringIO()
        with redirect_stdout(out):
            self.mod.cmd_queue()
        rows = out.getvalue().splitlines()
        self.assertIn("wait\t15\t015-x\tspec-review\tspec awaiting approval", rows)
        self.assertIn("wait\t16\t016-x\tspec-review\tspec awaiting approval", rows)
        self.assertIn("new\t17\t-\t-\tissue 17", rows)
        self.assertFalse([r for r in rows if r.startswith("hold")], rows)

    def test_queue_does_not_skip_spec_review_with_closed_issue(self):
        self.add_job(15, "spec-review", autonomous=True)
        out = io.StringIO()
        with redirect_stdout(out):
            self.mod.cmd_queue()
        self.assertEqual(out.getvalue(), "")

    def test_summary_prints_spec_review(self):
        self.add_job(14, "spec-review", autonomous=True)
        out = io.StringIO()
        with redirect_stdout(out):
            self.mod.cmd_summary(["014-x"])
        self.assertIn("spec-review", out.getvalue().splitlines()[1])


class AutonomyConfigTest(unittest.TestCase):
    """AUTONOMY is read at import, so each case loads bin/job next to its own config.json."""

    def autonomy(self, config):
        root = Path(tempfile.mkdtemp())
        (root / "factory" / "bin").mkdir(parents=True)
        shutil.copy(BIN_JOB, root / "factory" / "bin" / "job")
        base = json.loads((BIN_JOB.parents[1] / "config.json").read_text())
        base.pop("autonomy", None)
        (root / "factory" / "config.json").write_text(json.dumps({**base, **config}))
        return load_job(root / "factory" / "bin" / "job").AUTONOMY

    def test_missing_block_uses_defaults(self):
        self.assertEqual(self.autonomy({}), {"poll_minutes": 10, "retries": 1})

    def test_missing_key_uses_its_default(self):
        self.assertEqual(self.autonomy({"autonomy": {"retries": 3}}), {"poll_minutes": 10, "retries": 3})


if __name__ == "__main__":
    unittest.main()
