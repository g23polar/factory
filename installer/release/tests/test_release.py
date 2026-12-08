"""Tests for installer/release/release.py, in scratch repositories.

Run: python3 -m unittest discover -q -s installer/release/tests
"""

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

from test_shipped_hashes import JOB, LIST, ROOT, SKILL, commit_all, edit, generate, git, make_repo

VERSION = f"{SKILL}/VERSION"
CHANGELOG = f"{SKILL}/CHANGELOG.md"
TESTS = f"{SKILL}/tests/test_manifest.py"
HOSTILE_VERSIONS = ["3.0.0\n4.0.0\n", "3.0.0\n\n", "\n3.0.0\n", "$(id)\n", "3.0.0$(id)\n", "v3.0.0\n", "3.0\n",
                    "3.0.0-rc1\n", "03.0.0\n", "3.0.0 \n", "3.0.0\r\n", "../3.0.0\n", "٣.0.0\n", ""]


def release(repo, *args, env=None):
    return subprocess.run([sys.executable, str(repo / "installer/release/release.py"), *map(str, args)],
                          capture_output=True, text=True, env=env)


def scratch():
    return Path(tempfile.mkdtemp(prefix="ifactory-release-out-"))


def release_repo():
    """A scratch repo at version 1.2.3, with what a release archive needs."""
    repo = make_repo()
    (repo / VERSION).write_text("1.2.3\n")
    for name in ("LICENSE", "NOTICE"):
        (repo / name).write_text(f"{name}\n")
    commit_all(repo)
    return repo


class ReleaseTestCase(unittest.TestCase):
    def assert_ok(self, res):
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def assert_fails(self, res, message=""):
        self.assertNotEqual(res.returncode, 0, res.stdout)
        self.assertEqual(res.stdout, "")
        self.assertTrue(res.stderr.strip())
        self.assertNotIn("Traceback", res.stderr)
        self.assertIn(message, res.stderr)


class VersionTest(ReleaseTestCase):
    def test_valid(self):
        repo = make_repo()
        for text in ("3.0.0\n", "3.0.0", "0.10.200\n"):
            with self.subTest(text=text):
                (repo / VERSION).write_text(text)
                res = release(repo, "version")
                self.assert_ok(res)
                self.assertEqual(res.stdout, text.strip() + "\n")

    def test_hostile_version_stops_every_command(self):
        repo = make_repo()
        out = scratch()
        for text in HOSTILE_VERSIONS:
            (repo / VERSION).write_bytes(text.encode())
            for args in (["version"], ["notes", out / "notes.md"], ["check-bump"], ["build", "0" * 40, out]):
                with self.subTest(text=text, command=args[0]):
                    self.assert_fails(release(repo, *args))
        (repo / VERSION).unlink()
        self.assert_fails(release(repo, "version"))
        self.assertEqual(list(out.iterdir()), [])


class NotesTest(ReleaseTestCase):
    @classmethod
    def setUpClass(cls):
        cls.repo = make_repo()
        (cls.repo / VERSION).write_text("1.2.3\n")

    def notes(self, changelog):
        (self.repo / CHANGELOG).write_bytes(changelog)
        self.out = scratch() / "notes.md"
        return release(self.repo, "notes", self.out)

    def assert_notes(self, changelog, want):
        self.assert_ok(self.notes(changelog))
        self.assertEqual(self.out.read_bytes(), want)

    def assert_refused(self, changelog, message):
        self.assert_fails(self.notes(changelog), message)
        self.assertFalse(self.out.exists())

    def test_section_stops_at_the_next(self):
        text = b"# Changelog\n\n## 1.2.3\n\n### Added\n- new\n\n## 1.2.2\n- old\n"
        self.assert_notes(text, b"### Added\n- new\n")

    def test_section_does_not_include_the_one_before(self):
        self.assert_notes(b"## 1.2.4\n- newer\n## 1.2.3\n- this", b"- this\n")

    def test_body_is_verbatim(self):
        body = ("  - `id` $(id) ${HOME} \"double\" 'single' \\n %s\n\n\n#not a heading\n##1.2.2\n"
                "- crlf\r\n- trailing space  \n- ünïcode\tand tab  \n").encode() + b"- \xff not UTF-8\n"
        self.assert_notes(b"## 1.2.3\n\n \t\n" + body + b"\n  \n\n## 1.2.2\n", body)

    def test_missing(self):
        for text in (b"", b"# Changelog\n", b"## 1.2.2\n- old\n", b"### 1.2.3\n- deeper\n", b"## 1.2.30\n- other\n"):
            with self.subTest(text=text):
                self.assert_refused(text, "0 sections")

    def test_inexact_heading_is_not_the_section(self):
        for heading in (b"## 1.2.3 ", b"## v1.2.3", b"## 1.2.3\r", b" ## 1.2.3", b"##  1.2.3", b"## [1.2.3]"):
            with self.subTest(heading=heading):
                self.assert_refused(heading + b"\n- text\n", "0 sections")

    def test_inexact_heading_ends_the_section(self):
        self.assert_notes(b"## 1.2.3\n- this\n## 1.2.3 \n- not this\n", b"- this\n")

    def test_empty(self):
        for text in (b"## 1.2.3", b"## 1.2.3\n", b"## 1.2.3\n \n\t\n\r\n", b"## 1.2.3\n\n## 1.2.2\n- old\n"):
            with self.subTest(text=text):
                self.assert_refused(text, "empty")

    def test_duplicated(self):
        self.assert_refused(b"## 1.2.3\n- a\n## 1.2.2\n- b\n## 1.2.3\n- c\n", "2 sections")

    def test_a_missing_changelog_fails(self):
        self.notes(b"")
        (self.repo / CHANGELOG).unlink()
        self.assert_fails(release(self.repo, "notes", self.out), "CHANGELOG.md")

    def test_this_checkout_has_a_section_for_its_version(self):
        out = scratch() / "notes.md"
        self.assert_ok(release(ROOT, "notes", out))
        self.assertTrue(out.read_bytes().strip())
        headings = [line for line in (ROOT / CHANGELOG).read_text().split("\n") if line.startswith("## ")]
        self.assertEqual(headings[0], f"## {(ROOT / VERSION).read_text().strip()}")


