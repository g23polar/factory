"""Tests for autonomous jobs at merge: `job merge` skips config.json `auto_merge`,
the task header says `Autonomous: yes`, the footer says decide instead of ask, and an ESCALATE still waits for a human.
`gh`, `git`, Orca and the gate are faked, so nothing reaches the network.

Run from the repo root: python3 -m unittest discover -s factory/tests
"""

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_retry_failed import HEAD, JobTestCase  # noqa: E402

POLICY = {"max_risk": "low", "deny_surfaces": ["security"], "escalate_paths": ["AGENTS.md"]}


class AutonomousMergeTest(JobTestCase):
    def setUp(self):
        super().setUp()
        self.mod.CONFIG = {**self.mod.CONFIG, "auto_merge": POLICY,
                           "merge_method": "merge", "merge_admin": False}
        self.changed = ["AGENTS.md", "src/app.py"]
        self.merge_conflicts = False
        self.pr_merged = False
        # A stand-in for bin/gate: `job merge` runs it as a real process.
        self.mod.BIN = Path(tempfile.mkdtemp())
        self.gate_log = self.mod.BIN / "gate.log"
        (self.mod.BIN / "gate").write_text(
            f'#!/bin/sh\necho "$@" >> {self.gate_log}\n[ -e {self.mod.BIN}/fail ] && echo "GATE: FAIL" && exit 1\nexit 0\n')
        (self.mod.BIN / "gate").chmod(0o755)
        base_run = self.mod.run

        def fake_run(cmd, cwd=None, check=True):
            if cmd[:3] == ["gh", "pr", "view"] and "state" in cmd:
                self.calls.append(cmd)
                out = json.dumps({"state": "MERGED" if self.pr_merged else "OPEN"})
            elif cmd[:3] == ["git", "diff", "--name-only"]:
                self.calls.append(cmd)
                out = "\n".join(self.changed) + "\n"
            elif cmd[:2] == ["git", "merge"]:
                self.calls.append(cmd)
                code = 1 if self.merge_conflicts and "--abort" not in cmd else 0
                return subprocess.CompletedProcess(cmd, code, stdout="CONFLICT (content): AGENTS.md", stderr="")
            elif cmd[:2] == ["git", "push"]:
                self.calls.append(cmd)
                out = ""
            elif cmd[:3] == ["gh", "pr", "merge"]:
                self.calls.append(cmd)
                self.pr_merged = True
                out = ""
            else:
                return base_run(cmd, cwd=cwd, check=check)
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
        self.mod.run = fake_run

    def gate_runs(self):
        return self.gate_log.read_text().splitlines() if self.gate_log.exists() else []

    def approved(self, n=14, **kw):
        """A job in approve with a high-risk, security intake and an APPROVE decision."""
        job = self.add_job(n, "approve", pr=7, **kw)
        d = self.mod.JOBS / job["id"]
        (d / "intake.md").write_text("DECISION: ACCEPT\nRISK: high\nSURFACES: security\n\nscope\n")
        (d / "decision.md").write_text("APPROVE\n\n## Why\nlooks good\n")
        return job

    def merge(self, job):
        code, out, err = self.main("merge", job["id"])
        self.assertEqual(code, 0, err)
        return self.saved(job["id"]), out

    def pr_merge_calls(self):
        return [c for c in self.calls if c[:3] == ["gh", "pr", "merge"]]

    def assert_needs_human(self, saved):
        self.assertEqual(saved["stage"], "needs-human")
        self.assertIn(("label", ("issue", 14), {"add": "factory:needs-human"}), self.github)
        self.assertIn(("label", ("pr", 7), {"add": "factory:needs-human"}), self.github)
        self.assertEqual(self.pr_merge_calls(), [])

    # ---- 6a: autonomous skips the policy

    def test_autonomous_job_merges_despite_risk_surface_and_path(self):
        job = self.approved()
        self.assertEqual(self.mod.auto_merge_blockers(self.mod.sync(dict(job))), [
            "intake rated risk `high`; auto-merge allows at most `low`",
            "intake flagged the `security` surface",
            "the diff touches `AGENTS.md`: AGENTS.md"])
        self.calls.clear()
        saved, out = self.merge(job)
        self.assertEqual(saved["stage"], "merged")
        self.assertIn("014-x: merged PR #7", out)
        self.assertEqual(self.pr_merge_calls(), [["gh", "pr", "merge", "7", "--merge", "--match-head-commit", HEAD]])
        self.assertFalse([c for c in self.calls if c[:2] == ["git", "diff"]], "auto_merge_blockers ran")
        self.assertEqual(self.gate_runs(), ["014-x --merge"])
        self.assertIn(["git", "merge", "--no-edit", "origin/main"], self.calls)
        self.assertEqual((self.mod.JOBS / job["id"] / "decision.md").read_text(), "APPROVE\n\n## Why\nlooks good\n")

    # ---- 6b: anything else keeps the policy

    def test_non_autonomous_job_escalates_on_the_policy(self):
        for n, flag in ((14, {"autonomous": False}), (15, None), (16, {"autonomous": "yes"})):
            with self.subTest(flag=flag):
                self.github.clear()
                self.calls.clear()
                job = self.approved(n, **(flag or {}))
                if flag is None:
                    del job["autonomous"]
                    (self.mod.JOBS / job["id"] / "job.json").write_text(json.dumps(job))
                saved, out = self.merge(job)
                self.assertEqual(saved["stage"], "needs-human")
                self.assertIn(("label", ("issue", n), {"add": "factory:needs-human"}), self.github)
                self.assertEqual(self.pr_merge_calls(), [])
                self.assertFalse([c for c in self.calls if c[:2] == ["git", "merge"]])
                self.assertEqual(self.gate_runs(), [])
                decision = (self.mod.JOBS / job["id"] / "decision.md").read_text()
                self.assertTrue(decision.startswith("ESCALATE\n"), decision)
                self.assertIn("The approver approved, but this repo's auto-merge policy "
                              "(config.json `auto_merge`) needs a human to merge it:", decision)
                self.assertIn("- intake rated risk `high`; auto-merge allows at most `low`", decision)
                self.assertIn("- intake flagged the `security` surface", decision)
                self.assertIn("- the diff touches `AGENTS.md`: AGENTS.md", decision)
                self.assertIn("## The approver's APPROVE decision\n## Why\nlooks good", decision)

    def test_non_autonomous_low_risk_job_still_merges(self):
        job = self.approved(autonomous=False)
        (self.mod.JOBS / job["id"] / "intake.md").write_text("DECISION: ACCEPT\nRISK: low\nSURFACES: none\n\nscope\n")
        self.changed = ["src/app.py"]
        saved, _ = self.merge(job)
        self.assertEqual(saved["stage"], "merged")
        self.assertEqual(len(self.pr_merge_calls()), 1)

    # ---- 6c, 6d: the rest of merge still holds

    def test_autonomous_job_escalates_on_a_conflict(self):
        job = self.approved()
        self.merge_conflicts = True
        saved, _ = self.merge(job)
        self.assert_needs_human(saved)
        self.assertIn(["git", "merge", "--abort"], self.calls)
        self.assertEqual(self.gate_runs(), [])
        decision = (self.mod.JOBS / job["id"] / "decision.md").read_text()
        self.assertTrue(decision.startswith("ESCALATE\n\n## Why\nThe branch conflicts with main:"), decision)
        self.assertNotIn("auto-merge policy", decision)

    def test_autonomous_job_escalates_on_a_failed_merge_gate(self):
        job = self.approved()
        (self.mod.BIN / "fail").touch()
        saved, _ = self.merge(job)
        self.assert_needs_human(saved)
        decision = (self.mod.JOBS / job["id"] / "decision.md").read_text()
        self.assertTrue(decision.startswith("ESCALATE\n\n## Why\nThe gate failed after syncing with main."), decision)
        self.assertEqual(self.gate_runs(), ["014-x --merge"])
        self.assertIn("GATE: FAIL", decision)
        self.assertFalse([c for c in self.calls if c[:2] == ["git", "push"]])

    # ---- 6e: ESCALATE from the approver

    def test_autonomous_escalate_goes_to_needs_human_with_the_label(self):
        job = self.approved()
        (self.mod.JOBS / job["id"] / "decision.md").write_text("ESCALATE\n\n## For the human\npick a name\n")
        code, out, err = self.main("advance", job["id"], "needs-human")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.saved(job["id"])["stage"], "needs-human")
        self.assertIn(("label", ("issue", 14), {"add": "factory:needs-human"}), self.github)
        self.assertIn(("label", ("pr", 7), {"add": "factory:needs-human"}), self.github)
        self.assertIn(("comment", ("pr", 7, "### Factory: needs a human\n\n## For the human\npick a name"), {}),
                      self.github)


