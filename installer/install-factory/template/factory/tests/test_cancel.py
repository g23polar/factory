"""Tests for `job cancel`: ending a job from any stage but `merging`. `gh`, `git`
and Orca are faked as in test_retry_failed.py, so nothing reaches the network.

Run from the repo root: python3 -m unittest discover -s factory/tests
"""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_retry_failed import JobTestCase, load_job  # noqa: E402

ACCEPTED = ("intake", "spec", "spec-review", "build", "gate", "review", "approve",
            "paused", "needs-info", "needs-human")
REFUSED = ("merging", "merged", "rejected", "failed")
NOT_REJECTABLE = ("spec", "spec-review", "build", "gate", "review", "approve", "paused")
FACTORY_LABELS = ["factory", "factory:needs-info", "factory:needs-human"]
ISSUE_LABELS = FACTORY_LABELS + ["locked"]
REASON = "I'll do it myself.\n\n- `with` $(markdown)"


class CancelTestCase(JobTestCase):
    """Uses the real `label` and `comment`, so every GitHub call is a command in
    `events`, in order with the Orca calls and the git commands."""

    def setUp(self):
        super().setUp()
        self.events = []
        self.fails = lambda cmd: None  # an error message makes the command fail
        self.pr_state = "OPEN"
        self.orca_ok = True
        self.on_event = lambda cmd: None
        real = load_job()
        base_run = self.mod.run

        def fake_run(cmd, cwd=None, check=True):
            self.on_event(cmd)
            self.events.append(cmd)
            error = self.fails(cmd)
            if error:
                if check:
                    raise self.mod.Refused(f"`{' '.join(cmd)}` failed: {error}")
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=error)
            out = ""
            if cmd[:3] == ["git", "worktree", "remove"]:
                shutil.rmtree(cmd[-1], ignore_errors=True)
            elif cmd[:3] == ["gh", "pr", "view"] and "state" in cmd:
                out = f'{{"state": "{self.pr_state}"}}'
            elif cmd[:3] not in (["gh", "issue", "comment"], ["gh", "issue", "edit"], ["gh", "pr", "edit"],
                                 ["gh", "pr", "close"], ["git", "push", "origin"]):
                return base_run(cmd, cwd, check)
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        def fake_orca(*args):
            self.events.append(["orca", *args])
            return self.orca_ok
        self.mod.run = fake_run
        self.mod.orca = fake_orca
        for name in ("label", "comment"):
            real_function = getattr(real, name)
            real_function.__globals__["run"] = fake_run
            setattr(self.mod, name, real_function)

    def add_job(self, n, stage, **kw):
        self.worktree = Path(tempfile.mkdtemp())
        if stage == "paused":
            kw.setdefault("paused_from", "build")
        return super().add_job(n, stage, **kw)

    def cancel(self, job, stdin=REASON + "\n"):
        code, out, err = self.main("cancel", job["id"], stdin=stdin)
        self.assertEqual(code, 0, err)
        self.assertEqual(out, f"{job['id']}: cancelled\n")
        self.assertEqual(self.saved(job["id"])["stage"], "rejected")
        return err

    def rejection(self, job):
        return (self.mod.JOBS / job["id"] / "rejection.md").read_text()

    def ran(self, *prefix):
        return [e for e in self.events if e[:len(prefix)] == list(prefix)]

    def removed_labels(self, kind, number):
        return [e[-1] for e in self.ran("gh", kind, "edit", str(number), "--remove-label")]

    def warnings(self, err):
        for line in err.splitlines():
            self.assertTrue(line.startswith("job: couldn't "), line)
        return err.splitlines()

    def assert_untouched(self, job, message, stdin=REASON):
        """Refused, with no file of the job, command or Orca call behind it but the PR lookup."""
        self.events.clear()
        d = self.mod.JOBS / job["id"]
        before = {p: p.read_bytes() for p in d.rglob("*") if p.is_file() and p.name != ".lock"}
        self.assert_refused(job, ["cancel", job["id"]], message, stdin=stdin)
        self.assertEqual({p: p.read_bytes() for p in d.rglob("*") if p.is_file() and p.name != ".lock"}, before)
        self.assertEqual([e for e in self.events if e[:3] != ["gh", "pr", "view"]], [])
        self.assertTrue(Path(job["worktree"]).exists())


