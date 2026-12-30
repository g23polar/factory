"""Tests for the `locked` label: `job create` claims an issue so only one factory
works on it, `job queue` skips an issue another factory holds, and rejection and
cancel release it. `gh`, `git` and Orca are faked as in test_retry_failed.py.

Run from the repo root: python3 -m unittest discover -s factory/tests
"""

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_cancel import CancelTestCase  # noqa: E402
from test_retry_failed import JobTestCase, load_job  # noqa: E402

LOCK = "<!-- factory-lock -->"


def claim(id, association="OWNER", body=LOCK):
    return {"event": "commented", "id": id, "body": body, "author_association": association}


def unlabeled(name, id=1):
    return {"event": "unlabeled", "id": id, "label": {"name": name}}


class LockTestCase(JobTestCase):
    def setUp(self):
        super().setUp()
        self.issue_labels = ["factory"]
        self.worktrees = []
        self.fails = lambda cmd: False
        self.before_timeline = []  # run once, just before the next timeline read
        base_run = self.mod.run

        def fake_run(cmd, cwd=None, check=True):
            if self.fails(cmd):
                self.calls.append(cmd)
                raise self.mod.Refused(f"`{' '.join(cmd)}` failed: HTTP 502")
            if cmd[:4] == ["gh", "api", "-X", "DELETE"]:
                self.calls.append(cmd)
                gone = int(cmd[4].rsplit("/", 1)[1])
                self.timeline[:] = [e for e in self.timeline if e.get("id") != gone]
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[:2] == ["gh", "api"] and "/timeline" in cmd[-1] and self.before_timeline:
                self.before_timeline.pop()()
            return base_run(cmd, cwd, check)
        self.mod.run = fake_run
        self.mod.fetch_issue = lambda n: {"number": int(n), "title": f"issue {n}", "state": "OPEN",
                                          "url": f"u/{n}", "labels": [{"name": l} for l in self.issue_labels],
                                          "author": {"login": "octo"}, "body": "", "comments": []}
        self.mod.make_worktree = lambda job: self.worktrees.append(job["id"])

    def run_main(self, mod, *argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        real_stdin = mod.sys.stdin
        mod.sys.stdin = io.StringIO(stdin)
        with redirect_stdout(out), redirect_stderr(err):
            try:
                mod.main(list(argv))
            except SystemExit as e:
                code = e.code
            finally:
                mod.sys.stdin = real_stdin
        return code, out.getvalue(), err.getvalue()

    def ran(self, *prefix):
        return [c for c in self.calls if c[:len(prefix)] == list(prefix)]

    def posts(self):
        return self.ran("gh", "api", "-X", "POST")

    def deletes(self):
        return self.ran("gh", "api", "-X", "DELETE")

    def timeline_reads(self):
        return [c for c in self.calls if c[:2] == ["gh", "api"] and "/timeline" in c[-1]]

    def lock_changes(self, name="locked"):
        """Every label call on an issue that adds or removes the lock label."""
        return [g for g in self.github if g[0] == "label" and name in g[2].values()]

    def job_dirs(self, mod=None):
        return sorted(p.name for p in (mod or self.mod).JOBS.iterdir())


class CreateTest(LockTestCase):
    def test_create_claims_before_the_job_folder(self):
        seen = []
        real_label, real_run = self.mod.label, self.mod.run
        self.mod.label = lambda *a, **k: seen.append(("label", self.job_dirs())) or real_label(*a, **k)
        self.mod.run = lambda cmd, cwd=None, check=True: (seen.append((cmd[3], self.job_dirs()))
                                                          if cmd[:4] == ["gh", "api", "-X", "POST"] else None
                                                          ) or real_run(cmd, cwd, check)
        code, out, err = self.main("create", "14")
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "001-issue-14\n")
        self.assertEqual(self.lock_changes(), [("label", ("issue", "14"), {"add": "locked"})])
        (post,) = self.posts()
        self.assertEqual(post[4], "repos/{owner}/{repo}/issues/14/comments")
        body = post[-1].removeprefix("body=")
        self.assertTrue(body.startswith(f"{self.mod.MARKER}\n{LOCK}\n### Factory: locked\n"), body)
        self.assertIn("@me", body)
        self.assertIn("001-issue-14", body)
        self.assertEqual(len(self.timeline_reads()), 1)
        self.assertIn("--paginate", self.timeline_reads()[0])
        self.assertEqual(seen, [("label", []), ("POST", [])])
        self.assertEqual(self.job_dirs(), ["001-issue-14"])
        self.assertEqual(self.worktrees, ["001-issue-14"])
        self.assertEqual(self.deletes(), [])

    def test_create_makes_the_label_without_force(self):
        self.assertEqual(self.main("create", "14")[0], 0)
        self.assertIn(["gh", "label", "create", "locked", "--color", "5319E7",
                       "--description", "A factory is working on this issue"], self.calls)

    def test_create_refuses_a_locked_issue(self):
        self.issue_labels = ["factory", "locked"]
        code, out, err = self.main("create", "14")
        self.assertNotEqual(code, 0)
        self.assertIn("job: issue #14 is locked: another factory is working on it", err)
        self.assertEqual(self.job_dirs(), [])
        self.assertEqual(self.github, [])
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.ran("gh", "label", "create"), [])
        self.assertEqual(self.worktrees, [])

    def test_earlier_checks_come_before_the_lock(self):
        self.issue_labels = ["locked"]
        code, _, err = self.main("create", "14")
        self.assertNotEqual(code, 0)
        self.assertIn("isn't labeled factory", err)

    def test_the_lock_label_defaults_to_locked(self):
        self.assertNotIn("locked", self.mod.LABELS)
        self.assertEqual(self.mod.lock_label(), "locked")

    def test_a_configured_lock_label(self):
        self.mod.LABELS["locked"] = "factory:locked"
        self.issue_labels = ["factory", "locked"]  # not the configured name: not locked
        code, _, err = self.main("create", "14")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.lock_changes("factory:locked"), [("label", ("issue", "14"), {"add": "factory:locked"})])
        self.assertEqual(self.lock_changes(), [])
        self.issue_labels = ["factory", "factory:locked"]
        code, _, err = self.main("create", "15")
        self.assertNotEqual(code, 0)
        self.assertIn("issue #15 is locked: another factory is working on it", err)
        self.assertEqual(self.mod.lock_winner([claim(5), unlabeled("locked", 6), claim(7)]), 5)
        self.assertEqual(self.mod.lock_winner([claim(5), unlabeled("factory:locked", 6), claim(7)]), 7)


