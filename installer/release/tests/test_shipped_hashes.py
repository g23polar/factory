"""Tests for installer/release/shipped_hashes.py and for what only this repository has (history, .gitattributes).

Run: python3 -m unittest discover -q -s installer/release/tests
"""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
SKILL = "installer/install-factory"
LIST = f"{SKILL}/shipped-hashes.json"
JOB = f"{SKILL}/template/factory/bin/job"
SECTION = "AGENTS.md#software-factory"
OLD_COMMIT = "86f7e37"


def load(root):
    spec = importlib.util.spec_from_file_location("install_factory", root / SKILL / "scripts/install_factory.py")
    mod = importlib.util.module_from_spec(spec)
    with mock.patch.object(sys, "dont_write_bytecode", True):
        spec.loader.exec_module(mod)
    return mod


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True).stdout


def commit_all(repo):
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "commit")
    return git(repo, "rev-parse", "HEAD").decode().strip()


def make_repo():
    """A scratch repo holding the working tree's installer/ and .gitattributes, uncommitted changes included."""
    repo = Path(tempfile.mkdtemp(prefix="ifactory-release-"))
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    shutil.copytree(ROOT / "installer", repo / "installer", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(ROOT / ".gitattributes", repo)
    commit_all(repo)
    generate(repo)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", "list")
    return repo


def generate(repo, *args, code=0, env=None):
    res = subprocess.run([sys.executable, str(repo / "installer/release/shipped_hashes.py"), *args],
                         capture_output=True, text=True, env=env)
    assert res.returncode == code, f"exit {res.returncode}: {res.stdout}{res.stderr}"
    return res


def edit(repo, rel, text="\n# edited\n"):
    with (repo / rel).open("a") as f:
        f.write(text)


def has_commit(commit):
    res = subprocess.run(["git", "cat-file", "-e", f"{commit}^{{commit}}"], cwd=ROOT, capture_output=True)
    return res.returncode == 0


class GeneratorTest(unittest.TestCase):
    def entries(self, repo):
        known = json.loads((repo / LIST).read_bytes())
        return {(s, path, h) for s in ("repo_files", "skill_files") for path, hs in known[s].items() for h in hs}

    def test_this_checkout_is_up_to_date(self):
        generate(ROOT, "--check")

    def test_check_reports_a_tracked_edit_and_writes_nothing(self):
        repo = make_repo()
        generate(repo, "--check")
        before = (repo / LIST).read_bytes()
        edit(repo, JOB)
        generate(repo, "--check", code=1)
        self.assertEqual((repo / LIST).read_bytes(), before)

    def test_a_run_adds_entries_and_keeps_old_ones(self):
        repo = make_repo()
        before = self.entries(repo)
        edit(repo, JOB)
        generate(repo)
        after = self.entries(repo)
        mod = load(repo)
        digest = mod.sha256((repo / JOB).read_bytes())
        self.assertEqual(after - before, {("repo_files", "factory/bin/job", digest),
                                          ("skill_files", "install-factory/template/factory/bin/job", digest)})
        self.assertTrue(before <= after)
        first = (repo / LIST).read_bytes()
        generate(repo)
        self.assertEqual((repo / LIST).read_bytes(), first)
        # An uncommitted version that is gone again stays listed.
        git(repo, "checkout", "-q", "--", JOB)
        generate(repo)
        self.assertEqual((repo / LIST).read_bytes(), first)
        self.assertEqual((repo / LIST).stat().st_mode & 0o777, 0o644)

    def test_a_missing_list_is_rebuilt_from_history(self):
        repo = make_repo()
        edit(repo, JOB)
        digest = load(repo).sha256((repo / JOB).read_bytes())
        commit_all(repo)
        git(repo, "rm", "-q", JOB, LIST)
        commit_all(repo)
        generate(repo, "--check", code=1)
        generate(repo)
        known = json.loads((repo / LIST).read_bytes())
        self.assertEqual(len(known["repo_files"]["factory/bin/job"]), 2)
        self.assertIn(digest, known["repo_files"]["factory/bin/job"])

    def test_a_version_only_in_a_merged_side_branch_is_found(self):
        repo = make_repo()
        git(repo, "checkout", "-q", "-b", "side")
        edit(repo, JOB)
        digest = load(repo).sha256((repo / JOB).read_bytes())
        commit_all(repo)
        git(repo, "checkout", "-q", "main")
        edit(repo, "installer/release/shipped_hashes.py")
        commit_all(repo)
        git(repo, "merge", "-q", "-s", "ours", "-m", "merge", "side")
        generate(repo)
        self.assertIn(digest, json.loads((repo / LIST).read_bytes())["repo_files"]["factory/bin/job"])

    def test_shallow_clone_passes_check(self):
        repo = make_repo()
        edit(repo, JOB)
        generate(repo)
        commit_all(repo)
        clone = Path(tempfile.mkdtemp(prefix="ifactory-clone-")) / "c"
        git(repo, "clone", "-q", "--depth", "1", repo.as_uri(), str(clone))
        self.assertEqual(git(clone, "rev-list", "--count", "HEAD").strip(), b"1")
        generate(clone, "--check")

    def test_what_is_listed(self):
        repo = make_repo()
        (repo / "installer/update-factory").mkdir(exist_ok=True)
        for name in ("SKILL.md", "VERSION", "CHANGELOG.md", "untracked.md"):
            (repo / "installer/update-factory" / name).write_text(f"{name}\n")
        git(repo, "add", "installer/update-factory/SKILL.md", "installer/update-factory/VERSION",
            "installer/update-factory/CHANGELOG.md")
        generate(repo)
        data = (repo / LIST).read_bytes()
        known = json.loads(data)
        self.assertEqual(list(known), ["format", "repo_files", "skill_files"])
        self.assertEqual(data.decode(), json.dumps(known, indent=2) + "\n")
        for section in ("repo_files", "skill_files"):
            self.assertEqual(list(known[section]), sorted(known[section]))
            for hashes in known[section].values():
                self.assertEqual(hashes, sorted(set(hashes)))
        tracked = git(repo, "ls-files", "installer/install-factory").decode().split()
        want = {path.split("/", 1)[1] for path in tracked} | {"update-factory/SKILL.md"}
        want -= {f"install-factory/{n}" for n in ("VERSION", "COMMIT", "CHANGELOG.md", "shipped-hashes.json")}
        self.assertTrue(want <= set(known["skill_files"]))
        for path in known["skill_files"]:
            self.assertNotIn(path.split("/", 1)[1], ("VERSION", "COMMIT", "CHANGELOG.md", "shipped-hashes.json"))
        self.assertNotIn("update-factory/untracked.md", known["skill_files"])
        self.assertIn(SECTION, known["repo_files"])
        intake = (repo / SKILL / "template/claude-agents/intake.md").read_bytes()
        self.assertIn(b"{{PROJECT_LINE}}", intake)
        self.assertIn(load(repo).sha256(intake), known["repo_files"][".claude/agents/intake.md"])

    def test_malformed_list_stops_unchanged(self):
        repo = make_repo()
        for text in ("{", "[]", '{"format": 1, "repo_files": {}}', "<<<<<<< HEAD\n",
                     '{"format": 1, "repo_files": {"a": ["zz"]}, "skill_files": {}}'):
            with self.subTest(text=text):
                (repo / LIST).write_text(text)
                generate(repo, code=2)
                generate(repo, "--check", code=2)
                self.assertEqual((repo / LIST).read_text(), text)

    def test_unmapped_template_path_stops_unchanged(self):
        repo = make_repo()
        before = (repo / LIST).read_bytes()
        (repo / SKILL / "template/new-kind.md").write_text("x\n")
        git(repo, "add", "-A")
        self.assertIn("new-kind.md", generate(repo, code=2).stderr)
        self.assertEqual((repo / LIST).read_bytes(), before)

    def test_failing_git_stops_unchanged(self):
        repo = make_repo()
        before = (repo / LIST).read_bytes()
        edit(repo, JOB)
        generate(repo, code=2, env={**os.environ, "PATH": tempfile.mkdtemp(prefix="ifactory-bin-")})
        (repo / ".git").rename(repo / "not-git")
        generate(repo, code=2)
        self.assertEqual((repo / LIST).read_bytes(), before)


class RepositoryTest(unittest.TestCase):
    def test_gitattributes_marks_only_commit(self):
        lines = [line for line in (ROOT / ".gitattributes").read_text().splitlines() if "export-subst" in line]
        self.assertEqual(lines, [f"{SKILL}/COMMIT export-subst"])
        self.assertEqual((ROOT / SKILL / "COMMIT").read_text(), "$Format:%H$\n")
        self.assertRegex((ROOT / SKILL / "VERSION").read_bytes(), rb"\A(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){2}\n\Z")

    def test_archive_is_stamped_with_head(self):
        repo = make_repo()
        head = git(repo, "rev-parse", "HEAD").decode().strip()
        out = Path(tempfile.mkdtemp(prefix="ifactory-archive-"))
        subprocess.run(["tar", "-x", "-C", str(out)], input=git(repo, "archive", "HEAD", SKILL), check=True)
        self.assertEqual((out / SKILL / "COMMIT").read_text(), head + "\n")
        self.assertEqual(load(out).source_commit(), head)

    def test_every_old_template_file_is_shipped(self):
        if not has_commit(OLD_COMMIT):
            if os.environ.get("FACTORY_REQUIRE_HISTORY") == "1":
                self.fail(f"commit {OLD_COMMIT} is not in this checkout")
            self.skipTest(f"commit {OLD_COMMIT} is not in this checkout")
        mod = load(ROOT)
        known = mod.load_shipped_hashes()["repo_files"]
        template = f"{SKILL}/template/"
        paths = git(ROOT, "ls-tree", "-r", "--name-only", OLD_COMMIT, "--", template).decode().split()
        self.assertTrue(paths)
        for path in paths:
            data = git(ROOT, "cat-file", "blob", f"{OLD_COMMIT}:{path}")
            installed = mod.installed_path(path[len(template):])
            if installed == SECTION:
                data = mod.factory_section(data)
            self.assertTrue(mod.is_shipped(installed, data, known), path)


if __name__ == "__main__":
    unittest.main()