class CheckBumpTest(ReleaseTestCase):
    def setUp(self):
        self.repo = release_repo()

    def check(self, **kwargs):
        return release(self.repo, "check-bump", **kwargs)

    def tag(self):
        git(self.repo, "tag", "v1.2.3")

    def assert_changed(self, *paths):
        res = self.check()
        self.assert_fails(res, "bump")
        self.assertIn("CHANGELOG.md section", res.stderr)
        self.assertEqual([line.strip() for line in res.stderr.splitlines() if line.startswith("  ")], list(paths))

    def test_no_tag_passes(self):
        self.assert_ok(self.check())
        edit(self.repo, JOB)
        generate(self.repo)
        for name in ("v1.2.2", "v1.2.30", "1.2.3", "v1.2.3/x"):
            git(self.repo, "tag", name)
        git(self.repo, "branch", "v1.2.3")
        self.assert_ok(self.check())

    def test_tag_and_no_change_passes(self):
        self.tag()
        self.assert_ok(self.check())
        edit(self.repo, "LICENSE")
        edit(self.repo, "installer/release/shipped_hashes.py")
        commit_all(self.repo)
        self.assert_ok(self.check())

    def test_shipped_change_fails(self):
        git(self.repo, "tag", "-a", "-m", "annotated", "v1.2.3")
        edit(self.repo, JOB)
        generate(self.repo)
        self.assert_changed(LIST, JOB)
        commit_all(self.repo)
        self.assert_changed(LIST, JOB)

    def test_changelog_change_fails(self):
        self.tag()
        edit(self.repo, CHANGELOG)
        self.assert_changed(CHANGELOG)

    def test_template_test_change_fails(self):
        self.tag()
        path = f"{SKILL}/template/factory/tests/test_assign.py"
        edit(self.repo, path)
        generate(self.repo)
        self.assert_changed(LIST, path)

    def test_added_file_fails(self):
        self.tag()
        path = f"{SKILL}/new file\n.md"
        (self.repo / path).write_text("new\n")
        self.assert_ok(self.check())  # untracked
        git(self.repo, "add", "-A")
        self.assert_fails(self.check(), path)

    def test_added_update_factory_fails(self):
        self.tag()
        path = "installer/update-factory/SKILL.md"
        (self.repo / path).parent.mkdir(exist_ok=True)
        (self.repo / path).write_text("new\n")
        git(self.repo, "add", "-A")
        generate(self.repo)
        self.assert_changed(LIST, path)

    def test_removed_file_fails(self):
        self.tag()
        (self.repo / f"{SKILL}/SKILL.md").unlink()
        self.assert_changed(f"{SKILL}/SKILL.md")
        commit_all(self.repo)
        self.assert_changed(f"{SKILL}/SKILL.md")

    def test_mode_change_fails(self):
        self.tag()
        for path in (f"{SKILL}/SKILL.md", LIST):
            with self.subTest(path=path):
                (self.repo / path).chmod(0o755)
                self.assert_changed(path)
                (self.repo / path).chmod(0o644)

    def test_tests_only_change_passes(self):
        self.tag()
        edit(self.repo, TESTS)
        (self.repo / f"{SKILL}/tests/test_new.py").write_text("new = 1\n")
        git(self.repo, "add", "-A")
        generate(self.repo)
        self.assertIn(LIST.encode(), git(self.repo, "diff", "--name-only", "v1.2.3"))
        self.assert_ok(self.check())
        commit_all(self.repo)
        self.assert_ok(self.check())

    def test_other_hash_list_change_fails(self):
        self.tag()
        for section, path in (("skill_files", "install-factory/SKILL.md"), ("repo_files", "factory/bin/job"),
                              ("repo_files", "install-factory/tests/x.py"), ("skill_files", "install-factory/new.md")):
            with self.subTest(section=section, path=path):
                known = json.loads((self.repo / LIST).read_bytes())
                known[section].setdefault(path, []).append("0" * 64)
                (self.repo / LIST).write_text(json.dumps(known))
                generate(self.repo)  # keeps the entry, so the list is up to date
                generate(self.repo, "--check")
                self.assert_changed(LIST)
                git(self.repo, "checkout", "-q", "--", LIST)

    def test_bump_passes(self):
        self.tag()
        edit(self.repo, JOB)
        generate(self.repo)
        (self.repo / VERSION).write_text("1.2.4\n")
        self.assert_ok(self.check())

    def test_stale_hash_list_fails(self):
        edit(self.repo, JOB)
        self.assert_fails(self.check(), "--check")
        git(self.repo, "checkout", "-q", "--", JOB)
        self.tag()
        edit(self.repo, TESTS)
        self.assert_fails(self.check(), "--check")

    def test_git_failure_fails(self):
        self.assert_fails(self.check(env={**os.environ, "PATH": str(scratch())}))
        (self.repo / ".git").rename(self.repo / "not-git")
        self.assert_fails(self.check())

    def test_unreadable_tag_is_not_a_missing_tag(self):
        ref = self.repo / ".git/refs/tags/v1.2.3"
        for text in ("broken\n", "0123456789" * 4 + "\n"):
            with self.subTest(text=text):
                ref.write_text(text)
                self.assert_fails(self.check())
        blob = git(self.repo, "rev-parse", "HEAD:LICENSE").decode()
        ref.write_text(blob)
        self.assert_fails(self.check())

    def test_each_git_command_failing_fails(self):
        self.tag()
        real = subprocess.run(["which", "git"], capture_output=True, text=True, check=True).stdout.strip()
        for command in ("for-each-ref", "rev-parse", "diff"):
            with self.subTest(command=command):
                bin_dir = scratch()
                (bin_dir / "git").write_text(f'#!/bin/sh\n[ "$1" = {command} ] && exit 1\nexec "{real}" "$@"\n')
                (bin_dir / "git").chmod(0o755)
                self.assert_fails(self.check(env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}), command)