class CreateFailureTest(LockTestCase):
    def assert_no_job(self, code, err):
        self.assertNotEqual(code, 0)
        self.assertTrue(err.startswith("job: issue #14: couldn't "), err)
        self.assertEqual(self.job_dirs(), [])
        self.assertEqual(self.worktrees, [])

    def test_adding_the_label_fails(self):
        self.label_fails = True
        code, _, err = self.main("create", "14")
        self.assert_no_job(code, err)
        self.assertIn("couldn't add the locked label", err)
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.timeline_reads(), [])

    def test_posting_the_claim_fails(self):
        self.fails = lambda cmd: cmd[:4] == ["gh", "api", "-X", "POST"]
        code, _, err = self.main("create", "14")
        self.assert_no_job(code, err)
        self.assertEqual(self.deletes(), [])
        self.assertEqual(self.lock_changes(), [("label", ("issue", "14"), {"add": "locked"})])
        self.assertIn("remove the label by hand if no factory is working on it", err)

    def test_reading_the_timeline_fails(self):
        self.fails = lambda cmd: "/timeline" in cmd[-1]
        code, _, err = self.main("create", "14")
        self.assert_no_job(code, err)
        (post,) = self.posts()
        self.assertEqual(self.deletes(), [["gh", "api", "-X", "DELETE", "repos/{owner}/{repo}/issues/comments/101"]])
        self.assertEqual(self.timeline, [])
        self.assertEqual(self.lock_changes(), [("label", ("issue", "14"), {"add": "locked"})])
        self.assertIn("may now carry the locked label with no job: "
                      "remove the label by hand if no factory is working on it", err)

    def test_a_trusted_claim_of_another_factory_already_on_the_timeline(self):
        self.timeline.append(claim(50))
        code, _, err = self.main("create", "14")
        self.assertNotEqual(code, 0)
        self.assertIn("job: issue #14 is locked: another factory claimed it first", err)
        self.assertEqual(self.deletes(), [["gh", "api", "-X", "DELETE", "repos/{owner}/{repo}/issues/comments/101"]])
        self.assertEqual(self.timeline, [claim(50)])
        self.assertEqual(self.job_dirs(), [])