class CancelTest(CancelTestCase):
    def test_cancel_from_every_accepted_stage(self):
        self.assertEqual(self.mod.CANCELLABLE, set(ACCEPTED))
        for n, stage in enumerate(ACCEPTED, start=14):
            for autonomous in (True, False):
                with self.subTest(stage=stage, autonomous=autonomous):
                    job = self.add_job(n if autonomous else n + 20, stage, autonomous=autonomous)
                    self.assertEqual(self.cancel(job), "")
                    self.assertIsNotNone(self.saved(job["id"])["ended"])
                    self.assertFalse(Path(job["worktree"]).exists())
                    self.assertIn(["git", "branch", "-D", job["branch"]], self.events)

    def test_cancel_by_issue_number(self):
        self.add_job(14, "build")
        code, out, err = self.main("cancel", "14", stdin="why")
        self.assertEqual((code, out), (0, "014-x: cancelled\n"), err)
        self.assertEqual(self.saved("014-x")["stage"], "rejected")

    def test_the_final_cost_is_read_before_the_teardown(self):
        job = self.add_job(14, "build", cost_usd=1.0)
        self.mod.cost_usd = lambda job: 4.2 if Path(job["worktree"]).exists() else 0.0
        self.cancel(job)
        self.assertEqual(self.saved("014-x")["cost_usd"], 4.2)

    def test_rejection_md(self):
        job = self.add_job(14, "review")
        self.cancel(job)
        self.assertEqual(self.rejection(job),
                         f"REJECTED\n\nThe job was cancelled by @me while it was in review.\n\n{REASON}\n")

    def test_a_paused_job(self):
        job = self.add_job(14, "paused", paused_from="gate", unpaused=True)
        paused = self.mod.JOBS / "014-x" / "paused.md"
        paused.write_text("PAUSED\n")
        self.cancel(job)
        self.assertIn("cancelled by @me while it was in paused (paused from gate).", self.rejection(job))
        saved = self.saved("014-x")
        self.assertNotIn("paused_from", saved)
        self.assertNotIn("unpaused", saved)
        self.assertEqual(paused.read_text(), "PAUSED\n")

    def test_local_work_and_state_come_before_github(self):
        job = self.add_job(14, "build", pr=7)
        at_first_change = []

        def on_event(cmd):
            if cmd[0] == "gh" and cmd[1:3] not in (["pr", "view"], ["api", "user"]) and not at_first_change:
                at_first_change.append((Path(job["worktree"]).exists(), self.saved("014-x")["stage"],
                                        (self.mod.JOBS / "014-x" / "rejection.md").exists()))
        self.on_event = on_event
        self.cancel(job)
        self.assertEqual(at_first_change, [(False, "rejected", True)])
        steps = [self.events.index(e) for e in (
            ["orca", "terminal", "close", "--worktree", f"path:{job['worktree']}", "--all"],
            ["git", "worktree", "remove", "--force", job["worktree"]],
            ["git", "branch", "-D", job["branch"]])]
        self.assertEqual(steps, sorted(steps))

    def test_a_missing_worktree_is_not_an_error(self):
        job = self.add_job(14, "build")
        shutil.rmtree(job["worktree"])
        self.fails = lambda cmd: "is not a working tree" if cmd[:2] == ["git", "worktree"] else None
        self.assertEqual(self.cancel(job), "")
        self.assertIn(["git", "branch", "-D", job["branch"]], self.events)

    def test_the_issue_gets_the_reason_and_loses_its_labels(self):
        self.cancel(self.add_job(14, "spec"))
        ((*_, number, _, body),) = self.ran("gh", "issue", "comment")
        self.assertEqual(number, "14")
        self.assertEqual(body, f"{self.mod.MARKER}\n### Factory: cancelled\n\n{REASON}\n\nCancelled in spec.")
        self.assertEqual(self.removed_labels("issue", 14), ISSUE_LABELS)
        self.assertEqual(self.ran("gh", "issue", "close"), [])

    def test_a_cancelled_job_frees_its_slot(self):
        self.mod.CONCURRENCY = 1
        job = self.add_job(14, "build")
        with self.assertRaises(self.mod.Refused):
            self.mod.require_slot(None)
        self.cancel(job)
        self.mod.require_slot(None)


class CancelPrTest(CancelTestCase):
    def assert_pr_closed(self, job, pr):
        self.assertEqual(self.removed_labels("pr", pr), ["factory:needs-human"])
        self.assertEqual(self.ran("gh", "pr", "close"), [["gh", "pr", "close", str(pr)]])
        self.assertIn(["git", "push", "origin", "--delete", job["branch"]], self.events)

    def test_a_recorded_pr(self):
        job = self.add_job(14, "review", pr=7, pr_url="pr/7")
        self.assertEqual(self.cancel(job), "")
        self.assert_pr_closed(job, 7)
        self.assertEqual(self.ran("gh", "pr", "list"), [])

    def test_an_unrecorded_draft(self):
        self.open_prs = [{"number": 7, "url": "pr/7"}]
        job = self.add_job(14, "build")
        self.assertEqual(self.cancel(job), "")
        self.assert_pr_closed(job, 7)
        saved = self.saved("014-x")
        self.assertEqual((saved["pr"], saved["pr_url"]), (7, "pr/7"))

    def test_no_pr_and_no_remote_branch(self):
        job = self.add_job(14, "spec")
        self.fails = lambda cmd: ("error: unable to delete 'x': remote ref does not exist"
                                  if cmd[:2] == ["git", "push"] else None)
        self.assertEqual(self.cancel(job), "")
        self.assertEqual(self.ran("gh", "pr", "close"), [])
        self.assertEqual(len(self.ran("git", "push", "origin", "--delete", job["branch"])), 1)

    def test_several_open_prs_are_left_to_the_user(self):
        self.open_prs = [{"number": 7, "url": "pr/7"}, {"number": 8, "url": "pr/8"}]
        (line,) = self.warnings(self.cancel(self.add_job(14, "build")))
        self.assertIn("couldn't look up the PR from factory/014-x; close it by hand if there is one", line)
        self.assertIn("found 2 open PRs", line)
        self.assertEqual(self.ran("gh", "pr", "close"), [])