class BuildTest(ReleaseTestCase):
    NAMES = ["factory-1.2.3.tar.gz", "factory-1.2.3.tar.gz.sha256"]

    def setUp(self):
        self.repo = release_repo()
        self.out = scratch() / "new" / "out"

    def head(self):
        return git(self.repo, "rev-parse", "HEAD").decode().strip()

    def build(self, commit=None):
        return release(self.repo, "build", commit or self.head(), self.out)

    def assert_built(self, commit=None):
        self.assert_ok(self.build(commit))
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), self.NAMES)
        return (self.out / self.NAMES[0]).read_bytes()

    def assert_refused(self, message, commit=None):
        # Output of an earlier build must not survive a failed one either.
        self.out.mkdir(parents=True, exist_ok=True)
        for name in self.NAMES:
            (self.out / name).write_text("old\n")
        self.assert_fails(self.build(commit), message)
        self.assertEqual(list(self.out.iterdir()), [])

    def members(self, data):
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            return {m.name: (m, tar.extractfile(m).read() if m.isreg() else None) for m in tar.getmembers()}

    def test_two_builds_are_identical(self):
        first = self.assert_built()
        os.utime(self.repo / JOB, (0, 0))
        self.out = scratch()
        self.assertEqual(self.assert_built(), first)

    def test_contents(self):
        (self.repo / f"{SKILL}/untracked.md").write_text("untracked\n")
        members = self.members(self.assert_built())
        self.assertEqual({name.split("/")[0] for name in members}, {"factory-1.2.3"})
        self.assertTrue(all(m.isreg() or m.isdir() for m, _ in members.values()))
        files = {name.split("/", 1)[1]: data for name, (m, data) in members.items() if m.isreg()}
        tracked = git(self.repo, "ls-files", "-z", SKILL, "installer/update-factory", "LICENSE",
                      "NOTICE").decode().split("\0")[:-1]
        self.assertEqual(sorted(files), sorted(tracked))
        self.assertEqual(files[VERSION], b"1.2.3\n")
        self.assertEqual(files[f"{SKILL}/COMMIT"], f"{self.head()}\n".encode())
        self.assertEqual(files["LICENSE"], b"LICENSE\n")
        self.assertTrue(members[f"factory-1.2.3/{JOB}"][0].mode & 0o100)

    def test_update_factory_is_included_when_tracked(self):
        path = "installer/update-factory/SKILL.md"
        (self.repo / path).parent.mkdir(exist_ok=True)
        (self.repo / path).write_text("update\n")
        old = self.head()
        commit_all(self.repo)
        self.assertEqual(self.members(self.assert_built())[f"factory-1.2.3/{path}"][1], b"update\n")
        self.assertNotIn(f"factory-1.2.3/{path}", self.members(self.assert_built(old)))

    def test_checksum(self):
        data = self.assert_built()
        want = f"{hashlib.sha256(data).hexdigest()}  factory-1.2.3.tar.gz\n"
        self.assertEqual((self.out / self.NAMES[1]).read_bytes(), want.encode())
        subprocess.run(["shasum", "-a", "256", "-c", self.NAMES[1]], cwd=self.out, check=True, capture_output=True)

    def test_symlink_fails(self):
        git(self.repo, "rm", "-rq", "--cached", "installer/update-factory")
        (self.repo / "installer/update-factory").rename(self.repo / "update-factory")
        for path in (f"{SKILL}/link", f"{SKILL}/template/factory/bin/link", "installer/update-factory"):
            with self.subTest(path=path):
                (self.repo / path).symlink_to("SKILL.md")
                commit_all(self.repo)
                self.assert_refused("120000")
                git(self.repo, "rm", "-q", path)
                commit_all(self.repo)
        git(self.repo, "rm", "-q", "NOTICE")
        (self.repo / "NOTICE").symlink_to("LICENSE")
        commit_all(self.repo)
        self.assert_refused("120000")

    def test_submodule_fails(self):
        git(self.repo, "rm", "-rq", "--cached", "installer/update-factory")
        git(self.repo, "commit", "-qm", "no update-factory")
        for path in (f"{SKILL}/sub", "installer/update-factory"):
            with self.subTest(path=path):
                git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{self.head()},{path}")
                git(self.repo, "commit", "-qm", "submodule")
                self.assert_refused("160000")
                git(self.repo, "rm", "-q", "--cached", path)
                git(self.repo, "commit", "-qm", "no submodule")

    def test_missing_path_fails(self):
        for path in ("LICENSE", "NOTICE", SKILL):
            with self.subTest(path=path):
                head = self.head()
                git(self.repo, "rm", "-rq", "--cached", path)
                git(self.repo, "commit", "-qm", "remove")
                self.assert_refused(f"{path} is not in")
                git(self.repo, "reset", "-q", head)

    def test_license_that_is_a_directory_fails(self):
        git(self.repo, "rm", "-q", "LICENSE")
        (self.repo / "LICENSE").mkdir()
        (self.repo / "LICENSE/text").write_text("x\n")
        commit_all(self.repo)
        self.assert_refused("LICENSE is not in")

    def test_license_left_out_of_the_archive_fails(self):
        (self.repo / ".gitattributes").write_text(f"{SKILL}/COMMIT export-subst\nNOTICE export-ignore\n")
        commit_all(self.repo)
        self.assert_refused("no file NOTICE")

    def test_not_a_full_commit_sha_fails(self):
        head = self.head()
        git(self.repo, "tag", "-a", "-m", "tag", "annotated")
        for commit in ("HEAD", "main", head[:12], head.upper(), head + "\n", "$(id)", "--output=x", "0" * 40, "",
                       git(self.repo, "rev-parse", "HEAD^{tree}").decode().strip(),
                       git(self.repo, "rev-parse", "annotated").decode().strip()):
            with self.subTest(commit=commit):
                self.out.mkdir(parents=True, exist_ok=True)
                self.assert_fails(release(self.repo, "build", commit, self.out))
                self.assertEqual(list(self.out.iterdir()), [])

    def test_wrong_commit_fails(self):
        (self.repo / ".gitattributes").write_text("")
        commit_all(self.repo)
        self.assert_refused("COMMIT is not")
        (self.repo / f"{SKILL}/COMMIT").write_text("0" * 40 + "\n")
        commit_all(self.repo)
        self.assert_refused("COMMIT is not")

    def test_version_other_than_the_checkout_fails(self):
        head = self.head()
        (self.repo / VERSION).write_text("1.2.4\n")
        commit_all(self.repo)
        (self.repo / VERSION).write_text("1.2.3\n")
        self.assert_refused("VERSION is not 1.2.3")
        self.assert_built(head)

    def test_git_failure_fails(self):
        commit = self.head()
        (self.repo / ".git").rename(self.repo / "not-git")
        self.assert_refused("", commit)


if __name__ == "__main__":
    unittest.main()