class RaceTest(LockTestCase):
    """Two factories share one issue. Both read it unlocked before either claims."""

    def other_factory(self):
        other = load_job()
        other.JOBS = Path(tempfile.mkdtemp()) / "jobs"
        other.JOBS.mkdir()
        for name in ("CONCURRENCY", "AUTONOMY", "CONFIG", "LABELS", "run", "fetch_issue", "notify", "label",
                     "comment", "assign", "orca_sync", "orca_pane", "make_worktree", "orca", "cost_usd"):
            setattr(other, name, getattr(self.mod, name))
        return other

    def assert_one_winner(self, first, second):
        (code_1, out_1, err_1), (code_2, out_2, err_2) = first, second
        self.assertEqual((code_1, out_1), (0, "001-issue-14\n"), err_1)
        self.assertNotEqual(code_2, 0)
        self.assertIn("issue #14 is locked: another factory claimed it first", err_2)
        self.assertEqual(self.job_dirs(), ["001-issue-14"])
        self.assertEqual(self.job_dirs(self.other), [])
        self.assertEqual([e["id"] for e in self.timeline], [101])
        self.assertEqual(self.deletes(), [["gh", "api", "-X", "DELETE", "repos/{owner}/{repo}/issues/comments/102"]])
        self.assertEqual([g[2] for g in self.lock_changes()], [{"add": "locked"}, {"add": "locked"}])

    def test_the_first_reads_before_the_second_posts(self):
        self.other = self.other_factory()
        first = self.main("create", "14")
        self.assertEqual(len(self.timeline_reads()), 1)
        second = self.run_main(self.other, "create", "14")
        self.assert_one_winner(first, second)

    def test_both_post_before_either_reads(self):
        self.other = self.other_factory()
        second = []
        self.before_timeline.append(lambda: second.append(self.run_main(self.other, "create", "14")))
        first = self.main("create", "14")
        self.assertEqual(len(self.posts()), 2)
        self.assertEqual(self.timeline_reads()[0], self.timeline_reads()[1])
        self.assert_one_winner(first, second[0])


class WinnerTest(LockTestCase):
    def test_the_lowest_claim_wins(self):
        self.assertEqual(self.mod.lock_winner([claim(9), claim(4), claim(7)]), 4)

    def test_claims_before_the_last_removal_are_ignored(self):
        timeline = [claim(3), unlabeled("locked", 10), claim(1), unlabeled("locked", 11), claim(8), claim(6)]
        self.assertEqual(self.mod.lock_winner(timeline), 6)
        self.assertIsNone(self.mod.lock_winner([claim(3), unlabeled("locked", 10)]))

    def test_removals_of_other_labels_are_ignored(self):
        self.assertEqual(self.mod.lock_winner([claim(3), unlabeled("factory", 10), claim(8)]), 3)

    def test_untrusted_authors_are_ignored(self):
        timeline = [claim(1, "NONE"), claim(2, "CONTRIBUTOR"), claim(5, "MEMBER"), claim(4, "COLLABORATOR")]
        self.assertEqual(self.mod.lock_winner(timeline), 4)
        self.assertIsNone(self.mod.lock_winner(timeline[:2]))

    def test_comments_without_the_marker_are_ignored(self):
        self.assertEqual(self.mod.lock_winner([claim(1, body="### Factory: locked"), claim(2)]), 2)
        self.assertIsNone(self.mod.lock_winner([claim(1, body="hello")]))

    def test_an_empty_timeline(self):
        self.assertIsNone(self.mod.lock_winner([]))


class QueueTest(LockTestCase):
    def queue(self):
        code, out, err = self.main("queue")
        self.assertEqual(code, 0, err)
        return out.splitlines()

    def test_a_locked_issue_without_a_job_is_skipped(self):
        self.mod.CONCURRENCY = 1
        self.add_issue(14)
        self.issues[-1]["labels"].append({"name": "locked"})
        self.add_issue(15)
        self.assertEqual(self.queue(), [
            "new\t15\t-\t-\tissue 15",
            "skip\t14\t-\t-\tlocked by another factory; remove the locked label on GitHub "
            "if no factory is working on it"])
        self.assertFalse([c for c in self.calls if "/issues/14/" in c[-1]], self.calls)

    def test_a_locked_issue_with_a_running_job_resumes(self):
        self.add_issue(14)
        self.issues[-1]["labels"].append({"name": "locked"})
        self.add_job(14, "build")
        self.assertEqual(self.queue(), ["resume\t14\t014-x\tbuild\tround 1"])

    def test_the_failed_note_says_to_remove_the_label(self):
        self.add_issue(14)
        self.add_job(14, "failed")
        (row,) = self.queue()
        self.assertIn("remove the locked label to start over", row)