class CancelRefusedTest(CancelTestCase):
    def test_refused_stages(self):
        for n, stage in enumerate(REFUSED, start=14):
            with self.subTest(stage=stage):
                self.assert_untouched(self.add_job(n, stage, pr=7), f"is in {stage}, which can't be cancelled")
                self.assertEqual(self.events, [])

    def test_an_empty_reason(self):
        job = self.add_job(14, "build")
        for stdin in ("", "  \n\t\n"):
            with self.subTest(stdin=stdin):
                self.assert_untouched(job, "no reason on stdin", stdin=stdin)

    def test_a_merged_pr(self):
        self.pr_state = "MERGED"
        self.assert_untouched(self.add_job(14, "review", pr=7), "PR #7 is already merged: run `job queue`")


class CancelFailureTest(CancelTestCase):
    def test_every_gh_call_fails(self):
        self.fails = lambda cmd: "gh is down\ntry again" if cmd[0] == "gh" else None
        job = self.add_job(14, "build")
        lines = self.warnings(self.cancel(job))
        for what in ("comment on issue #14", "look up the PR from factory/014-x",
                     *(f"remove the label {name} from issue #14" for name in FACTORY_LABELS)):
            self.assertEqual(len([l for l in lines if f"couldn't {what};" in l]), 1, what)
        self.assertFalse(Path(job["worktree"]).exists())
        self.assertIn("cancelled by the factory's operator while it was in build.", self.rejection(job))
        self.assertIn(REASON, self.rejection(job))

    def test_every_gh_call_fails_with_a_recorded_pr(self):
        self.fails = lambda cmd: "gh is down" if cmd[0] == "gh" else None
        lines = self.warnings(self.cancel(self.add_job(14, "review", pr=7)))
        for what in ("check whether PR #7 is merged", "remove the label factory:needs-human from PR #7",
                     "close PR #7"):
            self.assertEqual(len([l for l in lines if f"couldn't {what};" in l]), 1, what)

    def test_only_the_comment_fails(self):
        self.fails = lambda cmd: "gh is down" if cmd[:3] == ["gh", "issue", "comment"] else None
        job = self.add_job(14, "review", pr=7)
        (line,) = self.warnings(self.cancel(job))
        self.assertIn("couldn't comment on issue #14; do it by hand", line)
        self.assertEqual(self.removed_labels("issue", 14), ISSUE_LABELS)
        self.assertEqual(self.removed_labels("pr", 7), ["factory:needs-human"])
        self.assertEqual(len(self.ran("gh", "pr", "close", "7")), 1)
        self.assertEqual(len(self.ran("git", "push", "origin", "--delete", job["branch"])), 1)

    def test_orca_fails(self):
        self.orca_ok = False
        job = self.add_job(14, "build")
        self.assertEqual(self.warnings(self.cancel(job)),
                         ["job: couldn't close 014-x's Orca tabs; close them by hand"])
        self.assertFalse(Path(job["worktree"]).exists())

    def test_every_git_call_fails(self):
        self.fails = lambda cmd: "permission denied" if cmd[0] == "git" else None
        job = self.add_job(14, "build")
        lines = self.warnings(self.cancel(job))
        self.assertEqual([l.split(";")[0] for l in lines], [
            f"job: couldn't remove the worktree {job['worktree']}",
            "job: couldn't delete the local branch factory/014-x",
            "job: couldn't delete the remote branch factory/014-x"])
        self.assertEqual(self.removed_labels("issue", 14), ISSUE_LABELS)


class RejectUnchangedTest(CancelTestCase):
    def test_advance_and_reject_still_refuse_running_stages(self):
        self.assertEqual(self.mod.REJECTABLE, {"needs-info", "needs-human"})
        for n, stage in enumerate(NOT_REJECTABLE, start=14):
            with self.subTest(stage=stage):
                job = self.add_job(n, stage)
                self.assert_refused(job, ["advance", job["id"], "rejected"], "not a legal transition")
                self.assert_refused(job, ["reject", job["id"]], "not needs-info or needs-human", stdin="why")
        self.assertEqual(self.events, [])

    def test_help_lists_cancel(self):
        self.assertIn("job cancel <job>", self.main("--help")[1])


if __name__ == "__main__":
    unittest.main()
