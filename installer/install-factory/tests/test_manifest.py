"""Tests for the installer version, commit, install records and shipped hashes.

Run: python3 -m unittest discover -q -s ~/.claude/skills/install-factory/tests
"""

import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SKILL = Path(__file__).resolve().parents[1]
INSTALLER = SKILL / "scripts" / "install_factory.py"
VERSION = (SKILL / "VERSION").read_text().strip()
INTAKE = ".claude/agents/intake.md"
SECTION = "AGENTS.md#software-factory"
PLACEHOLDER = "{{PROJECT_LINE}}"
ANSWERS = {
    "checks": [{"label": "smoke", "cmd": "test -f README.md", "limit": 60}],
    "project_line": "  A tiny test project.\n",
}
BIN = ["job", "gate", "route", "locked", "job-watch", "job-diff", "rtk-hook"]
AGENTS = ["approver", "builder", "intake", "reviewer-code", "reviewer-security",
          "reviewer-ui", "reviewer-ux", "spec-writer"]
# Runs the installer CLI (argv: installer path, then its arguments) with verify() stubbed, as in
# test_install_factory.py: the real one runs the installed repo's whole factory/tests suite.
STUB_VERIFY = r"""
import importlib.util, sys
sys.dont_write_bytecode = True
sys.argv = sys.argv[1:]
spec = importlib.util.spec_from_file_location("install_factory", sys.argv[0])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
mod.verify = lambda repo, timeout=None: {"policy tests": "ok", "checks.sh syntax": "ok", "job summary": "ok"}
mod.main(sys.argv[1:])
"""


def load(skill=SKILL):
    """The installer module of a skill directory, loaded without leaving bytecode beside it."""
    spec = importlib.util.spec_from_file_location("install_factory", skill / "scripts" / "install_factory.py")
    mod = importlib.util.module_from_spec(spec)
    with mock.patch.object(sys, "dont_write_bytecode", True):
        spec.loader.exec_module(mod)
    return mod


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def commit_all(repo):
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "commit")
    return git(repo, "rev-parse", "HEAD")


def make_repo(files=None):
    repo = Path(tempfile.mkdtemp(prefix="ifactory-"))
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    for rel, text in {"README.md": "hi\n", **(files or {})}.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    commit_all(repo)
    return repo


def copy_skill(dst):
    """A scratch copy of the skill, with COMMIT as in a checkout (not stamped)."""
    shutil.copytree(SKILL, dst, ignore=shutil.ignore_patterns("__pycache__"))
    (dst / "COMMIT").write_text("$Format:%H$\n")
    return dst


def write_answers(answers):
    path = Path(tempfile.mkdtemp(prefix="ifactory-answers-")) / "answers.json"
    path.write_text(json.dumps(answers))
    return str(path)


def install(repo, skill=SKILL, mod=None, **answers):
    """Install in this process, without the slow verify step. Returns the printed result."""
    mod = mod or load(skill)
    args = argparse.Namespace(repo=str(repo), answers=write_answers({**ANSWERS, **answers}),
                              force=False, no_labels=True)
    out = io.StringIO()
    with mock.patch.object(mod, "verify", lambda repo: {"policy tests": "ok"}), contextlib.redirect_stdout(out):
        mod.cmd_install(args)
    return json.loads(out.getvalue())


def records(repo):
    return (json.loads((repo / "factory/install.json").read_text()),
            json.loads((repo / ".claude/factory-install.json").read_text()))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def template_files(mod):
    """Installed path -> shipped bytes (templates unfilled, the AGENTS.md section normalised)."""
    files = {}
    for src in mod.TEMPLATE.rglob("*"):
        if src.is_file() and "__pycache__" not in src.parts:
            path = mod.installed_path(src.relative_to(mod.TEMPLATE).as_posix())
            data = src.read_bytes()
            files[path] = mod.factory_section(data) if path == SECTION else data
    return files


class RecordsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load()
        cls.repo = make_repo({"AGENTS.md": "# Rules\n\nBe kind.\n"})
        cls.result = install(cls.repo, mod=cls.mod)
        cls.committed, cls.local = records(cls.repo)

    def test_hashes_equal_the_files_on_disk(self):
        for path, digest in {**self.committed["files"], **self.local["files"]}.items():
            if path == SECTION:
                data = self.mod.factory_section((self.repo / "AGENTS.md").read_bytes())
            else:
                data = (self.repo / path).read_bytes()
            self.assertEqual(digest, sha(data), path)

    def test_each_record_holds_exactly_its_files(self):
        tests = [f"factory/tests/{p.name}" for p in (SKILL / "template/factory/tests").glob("*.py")]
        self.assertEqual(list(self.committed["files"]), sorted(
            [f"factory/bin/{name}" for name in BIN] + tests + ["factory/dashboard.html", SECTION]))
        self.assertEqual(list(self.local["files"]), sorted(
            [f".claude/agents/{name}.md" for name in AGENTS]
            + [f".claude/skills/{name}/SKILL.md" for name in ("factory", "catchup")]))

    def test_top_level_keys_and_values(self):
        keys = {"format", "version", "commit", "installed_at", "files", "edited"}
        rtk = {"rtk", "rtk_path", "rtk_version"} if self.committed["rtk"] == "wired" else {"rtk"}
        self.assertEqual(set(self.committed), keys | rtk | {"mode"})
        self.assertEqual(self.committed["mode"], "committed")
        self.assertEqual(set(self.local), keys | {"project_line"})
        for record in (self.committed, self.local):
            self.assertEqual(record["format"], 1)
            self.assertEqual(record["version"], VERSION)
            self.assertRegex(record["installed_at"], r"\A\d{4}-\d\d-\d\d\Z")
            self.assertEqual(record["edited"], [])
        self.assertEqual(self.local["project_line"], "A tiny test project.")
        self.assertEqual(self.local["commit"], self.committed["commit"])

    def test_records_are_0644_with_no_temp_file_left(self):
        for rel in ("factory/install.json", ".claude/factory-install.json"):
            path = self.repo / rel
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644, rel)
            self.assertTrue(path.read_text().endswith("}\n"))
            self.assertEqual([p.name for p in path.parent.iterdir() if "install.json" in p.name], [path.name])

    def test_shipped_files_are_byte_identical_to_the_template(self):
        shipped = {**self.committed["files"], **self.local["files"]}
        del shipped[SECTION]
        templates = template_files(self.mod)
        for path in shipped:
            want = templates[path]
            if path == INTAKE:
                want = want.replace(PLACEHOLDER.encode(), b"A tiny test project.")
            self.assertEqual((self.repo / path).read_bytes(), want, path)
            mode = 0o755 if path.startswith("factory/bin/") else 0o644
            self.assertEqual(stat.S_IMODE((self.repo / path).stat().st_mode), mode, path)

    def test_result_and_agent_log_name_the_install(self):
        self.assertIn(".claude/factory-install.json", self.result["written"])
        log = (self.repo / ".claude/agent-usage.md").read_text()
        self.assertIn(f"install-factory {VERSION}", log)
        self.assertIn(self.committed["commit"] or "commit unknown", log)

    def test_rtk_fields_stay_top_level(self):
        repo = make_repo()
        with mock.patch.object(self.mod, "detect_rtk", lambda: ("/opt/bin/rtk", "9.9.9")), \
                mock.patch.object(self.mod, "global_rtk_hook", lambda: False):
            install(repo, mod=self.mod, rtk=True)
        committed, local = records(repo)
        self.assertEqual([committed[k] for k in ("rtk", "rtk_path", "rtk_version")], ["wired", "/opt/bin/rtk", "9.9.9"])
        self.assertFalse({"rtk", "rtk_path", "rtk_version"} & set(local))

    def test_write_json_leaves_no_temp_file_on_failure(self):
        folder = Path(tempfile.mkdtemp(prefix="ifactory-"))
        (folder / "r.json").write_text("old\n")
        with mock.patch.object(self.mod.os, "replace", side_effect=OSError("no")):
            with self.assertRaises(OSError):
                self.mod.write_json(folder / "r.json", {})
        self.assertEqual([p.name for p in folder.iterdir()], ["r.json"])
        self.assertEqual((folder / "r.json").read_text(), "old\n")

    def test_full_install_in_isolated_mode(self):
        repo = make_repo()
        res = subprocess.run([sys.executable, "-I", "-c", STUB_VERIFY, str(INSTALLER), "install", str(repo),
                              "--answers", write_answers(ANSWERS), "--no-labels"], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(records(repo)[0]["version"], VERSION)


class AgentsSectionTest(unittest.TestCase):
    def section(self):
        return (SKILL / "template/AGENTS-factory-section.md").read_text(encoding="utf-8")

    def install(self, agents_md):
        mod, repo = load(), make_repo({"AGENTS.md": agents_md})
        install(repo, mod=mod)
        self.assertEqual((repo / "AGENTS.md").read_text(encoding="utf-8"), agents_md)
        return records(repo)[0]

    def test_altered_section_is_kept_hashed_and_listed_as_edited(self):
        altered = self.section().rstrip() + "\n\nOur own rule.\n"
        first = self.install(f"# Rules\n\n{altered}\n\n## Ours\n\ntext\n")
        self.assertEqual(first["files"][SECTION], sha(altered.encode()))
        self.assertEqual(first["edited"], [SECTION])
        second = self.install(f"# Rules\n\n{altered}\n\n## Ours\n\nother text\n")
        self.assertEqual(second["files"][SECTION], first["files"][SECTION])

    def test_shipped_section_is_kept_and_not_listed(self):
        record = self.install(f"# Rules\n\n{self.section()}\n## Ours\n\ntext\n")
        self.assertEqual(record["files"][SECTION], sha(self.section().encode()))
        self.assertEqual(record["edited"], [])

    def test_a_mention_without_the_heading_is_not_recorded(self):
        record = self.install("# Rules\n\nSee `## Software factory` elsewhere.\n")
        self.assertNotIn(SECTION, record["files"])
        self.assertEqual(record["edited"], [])

    def test_section_bounds(self):
        section = load().factory_section
        self.assertEqual(section(b"x\n## Software factory  \na\n### b\n\n\n# c\n"), b"## Software factory  \na\n### b\n")
        self.assertEqual(section(b"## Software factory\na\n## b\n## Software factory\n"), b"## Software factory\na\n")
        self.assertEqual(section(b"## Software factory\na"), b"## Software factory\na\n")
        self.assertIsNone(section(b"### Software factory\n## Software factory notes\n"))


class IsShippedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load()
        cls.known = cls.mod.load_shipped_hashes()["repo_files"]

    def test_every_file_shipped_now_is_listed(self):
        files = template_files(self.mod)
        self.assertNotIn(None, files)
        self.assertTrue(set(self.mod.shipped_files("x")) | {SECTION} <= set(files))
        for path, data in files.items():
            self.assertIn(sha(data), self.known.get(path, []), path)

    def test_filled_intake_is_shipped_and_returns_its_line(self):
        contents = []
        for line in ("One line.", "First é line.\n\nSecond  line.\r\nThird."):
            repo = make_repo()
            install(repo, mod=self.mod, project_line=line)
            contents.append((repo / INTAKE).read_bytes())
            match = self.mod.is_shipped(INTAKE, contents[-1], self.known)
            self.assertTrue(match)
            self.assertEqual(match.project_line, line)
            self.assertEqual(records(repo)[1]["project_line"], line)
            edited = contents[-1] + b"\nAn added rule.\n"
            self.assertFalse(self.mod.is_shipped(INTAKE, edited, self.known))
        self.assertNotEqual(*contents)

    def test_template_is_shipped_without_a_project_line(self):
        data = (SKILL / "template/claude-agents/intake.md").read_bytes()
        match = self.mod.is_shipped(INTAKE, data, self.known)
        self.assertTrue(match)
        self.assertIsNone(match.project_line)

    def test_altered_and_unknown_files_are_not_shipped(self):
        for path in ("factory/bin/job", ".claude/agents/builder.md", SECTION):
            data = template_files(self.mod)[path]
            self.assertTrue(self.mod.is_shipped(path, data, self.known), path)
            self.assertFalse(self.mod.is_shipped(path, data + b"x", self.known), path)
        self.assertFalse(self.mod.is_shipped("no/such/file", b"x", self.known))
        self.assertFalse(self.mod.is_shipped(INTAKE, b"x", {}))
        for data in (b"", b"\n", b"\xff\n"):
            self.assertFalse(self.mod.is_shipped(INTAKE, data, self.known))

    def test_fewest_lines_win_and_the_last_line_can_match(self):
        short, long = sha(b"a\n{{PROJECT_LINE}}\nc\nd\n"), sha(b"a\n{{PROJECT_LINE}}\nd\n")
        match = self.mod.is_shipped(INTAKE, b"a\nb\nc\nd\n", {INTAKE: [long, short]})
        self.assertEqual(match.project_line, "b")
        for end in (b"", b"\n"):
            match = self.mod.is_shipped(INTAKE, b"a\nb\nc" + end, {INTAKE: [sha(b"a\n{{PROJECT_LINE}}" + end)]})
            self.assertEqual(match.project_line, "b\nc")
        self.assertFalse(self.mod.is_shipped(INTAKE, b"a\nc\n", {INTAKE: [sha(b"a\n{{PROJECT_LINE}}\nc\n")]}))


class RefusalTest(unittest.TestCase):
    """A broken skill copy stops the install before anything is written."""

    def assert_refused(self, skill):
        repo = make_repo()
        res = subprocess.run([sys.executable, str(skill / "scripts/install_factory.py"), "install", str(repo),
                              "--answers", write_answers(ANSWERS), "--no-labels"], capture_output=True, text=True)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("install-factory: ", res.stderr)
        for rel in ("factory", ".claude", "AGENTS.md"):
            self.assertFalse((repo / rel).exists(), rel)

    def scratch(self):
        return copy_skill(Path(tempfile.mkdtemp(prefix="ifactory-skill-")) / "install-factory")

    def test_bad_version(self):
        skill = self.scratch()
        for text in ("3.0\n", "v3.0.0\n", "3.0.0-rc1\n", "03.0.0\n", "3.0.0\n\n", "3.0.0\nextra\n",
                     "3.0.0\r\n", " 3.0.0\n", "٣.0.0\n", ""):
            with self.subTest(version=text):
                (skill / "VERSION").write_bytes(text.encode())
                self.assert_refused(skill)
        (skill / "VERSION").unlink()
        self.assert_refused(skill)

    def test_version_without_a_newline_is_accepted(self):
        skill = self.scratch()
        (skill / "VERSION").write_text("10.20.0")
        self.assertEqual(load(skill).installer_version(), "10.20.0")

    def test_bad_shipped_hashes(self):
        skill = self.scratch()
        empty = {"format": 1, "repo_files": {}, "skill_files": {}}
        for value in ([], {**empty, "format": 2}, {"format": 1, "repo_files": {}}, {**empty, "repo_files": []},
                      {**empty, "repo_files": {"a": "0" * 64}}, {**empty, "skill_files": {"a": ["xyz"]}}):
            with self.subTest(value=value):
                (skill / "shipped-hashes.json").write_text(json.dumps(value))
                self.assert_refused(skill)
        (skill / "shipped-hashes.json").write_text("{")
        self.assert_refused(skill)
        (skill / "shipped-hashes.json").unlink()
        self.assert_refused(skill)


class CommitTest(unittest.TestCase):
    """source_commit() in scratch copies; the stamped archive is in installer/release/tests."""

    def checkout(self, rel="installer/install-factory"):
        repo = make_repo()
        skill = copy_skill(repo / rel)
        return repo, skill, commit_all(repo)

    def test_stamped_commit(self):
        _, skill, _ = self.checkout()
        (skill / "COMMIT").write_text("a" * 40 + "\n")
        self.assertEqual(load(skill).source_commit(), "a" * 40)
        for text in ("A" * 40 + "\n", "a" * 39 + "\n", "a" * 40 + "\n\n"):
            (skill / "COMMIT").write_text(text)
            self.assertIsNone(load(skill).source_commit(), text)

    def test_clean_checkout_gives_head_and_records_it(self):
        _, skill, head = self.checkout()
        self.assertEqual(load(skill).source_commit(), head)
        repo = make_repo()
        install(repo, skill)
        for record in records(repo):
            self.assertEqual(record["commit"], head)
        self.assertIn(head, (repo / ".claude/agent-usage.md").read_text())

    def test_missing_commit_file_still_uses_head(self):
        repo, skill, _ = self.checkout()
        (skill / "COMMIT").unlink()
        head = commit_all(repo)
        self.assertEqual(load(skill).source_commit(), head)

    def test_dirty_checkout(self):
        _, skill, _ = self.checkout()
        (skill / "SKILL.md").write_text("edited\n")
        self.assertIsNone(load(skill).source_commit())
        _, skill, _ = self.checkout()
        (skill / "untracked").write_text("x\n")
        self.assertIsNone(load(skill).source_commit())

    def test_plain_copy_outside_git(self):
        skill = copy_skill(Path(tempfile.mkdtemp(prefix="ifactory-skill-")) / "installer/install-factory")
        self.assertIsNone(load(skill).source_commit())

    def test_copy_in_an_unrelated_repo(self):
        _, skill, _ = self.checkout("dotfiles/skills/install-factory")
        self.assertIsNone(load(skill).source_commit())

    def test_ignored_copy_at_the_same_path(self):
        repo = make_repo({".gitignore": "/installer/\n"})
        skill = copy_skill(repo / "installer/install-factory")
        self.assertEqual(git(repo, "status", "--porcelain"), "")
        self.assertIsNone(load(skill).source_commit())

    def test_no_git_on_path(self):
        _, skill, _ = self.checkout()
        mod = load(skill)
        with mock.patch.dict(os.environ, {"PATH": tempfile.mkdtemp(prefix="ifactory-bin-")}):
            self.assertIsNone(mod.source_commit())


if __name__ == "__main__":
    unittest.main()