class ReleaseTest(LockTestCase):
    def intake_reject(self):
        job = self.add_job(14, "intake", round=0)
        (self.mod.JOBS / job["id"] / "intake.md").write_text("DECISION: REJECT\n\nOut of scope.\n")
        return self.main("advance", job["id"], "rejected"), job

    def test_intake_rejection_releases_the_lock(self):
        (code, _, err), job = self.intake_reject()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.saved(job["id"])["stage"], "rejected")
        self.assertEqual(self.lock_changes(), [("label", ("issue", 14), {"remove": "locked"})])

    def test_job_reject_releases_the_lock(self):
        for n, stage in ((14, "needs-info"), (15, "needs-human")):
            with self.subTest(stage=stage):
                self.github.clear()
                job = self.add_job(n, stage)
                code, _, err = self.main("reject", job["id"], stdin="not now")
                self.assertEqual(code, 0, err)
                self.assertEqual(self.saved(job["id"])["stage"], "rejected")
                self.assertEqual(self.lock_changes(), [("label", ("issue", n), {"remove": "locked"})])

    def test_a_failed_release_does_not_block_the_rejection(self):
        real_label = self.mod.label

        def label(kind, number, add=None, remove=None):
            real_label(kind, number, add=add, remove=remove)
            if remove == "locked":
                raise self.mod.Refused("HTTP 502")
        self.mod.label = label
        (code, _, err), job = self.intake_reject()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.saved(job["id"])["stage"], "rejected")
        self.assertIn("job: couldn't remove the locked label from issue #14: HTTP 502", err)
        job = self.add_job(15, "needs-human")
        code, _, err = self.main("reject", job["id"], stdin="not now")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.saved(job["id"])["stage"], "rejected")
        self.assertIn("job: couldn't remove the locked label from issue #15: HTTP 502", err)

    def test_other_moves_keep_the_lock(self):
        job = self.blocked_build(14, retries=1)
        self.assertEqual(self.main("advance", job["id"], "failed", stdin="out of ideas")[0], 0)
        self.assertEqual(self.saved(job["id"])["stage"], "failed")
        job = self.add_job(15, "build")
        self.assertEqual(self.main("pause", job["id"], stdin="builder exited")[0], 0)
        self.assertEqual(self.saved(job["id"])["stage"], "paused")
        job = self.add_job(16, "approve", pr=7)
        (self.mod.JOBS / job["id"] / "decision.md").write_text("ESCALATE\n\n## For the human\npick a name\n")
        code, _, err = self.main("advance", job["id"], "needs-human")
        self.assertEqual(code, 0, err)
        code, _, err = self.main("advance", job["id"], "merged")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.saved(job["id"])["stage"], "merged")
        job = self.add_job(17, "review", pr=8)
        self.assertEqual(self.main("advance", job["id"], "merged")[0], 0)
        self.assertEqual(self.lock_changes(), [])
        self.assertFalse([c for c in self.calls if "locked" in c], self.calls)

    def test_help_mentions_the_lock_on_the_create_line(self):
        out = self.main("--help")[1]
        create = out.split("  job create ", 1)[1].split("\n  job ", 1)[0]
        self.assertIn("locked", create)
        self.assertIn("Locks the", create)
        for command in ("reject", "cancel"):
            entry = out.split(f"  job {command} ", 1)[1].split("\n  job ", 1)[0]
            self.assertIn("lock", entry, command)


class CancelReleaseTest(CancelTestCase):
    def test_cancel_releases_the_lock(self):
        self.cancel(self.add_job(14, "build"))
        self.assertIn("locked", self.removed_labels("issue", 14))

    def test_a_failed_release_does_not_block_the_cancel(self):
        self.fails = lambda cmd: "HTTP 502" if cmd[:3] == ["gh", "issue", "edit"] and cmd[-1] == "locked" else None
        (line,) = self.warnings(self.cancel(self.add_job(14, "build")))
        self.assertTrue(line.startswith("job: couldn't remove the locked label from issue #14; do it by hand:"), line)
        self.assertIn("HTTP 502", line)


if __name__ == "__main__":
    unittest.main()