class AutonomousHeaderTest(JobTestCase):
    """bin/job tells an autonomous job's agents so in the header and footer of the task it writes."""

    def setUp(self):
        super().setUp()
        self.mod.REPO = Path(tempfile.mkdtemp())
        (self.mod.REPO / ".claude" / "agents").mkdir(parents=True)
        (self.mod.REPO / ".claude" / "agents" / "approver.md").write_text("approver\n")
        self.orca_calls = []

        def fake_orca_strict(*args):
            self.orca_calls.append(args)
            if args[:2] == ("terminal", "create"):
                return {"terminal": {"handle": "term_1"}}
            return {"dispatchId": f"ctx_{len(self.orca_calls)}"}
        self.mod.orca_strict = fake_orca_strict

    def header(self, **kw):
        return self.mod.job_header(self.add_job(14 + len(list(self.mod.JOBS.iterdir())), "approve", **kw))

    def test_header_says_autonomous_only_for_autonomous_jobs(self):
        self.assertTrue(self.header().endswith(" Issue: #14. Autonomous: yes."))
        for flag in ({"autonomous": False}, {"autonomous": None}, {"autonomous": "true"}):
            with self.subTest(flag=flag):
                header = self.header(**flag)
                self.assertNotIn("Autonomous", header)
                self.assertRegex(header, r" Issue: #\d+\.$")

    def test_header_without_the_key_is_unchanged(self):
        job = self.add_job(14, "approve")
        del job["autonomous"]
        self.assertEqual(self.mod.job_header(job), (
            f"Job: 014-x. Job folder: {self.mod.JOBS / '014-x'}/. Main checkout: {self.mod.REPO}. "
            f"Worktree: {self.worktree}. Branch: factory/014-x. Base: origin/main. Issue: #14."))

    def spawn_and_send(self, job):
        with redirect_stdout(io.StringIO()):
            self.mod.cmd_spawn(job, "approver", None, "Decide.")
            self.mod.cmd_send(job, "approver", "Decide again.")
        spec = (self.mod.JOBS / job["id"] / "task-approver.md").read_text()
        send = self.orca_calls[-1]
        self.assertEqual(send[:2], ("orchestration", "send"))
        return spec, send[send.index("--body") + 1]

    def test_spawn_and_send_tasks_carry_the_line(self):
        spec, body = self.spawn_and_send(self.add_job(14, "approve"))
        self.assertIn("Issue: #14. Autonomous: yes. Decide.", spec)
        self.assertIn("Issue: #14. Autonomous: yes. Decide again.", body)

    def test_spawn_and_send_tasks_of_other_jobs_do_not(self):
        spec, body = self.spawn_and_send(self.add_job(14, "approve", autonomous=False))
        self.assertIn("Issue: #14. Decide.", spec)
        self.assertIn("Issue: #14. Decide again.", body)
        self.assertNotIn("Autonomous", spec + body)

    def test_autonomous_footer_says_decide_instead_of_ask(self):
        for text in self.spawn_and_send(self.add_job(14, "approve")):
            for point in (
                    "never ask the user a question and never wait for them",
                    "overrides the Orca brief above and any other instruction to ask",
                    "Never use `orca orchestration ask`",
                    "make the decision yourself and record each assumption in the file you write, under `## Assumptions`",
                    "(`NEEDS-INFO`, `STATUS: BLOCKED`, `ESCALATE`) is not a question: still write it when it applies",
                    "Do your job exactly as your agent instructions say.",
                    "report worker_done with that file's first line as the summary."):
                self.assertIn(point, text)
            self.assertNotIn("job notify", text)
            self.assertNotIn("ask in this chat", text)

    def test_footer_of_other_jobs_is_unchanged(self):
        self.mod.BIN = Path("/repo/factory/bin")
        for n, flag in ((14, {"autonomous": False}), (15, None), (16, {"autonomous": "true"})):
            with self.subTest(flag=flag):
                job = self.add_job(n, "approve", **(flag or {}))
                if flag is None:
                    del job["autonomous"]
                footer = (
                    "You run in your own Orca tab, and the user can read and answer you there. "
                    "This overrides the Orca brief above where they differ: if you need the user or "
                    "have a question, ask in this chat and wait for their reply; never use "
                    "`orca orchestration ask`, even though the brief says to. Right before you wait, "
                    f"notify the user with exactly `/repo/factory/bin/job notify 0{n}-x \"approver: <your question, one line>\"`. "
                    "Do your job exactly as your agent instructions say. "
                    "When your file is written, report worker_done with that file's first line as the summary.")
                spec, body = self.spawn_and_send(job)
                self.assertEqual(spec.split("\n\n", 1)[1], footer + "\n")
                self.assertEqual(body.split("\n\n", 1)[1], footer)


if __name__ == "__main__":
    unittest.main()
