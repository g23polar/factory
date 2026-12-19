"""Tests for the `paused` stage of autonomous jobs: `job pause`, `job unpause`,
the `unpaused` flag and the queue. `gh`, `git` and Orca are faked as in
test_retry_failed.py, so nothing reaches the network.

Run from the repo root: python3 -m unittest discover -s factory/tests
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_retry_failed import JobTestCase, load_job  # noqa: E402

SLOT_STAGES = ("intake", "spec", "build", "gate", "review", "approve", "merging")
DISPATCHES = {"builder": {"dispatch": "d1", "terminal": "t1", "title": "builder r2"}}


class PausedTestCase(JobTestCase):
    def paused_job(self, n=14, paused_from="build", **kw):
        job = self.add_job(n, "paused", paused_from=paused_from, ended="2026-01-02T00:00:00Z", **kw)
        (self.mod.JOBS / job["id"] / "paused.md").write_text(
            f"PAUSED\n\nFrom {paused_from} in round {job['round']}.\n\nbuilder exited\n")
        return job

    def comments(self):
        return [g[1] for g in self.github if g[0] == "comment"]


class PauseTest(PausedTestCase):
    def test_pause_from_every_stage_with_a_slot(self):
        for n, stage in enumerate(SLOT_STAGES, start=14):
            with self.subTest(stage=stage):
                self.github.clear()
                self.sent.clear()
                job = self.add_job(n, stage, round=2, round_limit=5, retries=1, gate="PASS",
                                   reviews={"code": "PASS", "ui": "pending"}, dispatches=DISPATCHES, pr=7)
                code, out, err = self.main("pause", job["id"], stdin="builder exited\n")
                self.assertEqual(code, 0, err)
                self.assertEqual(out.strip(), f"{job['id']}: paused (round 2)")
                self.assertEqual((self.mod.JOBS / job["id"] / "paused.md").read_text(),
                                 f"PAUSED\n\nFrom {stage} in round 2.\n\nbuilder exited\n")
                saved = self.saved(job["id"])
                self.assertEqual((saved["stage"], saved["paused_from"]), ("paused", stage))
                self.assertIsNotNone(saved["ended"])
                for key in ("round", "round_limit", "retries", "gate", "reviews", "dispatches", "pr"):
                    self.assertEqual(saved[key], job[key], key)
                ((kind, number, body),) = self.comments()
                self.assertEqual((kind, number), ("issue", n))
                self.assertTrue(body.startswith("### Factory: paused\n\nbuilder exited\n"), body)
                self.assertIn(f"`/factory run {n}`", body)
                ((_, message),) = self.sent
                for part in (f"#{n}", job["id"], stage, "builder exited", f"/factory run {n}"):
                    self.assertIn(part, message)

    def test_paused_is_waiting_and_holds_no_slot(self):
        self.assertIn("paused", self.mod.WAITING)
        self.assertNotIn("paused", self.mod.REJECTABLE)
        self.assertEqual(self.mod.ORCA_STATUS["paused"], "in-review")
        self.paused_job(14)
        self.paused_job(15)
        self.add_job(16, "build")
        self.mod.require_slot(None)

    def test_a_long_reason_keeps_the_resume_command_in_the_notification(self):
        sent = []
        real_run = self.mod.run
        self.mod.notify = load_job().notify
        self.mod.notify.__globals__["run"] = lambda cmd, **k: sent.append(cmd) or real_run(["git", "status"])
        self.add_job(14, "build")
        self.assertEqual(self.main("pause", "014-x", stdin="long " * 100)[0], 0)
        self.assertIn("/factory run 14", sent[0][-1])

    def test_pause_records_an_open_draft_pr(self):
        self.add_job(14, "build")
        self.open_prs = [{"number": 7, "url": "pr/7"}]
        self.assertEqual(self.main("pause", "014-x", stdin="why")[0], 0)
        saved = self.saved("014-x")
        self.assertEqual((saved["stage"], saved["pr"], saved["pr_url"]), ("paused", 7, "pr/7"))

    def test_a_later_pause_overwrites_the_reason(self):
        self.paused_job(14)
        self.assertEqual(self.main("unpause", "014-x")[0], 0)
        self.assertEqual(self.main("pause", "014-x", stdin="second reason")[0], 0)
        self.assertEqual((self.mod.JOBS / "014-x" / "paused.md").read_text(),
                         "PAUSED\n\nFrom build in round 1.\n\nsecond reason\n")

    def test_pause_refuses_a_non_autonomous_job(self):
        for n, flag in enumerate((False, None), start=14):
            with self.subTest(autonomous=flag):
                job = self.add_job(n, "build", autonomous=flag)
                self.assert_refused(job, ["pause", job["id"]], "isn't autonomous", stdin="why")
        self.assertEqual(self.sent, [])

    def test_pause_refuses_a_stage_without_a_slot(self):
        stages = sorted(self.mod.WAITING | self.mod.TERMINAL | {"failed"})
        self.assertIn("paused", stages)
        for n, stage in enumerate(stages, start=14):
            with self.subTest(stage=stage):
                job = self.paused_job(n) if stage == "paused" else self.add_job(n, stage)
                self.assert_refused(job, ["pause", job["id"]], f"is in {stage}, which holds no slot", stdin="why")
        self.assertEqual(self.sent, [])

    def test_pause_refuses_an_empty_reason(self):
        job = self.add_job(14, "build")
        self.assert_refused(job, ["pause", job["id"]], "no reason on stdin", stdin="  \n")
        self.assertEqual(self.sent, [])

    def test_a_failed_comment_does_not_undo_the_pause(self):
        self.add_job(14, "build")
        stage_at_comment = []

        def failing_comment(*a):
            stage_at_comment.append(self.saved("014-x")["stage"])
            raise self.mod.Refused("gh is down")
        self.mod.comment = failing_comment
        code, _, err = self.main("pause", "014-x", stdin="why")
        self.assertEqual(code, 0)
        self.assertEqual(stage_at_comment, ["paused"])
        self.assertIn("couldn't comment on issue #14: gh is down", err)
        self.assertEqual(self.saved("014-x")["stage"], "paused")
        self.assertEqual(len(self.sent), 1)


class UnpauseTest(PausedTestCase):
    def test_unpause_restores_the_stage(self):
        for n, stage in enumerate(SLOT_STAGES, start=14):
            with self.subTest(stage=stage):
                self.mod.CONCURRENCY = len(SLOT_STAGES)
                job = self.paused_job(n, paused_from=stage, round=2, retries=1, dispatches=DISPATCHES)
                code, out, err = self.main("unpause", job["id"])
                self.assertEqual(code, 0, err)
                self.assertEqual(out.strip(), f"{job['id']}: {stage} (round 2)")
                want = {**job, "stage": stage, "ended": None, "unpaused": True}
                del want["paused_from"]
                self.assertEqual(self.saved(job["id"]), want)
        self.assertEqual([g for g in self.github if g[0] != "orca"], [])
        self.assertEqual(self.sent, [])

    def test_unpause_refuses_another_stage(self):
        for n, stage in enumerate(("build", "needs-human", "spec-review", "failed", "merged"), start=14):
            with self.subTest(stage=stage):
                job = self.add_job(n, stage)
                self.assert_refused(job, ["unpause", job["id"]], f"is in {stage}, not paused")

    def test_unpause_refuses_without_a_free_slot(self):
        self.mod.CONCURRENCY = 1
        self.add_job(15, "build")
        job = self.paused_job(14)
        self.assert_refused(job, ["unpause", job["id"]], "concurrency 1 reached; running: 015-x")


class UnpausedFlagTest(PausedTestCase):
    def assert_flag_removed(self, *argv, stdin=""):
        self.assertIs(self.saved("014-x")["unpaused"], True)
        code, _, err = self.main(*argv, stdin=stdin)
        self.assertEqual(code, 0, err)
        self.assertNotIn("unpaused", self.saved("014-x"))

    def fake_orca(self):
        agents = self.mod.JOBS.parent / ".claude" / "agents"
        agents.mkdir(parents=True)
        (agents / "builder.md").write_text("")
        self.mod.REPO = self.mod.JOBS.parent
        self.mod.orca_strict = lambda *a: {"terminal": {"handle": "t2"}, "dispatchId": "d2"}

    def test_spawn_removes_it(self):
        self.fake_orca()
        self.add_job(14, "build", unpaused=True)
        self.assert_flag_removed("spawn", "014-x", "builder", stdin="go on")

    def test_send_removes_it(self):
        self.fake_orca()
        self.add_job(14, "build", unpaused=True, dispatches=DISPATCHES)
        self.assert_flag_removed("send", "014-x", "builder", stdin="go on")

    def test_retry_removes_it(self):
        self.blocked_build(unpaused=True)
        self.assert_flag_removed("retry", "014-x")

    def test_pause_removes_it(self):
        self.add_job(14, "build", unpaused=True)
        self.assert_flag_removed("pause", "014-x", stdin="why")

    def test_a_stage_move_removes_it(self):
        self.add_job(14, "build", pr=7, unpaused=True)
        (self.mod.JOBS / "014-x" / "build.md").write_text("STATUS: READY\n")
        self.assert_flag_removed("advance", "014-x", "gate")

    def test_a_refused_send_keeps_it(self):
        job = self.add_job(14, "build", unpaused=True)
        self.assert_refused(job, ["send", "014-x", "builder"], "has no builder worker", stdin="go on")


class PausedMovesTest(PausedTestCase):
    def test_advance_never_enters_paused(self):
        for n, stage in enumerate((*SLOT_STAGES, "needs-info", "needs-human", "spec-review", "failed"), start=14):
            with self.subTest(stage=stage):
                job = self.add_job(n, stage)
                self.assert_refused(job, ["advance", job["id"], "paused"], "not a legal transition", stdin="why")

    def test_advance_leaves_paused_only_for_merged(self):
        job = self.paused_job(14, pr=7)
        for stage in (*SLOT_STAGES, "needs-info", "needs-human", "spec-review", "failed", "rejected", "paused"):
            with self.subTest(stage=stage):
                self.assert_refused(job, ["advance", job["id"], stage], "not a legal transition", stdin="why")
        self.assertEqual(self.main("advance", job["id"], "merged")[0], 0)
        self.assertEqual(self.saved(job["id"])["stage"], "merged")

    def test_queue_gives_the_freed_slot_to_the_next_issue(self):
        self.mod.CONCURRENCY = 1
        self.add_issue(14)
        self.add_issue(15)
        self.paused_job(14)
        code, out, err = self.main("queue")
        self.assertEqual(code, 0, err)
        self.assertEqual(sorted(out.splitlines()), [
            "new\t15\t-\t-\tissue 15",
            "wait\t14\t014-x\tpaused\tpaused in build; /factory run 14 to resume"])

    def test_queue_moves_a_paused_job_with_a_merged_pr_to_merged(self):
        self.paused_job(14, pr=7)
        self.assertEqual(self.main("queue")[0], 0)
        self.assertEqual(self.saved("014-x")["stage"], "merged")

    def test_help_lists_both_commands(self):
        _, out, _ = self.main("--help")
        self.assertIn("job pause <job>", out)
        self.assertIn("job unpause <job>", out)


if __name__ == "__main__":
    unittest.main()
