"""Tests for `install_factory.py update`: the read-only update plan, apply and rollback.

Run: python3 -m unittest discover -q -s ~/.claude/skills/install-factory/tests
"""

import argparse
import ast
import contextlib
import fcntl
import hashlib
import importlib.util
import io
import itertools
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SKILL = Path(__file__).resolve().parents[1]
INSTALLER = SKILL / "scripts" / "install_factory.py"
OLD_COMMIT = "86f7e37"
VERSION = (SKILL / "VERSION").read_text().strip()
MAJOR, MINOR, PATCH = map(int, VERSION.split("."))
NEXT_PATCH = f"{MAJOR}.{MINOR}.{PATCH + 1}"  # releases newer than this one
NEXT_MINOR = f"{MAJOR}.{MINOR + 1}.0"
INTAKE = ".claude/agents/intake.md"
JOB = "factory/bin/job"
SECTION = "AGENTS.md#software-factory"
CONFIG = "factory/config.json"
SETTINGS = ".claude/settings.local.json"
COMMITTED = "factory/install.json"
LOCAL = ".claude/factory-install.json"
LINE = "A tiny test project."
ANSWERS = {"checks": [{"label": "smoke", "cmd": "test -f README.md", "limit": 60}], "project_line": LINE}
EXCLUDE = ".git/info/exclude"
KEYS = {"plan_id", "installed", "release", "mode", "mode_source", "changelog", "files", "config", "deny_rules",
        "gitignore", "exclude", "agents_section", "migrations", "project_line", "needs_project_line", "retained",
        "up_to_date", "blocked_by"}

OPENED = None  # a list while opened_paths() records
WRITING = None  # a list while opened_for_writing() records
WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC


def audit(event, args):
    if event != "open" or not isinstance(args[0], (str, bytes)):
        return
    if OPENED is not None:
        OPENED.append(os.fsdecode(args[0]))
    mode, flags = args[1], args[2]
    if WRITING is not None and (isinstance(mode, str) and set(mode) & set("wax+") or flags & WRITE_FLAGS):
        WRITING.append(os.fsdecode(args[0]))


sys.addaudithook(audit)


@contextlib.contextmanager
def opened_paths():
    global OPENED
    OPENED = []
    try:
        yield OPENED
    finally:
        OPENED = None


@contextlib.contextmanager
def opened_for_writing():
    global WRITING
    WRITING = []
    try:
        yield WRITING
    finally:
        WRITING = None


def load(skill=SKILL):
    """The installer module of a skill directory, loaded without leaving bytecode beside it."""
    spec = importlib.util.spec_from_file_location("install_factory", skill / "scripts" / "install_factory.py")
    mod = importlib.util.module_from_spec(spec)
    with mock.patch.object(sys, "dont_write_bytecode", True):
        spec.loader.exec_module(mod)
    return mod


MOD = load()


def git(repo, *args):
    # No auto-maintenance: `git commit` would start a detached `git maintenance run --auto`
    # that can write under .git while a test compares snapshots of it.
    return subprocess.run(["git", "-c", "maintenance.auto=false", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def scratch():
    return Path(os.path.realpath(tempfile.mkdtemp(prefix="ifactory-")))


def make_repo(files=None):
    repo = scratch()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    for rel, text in {"README.md": "hi\n", **(files or {})}.items():
        write(repo, rel, text)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "commit")
    return repo


def write(repo, rel, text):
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))


def copy_skill(dst):
    shutil.copytree(SKILL, dst, ignore=shutil.ignore_patterns("__pycache__"))
    (dst / "COMMIT").write_text("$Format:%H$\n")
    return dst


def install(repo, mod=MOD, **answers):
    """Install in this process, without the slow verify step. rtk is never detected."""
    path = scratch() / "answers.json"
    path.write_text(json.dumps({**ANSWERS, **answers}))
    args = argparse.Namespace(repo=str(repo), answers=str(path), force=False, no_labels=True)
    with mock.patch.object(mod, "verify", lambda repo: {"policy tests": "ok"}), \
            mock.patch.object(mod, "detect_rtk", lambda: None, create=True), \
            contextlib.redirect_stdout(io.StringIO()):
        mod.cmd_install(args)
    return repo


def installed_repo(files=None, **answers):
    return install(make_repo(files), **answers)


def make_plan(repo, mod=MOD):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        mod.main(["update", str(repo)])
    plan = json.loads(out.getvalue())
    assert set(plan) == KEYS, plan
    assert (plan["plan_id"] is None) == bool(plan["blocked_by"]), plan
    return plan


def newer(version=NEXT_MINOR, files=None, code=(), list_templates=True):
    """A newer release: a copy of the skill with template files replaced (None deletes) and code edits,
    whose shipped-hashes.json lists its templates as a real release's does."""
    skill = copy_skill(scratch() / "install-factory")
    (skill / "VERSION").write_text(version + "\n")
    for rel, data in (files or {}).items():
        if data is None:
            (skill / "template" / rel).unlink()
        else:
            write(skill / "template", rel, data)
    script = skill / "scripts/install_factory.py"
    text = script.read_text()
    for old, new in code:
        assert old in text, old
        text = text.replace(old, new)
    script.write_text(text)
    mod = load(skill)
    if list_templates:
        known = json.loads((skill / "shipped-hashes.json").read_text())
        for src in mod.TEMPLATE.rglob("*"):
            path = mod.installed_path(src.relative_to(mod.TEMPLATE).as_posix()) if src.is_file() else None
            if path:
                data = src.read_bytes()
                data = mod.factory_section(data) if path == SECTION else data
                known["repo_files"].setdefault(path, []).append(mod.sha256(data))
        (skill / "shipped-hashes.json").write_text(json.dumps(known))
    return mod


def template(rel):
    return (SKILL / "template" / rel).read_bytes()


def classes(plan):
    return {f["path"]: f["class"] for f in plan["files"]}


def entry(plan, path):
    return next(f for f in plan["files"] if f["path"] == path)


def blocked(plan):
    return [(b["code"], b["path"]) for b in plan["blocked_by"]]


def edit_json(repo, rel, **values):
    data = json.loads((repo / rel).read_text())
    data.update(values)
    (repo / rel).write_text(json.dumps(data))
    return data


def snapshot(*roots):
    """path -> (mode, mtime_ns, SHA-256 of a regular file) of everything under the roots."""
    found = {}
    for root in roots:
        for folder, dirs, names in os.walk(root):
            for path in [folder, *(os.path.join(folder, name) for name in names + dirs)]:
                st = os.lstat(path)
                data = Path(path).read_bytes() if stat.S_ISREG(st.st_mode) else b""
                found[path] = (st.st_mode, st.st_mtime_ns, hashlib.sha256(data).hexdigest())
    return found


def run_update(repo, skill=SKILL, *extra, python=sys.executable):
    return subprocess.run([python, "-I", str(skill / "scripts/install_factory.py"), "update", str(repo), *extra],
                          capture_output=True, text=True, timeout=60)


class OldInstallTest(unittest.TestCase):
    def test_first_release_install_has_no_edited_file(self):
        tar = subprocess.run(["git", "-c", "tar.umask=0022", "archive", OLD_COMMIT, "installer/install-factory"],
                             cwd=SKILL.parents[1], capture_output=True)
        if tar.returncode != 0:
            if os.environ.get("FACTORY_REQUIRE_HISTORY") == "1":
                self.fail(f"commit {OLD_COMMIT} is not in this checkout")
            self.skipTest(f"commit {OLD_COMMIT} is not in this checkout")
        folder = scratch()
        with tarfile.open(fileobj=io.BytesIO(tar.stdout)) as archive:
            archive.extractall(folder)
        repo = install(make_repo(), load(folder / "installer/install-factory"))
        plan = make_plan(repo)
        self.assertEqual(plan["blocked_by"], [])
        found = classes(plan)
        self.assertNotIn("edited", found.values())
        new = {path for path, cls in found.items() if cls == "new"}
        self.assertEqual(new, {path for path in MOD.shipped_files("x") if not (repo / path).exists()})
        self.assertTrue({"factory/bin/job-diff", ".claude/skills/catchup/SKILL.md"} <= new)
        self.assertEqual((found[JOB], found["factory/dashboard.html"]), ("replace", "replace"))
        nothing = {"version": None, "commit": None}
        self.assertEqual(plan["installed"], {"committed": nothing, "local": nothing})
        self.assertEqual(plan["agents_section"]["class"], "replace")
        self.assertEqual(plan["project_line"], {"line": LINE, "source": "installed"})


class ClassesTest(unittest.TestCase):
    def test_fresh_install_is_all_same(self):
        plan = make_plan(installed_repo())
        self.assertEqual(set(classes(plan).values()), {"same"})
        self.assertEqual(list(classes(plan)), sorted(MOD.shipped_files("x")))
        self.assertEqual(plan["blocked_by"], [])
        self.assertRegex(plan["plan_id"], r"\A[0-9a-f]{64}\Z")
        self.assertEqual(plan["installed"]["committed"]["version"], VERSION)
        self.assertEqual(plan["release"]["version"], VERSION)
        self.assertEqual((plan["retained"], plan["migrations"]), ([], []))
        self.assertTrue(all("diff" not in f for f in plan["files"]))

    def test_same_version_still_compares_by_content(self):
        repo = installed_repo()
        mod = newer(VERSION, {"factory/bin/job": template("factory/bin/job") + b"# more\n"})
        self.assertEqual(classes(make_plan(repo, mod))[JOB], "replace")

    def test_new(self):
        repo = installed_repo()
        mod = newer(files={"factory/tests/test_later.py": b"pass\n"})
        plan = make_plan(repo, mod)
        self.assertEqual(entry(plan, "factory/tests/test_later.py")["class"], "new")
        self.assertEqual([p for p, c in classes(plan).items() if c != "same"], ["factory/tests/test_later.py"])

    def test_replace(self):
        mod = newer(files={"factory/bin/job": b"#!/usr/bin/env python3\n"})
        item = entry(make_plan(installed_repo(), mod), JOB)
        self.assertEqual(item["class"], "replace")
        self.assertNotIn("diff", item)

    def test_replace_when_only_the_mode_differs(self):
        repo = installed_repo()
        (repo / JOB).chmod(0o644)
        self.assertEqual(entry(make_plan(repo), JOB)["class"], "replace")

    def test_edited(self):
        repo = installed_repo()
        write(repo, JOB, template("factory/bin/job") + b"# ours")
        item = entry(make_plan(repo, newer(files={"factory/bin/job": b"new\n"})), JOB)
        self.assertEqual((item["class"], item["reason"]), ("edited", "edited since install"))
        self.assertIn("\n-# ours\n\\ No newline at end of file\n", item["diff"])
        self.assertIn("\n+new\n", item["diff"])
        (repo / COMMITTED).unlink()
        self.assertEqual(entry(make_plan(repo), JOB)["reason"], "not shipped content")

    def test_removed_and_retained(self):
        gone = {"files": {"factory/tests/test_notify.py": None, "factory/bin/rtk-hook": None},
                "code": [(', "rtk-hook"]', "]")]}
        repo = installed_repo()
        mod = newer(**gone)
        plan = make_plan(repo, mod)
        self.assertEqual(entry(plan, "factory/tests/test_notify.py")["class"], "removed")
        self.assertEqual(entry(plan, "factory/bin/rtk-hook")["class"], "removed")
        self.assertEqual(plan["retained"], [])
        write(repo, "factory/tests/test_notify.py", "ours\n")
        write(repo, "factory/bin/rtk-hook", b"x" * (MOD.MAX_FILE + 1))
        plan = make_plan(repo, mod)
        self.assertEqual(plan["retained"], ["factory/bin/rtk-hook", "factory/tests/test_notify.py"])
        self.assertFalse(set(plan["retained"]) & set(classes(plan)))
        (repo / "factory/tests/test_notify.py").unlink()
        plan = make_plan(repo, mod)
        self.assertEqual(plan["retained"], ["factory/bin/rtk-hook"])
        self.assertNotIn("factory/tests/test_notify.py", classes(plan))

    def test_locally_deleted(self):
        repo = installed_repo()
        for path in (JOB, ".claude/agents/builder.md"):
            (repo / path).unlink()
            item = entry(make_plan(repo), path)
            self.assertEqual((item["class"], item["reason"]), ("edited", "deleted locally"))
            self.assertIn("@@ -0,0 +1,", item["diff"])

    def test_user_file_at_a_newly_shipped_path(self):
        repo = installed_repo()
        write(repo, "factory/tests/test_later.py", "ours\n")
        item = entry(make_plan(repo, newer(files={"factory/tests/test_later.py": b"pass\n"})),
                     "factory/tests/test_later.py")
        self.assertEqual((item["class"], item["reason"]), ("edited", "not shipped content"))
        self.assertIn("-ours\n+pass\n", item["diff"])

    def test_large_file_is_edited_without_a_diff(self):
        repo = installed_repo()
        big = b"x\n" * (MOD.MAX_FILE // 2)
        write(repo, JOB, big)
        self.assertIsNotNone(entry(make_plan(repo), JOB)["diff"])
        write(repo, JOB, big + b"x")
        with mock.patch.object(MOD, "is_shipped", wraps=MOD.is_shipped) as is_shipped:
            item = entry(make_plan(repo), JOB)
        self.assertEqual((item["class"], item["diff"]), ("edited", None))
        self.assertNotIn(JOB, [call.args[0] for call in is_shipped.call_args_list])

    def test_long_diff_is_one_hunk(self):
        repo = installed_repo()
        write(repo, JOB, b"\n" * 500_000)
        start = time.monotonic()
        diff = entry(make_plan(repo), JOB)["diff"]
        self.assertLess(time.monotonic() - start, 5)
        self.assertEqual(diff.count("\n@@ "), 1)
        self.assertEqual(diff.count("\n-\n"), 250_000)  # overlapping matches count once
        self.assertTrue(diff.endswith("+" + template("factory/bin/job").decode().split("\n")[-2] + "\n"))

    def test_no_claude_directory(self):
        repo = installed_repo()
        shutil.rmtree(repo / ".claude")
        plan = make_plan(repo)
        self.assertEqual({c for p, c in classes(plan).items() if p.startswith(".claude/")}, {"new"})
        self.assertEqual({c for p, c in classes(plan).items() if p.startswith("factory/")}, {"same"})
        self.assertTrue(plan["needs_project_line"])
        self.assertEqual(plan["installed"]["local"], {"version": None, "commit": None})
        self.assertEqual(plan["deny_rules"], MOD.DENY_RULES)
        self.assertEqual(plan["blocked_by"], [])


class ConfigTest(unittest.TestCase):
    def test_fresh_install_lists_nothing(self):
        plan = make_plan(installed_repo())
        self.assertEqual(plan["config"], {"add": {}, "add_prices": {}, "add_protected_paths": []})
        self.assertEqual((plan["deny_rules"], plan["gitignore"], plan["exclude"]), ([], [], []))

    def test_only_missing_defaults_are_listed(self):
        repo = installed_repo()
        config = json.loads((repo / CONFIG).read_text())
        config.update(concurrency=9, ours={"a": 1})
        config["routing"]["low"]["code"] = "haiku"
        del config["auto_merge"]["deny_surfaces"], config["ports"]
        price = config["prices_usd_per_mtok"].pop("claude-opus-5-5")
        config["prices_usd_per_mtok"]["ours"] = {}
        config["protected_paths"] = ["ours/*"] + [p for p in config["protected_paths"] if p != ".rtk/**"]
        (repo / CONFIG).write_text(json.dumps(config))
        plan = make_plan(repo)
        self.assertEqual(plan["config"], {"add": {"ports": {"base": 5100, "step": 10}},
                                          "add_prices": {"claude-opus-5-5": price},
                                          "add_protected_paths": [".rtk/**"]})
        self.assertEqual(plan["blocked_by"], [])

    def test_missing_sections_are_added_whole(self):
        repo = installed_repo()
        (repo / CONFIG).write_text("{}")
        plan = make_plan(repo)
        self.assertEqual(plan["config"], {"add": MOD.default_config({}, "main"), "add_prices": {},
                                          "add_protected_paths": []})

    def test_missing_deny_rules_and_gitignore_lines(self):
        repo = installed_repo()
        settings = json.loads((repo / SETTINGS).read_text())
        settings["permissions"]["deny"] = ["Bash(ours)"] + settings["permissions"]["deny"][2:]
        (repo / SETTINGS).write_text(json.dumps(settings))
        (repo / ".gitignore").write_text("ours\n.claude\n  /.worktrees/ \n")
        plan = make_plan(repo)
        self.assertEqual(plan["deny_rules"], MOD.DENY_RULES[:2])
        self.assertEqual(plan["gitignore"], ["CLAUDE.md", "/factory/jobs/"])
        (repo / ".gitignore").unlink()
        (repo / SETTINGS).unlink()
        plan = make_plan(repo)
        self.assertEqual((plan["deny_rules"], plan["gitignore"]), (MOD.DENY_RULES, MOD.GITIGNORE_LINES))
        self.assertEqual(plan["blocked_by"], [])

    def test_rtk_rules_follow_the_committed_record(self):
        repo = installed_repo()
        for rtk, rules in (("wired", MOD.RTK_DENY_RULES), ("already-global", MOD.RTK_DENY_RULES),
                           ("declined", []), ("absent", []), (["wired"], [])):
            edit_json(repo, COMMITTED, rtk=rtk)
            self.assertEqual(make_plan(repo)["deny_rules"], rules, rtk)
            (repo / COMMITTED).write_text(json.dumps({"source": "x", "rtk": rtk}))
            self.assertEqual(make_plan(repo)["deny_rules"], rules, rtk)
            install_record = {"format": 1, "version": "3.0.0", "commit": None, "files": {}, "edited": []}
            (repo / COMMITTED).write_text(json.dumps(install_record))
        edit_json(repo, LOCAL, rtk="wired")
        self.assertEqual(make_plan(repo)["deny_rules"], [])


class PlanIdTest(unittest.TestCase):
    def test_same_tree_gives_the_same_id(self):
        repo = installed_repo()
        first = make_plan(repo)["plan_id"]
        self.assertEqual(make_plan(repo)["plan_id"], first)
        write(repo, "src/app.py", "x\n")
        write(repo, ".claude/agent-usage.md", "more\n")
        self.assertEqual(make_plan(repo)["plan_id"], first)

    def test_every_file_an_update_could_touch_changes_it(self):
        repo = installed_repo()
        mod = newer(files={"factory/tests/test_notify.py": None})
        first = make_plan(repo, mod)["plan_id"]
        for path in (JOB, "factory/tests/test_notify.py", ".claude/skills/factory/SKILL.md", INTAKE, "AGENTS.md",
                     ".gitignore", EXCLUDE, CONFIG, SETTINGS, COMMITTED, LOCAL):
            with self.subTest(path=path):
                file = repo / path
                data, mode = file.read_bytes(), stat.S_IMODE(file.stat().st_mode)
                file.write_bytes(data + b"\n")
                self.assertNotEqual(make_plan(repo, mod)["plan_id"], first)
                file.write_bytes(data)
                file.chmod(mode ^ 0o001)
                self.assertNotEqual(make_plan(repo, mod)["plan_id"], first)
                file.chmod(mode)
                self.assertEqual(make_plan(repo, mod)["plan_id"], first)
                file.unlink()
                self.assertNotEqual(make_plan(repo, mod)["plan_id"], first)
                file.write_bytes(data)
                file.chmod(mode)
        self.assertEqual(make_plan(repo, mod)["plan_id"], first)

    def test_the_release_changes_it(self):
        repo = installed_repo()
        ids = [make_plan(repo, mod)["plan_id"] for mod in (
            MOD, newer(NEXT_PATCH, list_templates=False),
            newer(VERSION, code=[("# Job stages", "# The job stages")], list_templates=False),
            newer(VERSION, {"factory/bin/job": b"x\n"}, list_templates=False), newer(VERSION),
            newer(VERSION, {"AGENTS-factory-section.md": template("AGENTS-factory-section.md") + b"x\n"},
                  list_templates=False))]
        self.assertEqual(len(set(ids)), len(ids))
        self.assertEqual(make_plan(repo, newer(VERSION, list_templates=False))["plan_id"], ids[0])


def drop_mode(repo):
    data = json.loads((repo / COMMITTED).read_text())
    del data["mode"]
    (repo / COMMITTED).write_text(json.dumps(data, indent=2) + "\n")


def mode(plan):
    return plan["mode"], plan["mode_source"]


class ModeTest(unittest.TestCase):
    def test_from_the_record(self):
        repo = installed_repo(local_only=True)
        self.assertEqual(mode(make_plan(repo)), ("local-only", "record"))
        edit_json(repo, COMMITTED, mode="committed")  # untracked and excluded, but the record decides
        self.assertEqual(mode(make_plan(repo)), ("committed", "record"))
        self.assertEqual(mode(make_plan(installed_repo())), ("committed", "record"))

    def test_detected_without_a_recorded_mode(self):
        repo = installed_repo(local_only=True)
        drop_mode(repo)
        self.assertEqual(mode(make_plan(repo)), ("local-only", "detected"))
        exclude = (repo / EXCLUDE).read_text()
        for line in ("/factory", "factory/", "  factory  "):
            with self.subTest(line=line):
                (repo / EXCLUDE).write_text(exclude.replace("/factory/\n", line + "\n"))
                self.assertEqual(mode(make_plan(repo)), ("local-only", "detected"))
        for line in ("/factory/*", "#/factory/", "/factory/jobs/"):
            with self.subTest(line=line):
                (repo / EXCLUDE).write_text(exclude.replace("/factory/\n", line + "\n"))
                self.assertEqual(mode(make_plan(repo)), ("committed", "detected"))
        (repo / EXCLUDE).write_text(exclude)
        git(repo, "add", "-f", CONFIG)
        self.assertEqual(mode(make_plan(repo)), ("committed", "detected"))

    def test_untracked_but_not_excluded_is_committed(self):
        repo = installed_repo()
        drop_mode(repo)
        self.assertEqual(mode(make_plan(repo)), ("committed", "detected"))
        (repo / EXCLUDE).unlink()
        self.assertEqual(mode(make_plan(repo)), ("committed", "detected"))

    def test_ignore_lines_follow_the_mode(self):
        repo = installed_repo(local_only=True)
        exclude = (repo / EXCLUDE).read_text()
        (repo / EXCLUDE).write_text(exclude.replace("/AGENTS.md\n", "").replace("CLAUDE.md\n", ""))
        plan = make_plan(repo)
        self.assertEqual((plan["exclude"], plan["gitignore"]), (["CLAUDE.md", "/AGENTS.md"], []))
        (repo / EXCLUDE).unlink()
        self.assertEqual(make_plan(repo)["exclude"], MOD.GITIGNORE_LINES + ["/factory/", "/AGENTS.md"])
        repo = installed_repo()
        (repo / ".gitignore").write_text(".claude\n")
        (repo / EXCLUDE).write_text("")
        plan = make_plan(repo)
        self.assertEqual((plan["exclude"], plan["gitignore"]), ([], MOD.GITIGNORE_LINES[1:]))

    def test_the_mode_changes_the_plan_id(self):
        repo = installed_repo(local_only=True)
        drop_mode(repo)
        first = make_plan(repo)["plan_id"]
        git(repo, "add", "-f", CONFIG)
        plan = make_plan(repo)
        self.assertEqual(mode(plan), ("committed", "detected"))
        self.assertNotEqual(plan["plan_id"], first)

    def test_a_git_file_blocks_only_local_only(self):
        for kind in ("file", "symlink"):
            with self.subTest(kind=kind):
                repo, outside = installed_repo(), scratch() / "repo.git"
                if kind == "file":
                    git(repo, "init", "-q", f"--separate-git-dir={outside}")
                else:
                    os.rename(repo / ".git", outside)
                    os.symlink(outside, repo / ".git")
                with opened_paths() as opened:
                    plan = make_plan(repo)
                self.assertEqual((blocked(plan), mode(plan)), ([], ("committed", "record")))
                self.assertFalse([p for p in opened if p.endswith("/info/exclude")])
                drop_mode(repo)
                self.assertEqual((blocked(make_plan(repo)), mode(make_plan(repo))), ([], ("committed", "detected")))
                edit_json(repo, COMMITTED, mode="local-only")
                plan = make_plan(repo)
                self.assertEqual((blocked(plan), mode(plan)), ([("bad-path", ".git")], ("local-only", "record")))

    def test_a_blocked_repo_has_no_mode(self):
        self.assertEqual(mode(make_plan(make_repo())), (None, None))


class JobsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.repo = installed_repo()

    def plan(self, job):
        write(self.repo, "factory/jobs/1-a/job.json", job)
        return make_plan(self.repo)

    def test_stages(self):
        path = "factory/jobs/1-a/job.json"
        for stage in ("intake", "spec", "build", "gate", "review", "approve", "merging"):
            self.assertEqual(blocked(self.plan(json.dumps({"stage": stage}))), [("job-running", path)], stage)
        for job in ('{"stage": "new"}', "{}", '{"stage": ["build"]}', '{"stage": null}', "{", "[]", "", b"\xff",
                    "[" * 100_000, '{"stage": "merged", "n": ' + "9" * 10_000 + "}x"):
            self.assertEqual(blocked(self.plan(job)), [("bad-job", path)], job[:40])
        for stage in ("needs-info", "needs-human", "spec-review", "failed", "merged", "rejected"):
            self.assertEqual(blocked(self.plan(json.dumps({"stage": stage}))), [], stage)

    def test_unreadable_job(self):
        self.plan('{"stage": "merged"}')
        path = self.repo / "factory/jobs/1-a/job.json"
        path.chmod(0)
        self.assertEqual(blocked(make_plan(self.repo)), [("bad-job", "factory/jobs/1-a/job.json")])
        path.chmod(0o644)

    def test_entries_without_a_job_are_ignored_and_several_are_all_listed(self):
        repo = installed_repo()
        write(repo, "factory/jobs/.DS_Store", "x")
        write(repo, "factory/jobs/empty/spec.md", "x")
        self.assertEqual(blocked(make_plan(repo)), [])
        for name in ("2-b", "1-a"):
            write(repo, f"factory/jobs/{name}/job.json", '{"stage": "build"}')
        write(repo, SETTINGS, "{")
        self.assertEqual(blocked(make_plan(repo)), [("job-running", "factory/jobs/1-a/job.json"),
                                                    ("job-running", "factory/jobs/2-b/job.json"),
                                                    ("bad-json", SETTINGS)])

    def test_no_lock_is_taken_and_the_installed_job_is_never_run(self):
        repo, marker = installed_repo(), scratch() / "marker"
        write(repo, JOB, f"#!/bin/sh\ntouch '{marker}'\n")
        (repo / JOB).chmod(0o755)
        write(repo, "factory/jobs/1-a/job.json", '{"stage": "merged"}')
        write(repo, "factory/jobs/1-a/.lock", "")
        with open(repo / "factory/jobs/1-a/.lock") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            start = time.monotonic()
            res = run_update(repo)
            self.assertLess(time.monotonic() - start, 10)
        self.assertEqual(blocked(json.loads(res.stdout)), [])
        self.assertFalse(marker.exists())
        with opened_paths() as opened:
            make_plan(repo)
        self.assertFalse([p for p in opened if p.endswith(".lock")])

    def test_stage_constants_match_the_job_script(self):
        values = {}
        for node in ast.parse(template("factory/bin/job")).body:
            if isinstance(node, ast.Assign) and node.targets[0].id in ("TRANSITIONS", "TERMINAL", "WAITING"):
                values[node.targets[0].id] = ast.literal_eval(node.value)
        stages = set(values["TRANSITIONS"]).union(*values["TRANSITIONS"].values()) | values["TERMINAL"]
        # failed keeps its worktree, so bin/job doesn't count it as TERMINAL, but nothing runs in it.
        self.assertIn("failed", stages)
        self.assertEqual(MOD.TERMINAL_STAGES, values["TERMINAL"] | {"failed"})
        self.assertEqual(MOD.WAITING_STAGES, values["WAITING"])
        self.assertEqual(MOD.RUNNING_STAGES, stages - MOD.TERMINAL_STAGES - values["WAITING"])


class ReadOnlyTest(unittest.TestCase):
    def assert_unchanged(self, repo, skill=SKILL, is_blocked=False):
        before = snapshot(repo, skill)
        res = run_update(repo, skill)
        self.assertEqual(snapshot(repo, skill), before)
        self.assertEqual((res.returncode, res.stderr), (0, ""))
        plan = json.loads(res.stdout)
        self.assertEqual(bool(plan["blocked_by"]), is_blocked, plan["blocked_by"])
        return plan

    def test_nothing_is_written(self):
        repo = installed_repo()
        skill = copy_skill(scratch() / "install-factory")
        self.assert_unchanged(repo, skill)
        write(repo, "factory/jobs/1-a/job.json", '{"stage": "build"}')
        self.assert_unchanged(repo, skill, is_blocked=True)
        self.assert_unchanged(make_repo(), skill, is_blocked=True)

    def stale(self, repo, skill):
        """Make the git index stale, so that a plain `git status` would rewrite it."""
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "commit")
        for path in (skill / "template").rglob("*.md"):
            os.utime(path, (1, 1))
        return repo, skill

    def test_release_in_a_checkout_with_a_stale_index(self):
        checkout = make_repo()
        repo = installed_repo()
        _, skill = self.stale(checkout, copy_skill(checkout / "installer/install-factory"))
        before = snapshot(checkout)
        plan = self.assert_unchanged(repo, skill)
        self.assertEqual(plan["release"]["commit"], git(checkout, "rev-parse", "HEAD"))
        self.assertEqual(snapshot(checkout), before)
        git(checkout, "status")
        self.assertNotEqual(snapshot(checkout), before, "the index was not stale")

    def test_release_inside_the_target_repo(self):
        repo = installed_repo()
        marker, hook = scratch() / "marker", repo / "hook.sh"
        hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
        hook.chmod(0o755)
        self.stale(repo, copy_skill(repo / "installer/install-factory"))
        git(repo, "config", "core.fsmonitor", str(hook))
        plan = self.assert_unchanged(repo, repo / "installer/install-factory")
        self.assertEqual(plan["release"]["commit"], git(repo, "rev-parse", "HEAD"))
        self.assertFalse(marker.exists())

    def test_untrusted_text_is_ascii_escaped(self):
        repo = installed_repo()
        write(repo, JOB, "\x1b[2J ‮ é\n".encode() + b"\xff\n")
        out = run_update(repo).stdout
        self.assertTrue(out.isascii())
        self.assertNotIn("\x1b", out)

    @unittest.skipUnless(os.access("/usr/bin/python3", os.X_OK), "no /usr/bin/python3")
    def test_system_python_in_isolated_mode(self):
        res = run_update(installed_repo(), python="/usr/bin/python3")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(set(json.loads(res.stdout)), KEYS)

    def test_apply_and_rollback_from_the_command_line(self):
        repo = installed_repo()
        before = snapshot(repo)
        res = run_update(repo, SKILL, "--apply", "x", "--rollback")
        self.assertEqual((res.returncode, res.stdout), (2, ""))
        self.assertIn("not allowed with", res.stderr)
        res = run_update(repo, SKILL, "--apply", str(scratch() / "missing.json"))
        self.assertEqual((res.returncode, res.stdout), (2, ""))
        res = run_update(repo, SKILL, "--rollback")
        self.assertEqual((res.returncode, res.stdout, res.stderr), (0, "nothing to roll back\n", ""))
        self.assertEqual(snapshot(repo), before)


class PathsTest(unittest.TestCase):
    def link(self, rel):
        """Move rel of a fresh install outside the repo and leave a symlink to it."""
        repo, outside = installed_repo(), scratch() / "target"
        write(repo, "factory/jobs/1-a/job.json", '{"stage": "merged"}')
        (repo / ".claude/factory-backups").mkdir()
        os.rename(repo / rel, outside)
        os.symlink(outside, repo / rel)
        return repo, outside

    def test_symlinks_are_named_once_and_never_followed(self):
        for rel in ("factory", "factory/bin", ".claude", ".claude/agents", JOB, "AGENTS.md", ".gitignore",
                    "factory/jobs", "factory/jobs/1-a", "factory/jobs/1-a/job.json", ".claude/factory-backups",
                    ".claude/agent-usage.md", CONFIG, SETTINGS, COMMITTED, LOCAL, ".git/info", EXCLUDE):
            with self.subTest(path=rel):
                repo, outside = self.link(rel)
                before = snapshot(outside, repo)
                with opened_paths() as opened:
                    plan = make_plan(repo)
                self.assertEqual(blocked(plan), [("bad-path", rel)])
                self.assertFalse([p for p in opened if p.startswith((str(outside), f"{repo / rel}/"))
                                  or p == str(repo / rel)])
                self.assertFalse([p for p in classes(plan) if p == rel or p.startswith(rel + "/")])
                self.assertEqual(snapshot(outside, repo), before)

    def test_dangling_link_and_other_types(self):
        repo = installed_repo()
        (repo / JOB).unlink()
        os.symlink("nowhere", repo / JOB)
        (repo / "factory/bin/gate").unlink()
        os.mkfifo(repo / "factory/bin/gate")
        (repo / "factory/dashboard.html").unlink()
        (repo / "factory/dashboard.html").mkdir()
        write(repo, ".claude/factory-backups", "x")
        plan = json.loads(run_update(repo).stdout)
        self.assertEqual(sorted(blocked(plan)), [("bad-path", path) for path in sorted(
            [JOB, "factory/bin/gate", "factory/dashboard.html", ".claude/factory-backups"])])
        repo = installed_repo()
        os.rename(repo / "factory/bin", repo / "bin")
        write(repo, "factory/bin", "x")
        self.assertEqual(blocked(make_plan(repo)), [("bad-path", "factory/bin")])

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_unreadable(self):
        repo = installed_repo()
        for rel, mode in ((JOB, 0), ("factory/bin", 0o600), ("factory/jobs", 0), (".claude/agent-usage.md", 0)):
            (repo / "factory/jobs").mkdir(exist_ok=True)
            old = stat.S_IMODE((repo / rel).stat().st_mode)
            (repo / rel).chmod(mode)
            self.assertEqual(blocked(make_plan(repo)), [("bad-path", rel)])
            (repo / rel).chmod(old)
        (repo / SETTINGS).chmod(0)
        self.assertEqual(blocked(make_plan(repo)), [("bad-json", SETTINGS)])

    def test_not_a_factory_checkout(self):
        repo = installed_repo()
        plain = scratch()
        for path in (repo / "factory", plain, plain / "missing", repo / "README.md"):
            self.assertEqual(blocked(make_plan(path)), [("not-git-root", None)], path)
        self.assertEqual(blocked(make_plan(make_repo())), [("no-factory", "factory")])
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "factory")
        tree = scratch() / "tree"
        git(repo, "worktree", "add", "-q", str(tree))
        with opened_paths() as opened:
            plan = make_plan(tree)
        self.assertEqual(blocked(plan), [("linked-worktree", None)])
        self.assertEqual((plan["files"], plan["config"], plan["agents_section"]), ([], None, None))
        self.assertFalse([p for p in opened if p.startswith(str(tree))])
        self.assertEqual(blocked(make_plan(repo)), [])


class RecordsTest(unittest.TestCase):
    def test_matching_recorded_hash_does_not_make_a_file_unedited(self):
        repo = installed_repo()
        for record, path in ((COMMITTED, JOB), (LOCAL, ".claude/agents/builder.md")):
            write(repo, path, "altered\n")
            files = json.loads((repo / record).read_text())["files"]
            files[path] = MOD.sha256(b"altered\n")
            edit_json(repo, record, files=files)
            item = entry(make_plan(repo), path)
            self.assertEqual((item["class"], item["reason"]), ("edited", "not shipped content"))

    def test_extra_recorded_paths_are_never_read(self):
        repo = installed_repo({"src/app.py": "secret\n"})
        (repo.parent / "x").touch()
        for record in (COMMITTED, LOCAL):
            files = json.loads((repo / record).read_text())["files"]
            edit_json(repo, record, files={**files, "src/app.py": "0" * 64, "../../x": "0" * 64},
                      edited=["src/app.py", "../../x"])
        with opened_paths() as opened:
            plan = make_plan(repo)
        self.assertTrue([p for p in opened if p == str(repo / JOB)], "the audit hook saw nothing")
        self.assertFalse([p for p in opened if p.endswith(("app.py", "/x"))])
        self.assertNotIn("app.py", json.dumps(plan))
        self.assertNotIn("../x", json.dumps(plan))
        self.assertEqual(set(classes(plan).values()), {"same"})

    def test_versions(self):
        for record, side in ((COMMITTED, "committed"), (LOCAL, "local")):
            repo = installed_repo()
            for version in ("999.0.0", NEXT_PATCH, "3.10.0", "9" * 5000 + ".0.0"):
                edit_json(repo, record, version=version)
                plan = make_plan(repo)
                self.assertEqual(blocked(plan), [("newer-version", record)], version)
                self.assertEqual(plan["installed"][side]["version"], version)
            for version in ("x", "3.0", "3.0.0\n", "03.0.0", "v3.0.0", "٣.0.0", "\ud800", "", 3, None):
                edit_json(repo, record, version=version)
                plan = make_plan(repo)
                self.assertEqual(blocked(plan), [("bad-version", record)], version)
                self.assertIsNone(plan["installed"][side]["version"])
            edit_json(repo, record, version="2.99.0", commit="a" * 40)
            plan = make_plan(repo)
            self.assertEqual(blocked(plan), [])
            self.assertEqual(plan["installed"][side], {"version": "2.99.0", "commit": "a" * 40})

    def test_versions_compare_numerically(self):
        repo = installed_repo()
        for record in (COMMITTED, LOCAL):
            edit_json(repo, record, version="3.9.0")
        self.assertEqual(blocked(make_plan(repo, newer("3.10.0"))), [])
        self.assertEqual(blocked(make_plan(repo, newer("3.8.0"))),
                         [("newer-version", COMMITTED), ("newer-version", LOCAL)])

    def test_bad_json(self):
        bad = ["{", "[]", "null", "[" * 200_000, '{"a":' * 200_000, b"\xff", "", '{"n": ' + "9" * 5000 + "}x"]
        cases = {
            CONFIG: ['{"prices_usd_per_mtok": []}', '{"prices_usd_per_mtok": null}', '{"protected_paths": {}}',
                     '{"protected_paths": [1]}'],
            SETTINGS: ['{"permissions": []}', '{"permissions": {"deny": "x"}}', '{"permissions": {"deny": null}}'],
            COMMITTED: [], LOCAL: [],
        }
        for values in ({"format": 2}, {"format": True}, {"format": None}, {"files": []}, {"files": {"a": 1}},
                       {"edited": {}}, {"edited": [1]}, {"project_line": 1}, {"commit": "abc"}, {"commit": "A" * 40},
                       {"migrations": {}}, {"migrations": [True]}, {"migrations": ["1"]}, {"mode": "local"},
                       {"mode": None}, {"mode": ["committed"]}):
            for path in (COMMITTED, LOCAL):
                cases[path].append(json.dumps({"format": 1, "version": "3.0.0", "commit": None, **values}))
        cases[COMMITTED].append('{"version": "3.0.0"}')
        cases[LOCAL].append('{"format": 1.0, "version": "3.0.0"}')
        repo = installed_repo()
        for path, contents in cases.items():
            good = (repo / path).read_bytes()
            for content in bad + contents:
                with self.subTest(path=path, content=content[:60]):
                    write(repo, path, content)
                    plan = make_plan(repo)
                    self.assertEqual(blocked(plan), [("bad-json", path)])
                    if path == CONFIG:
                        self.assertIsNone(plan["config"])
            write(repo, path, good)
        (repo / CONFIG).unlink()
        self.assertEqual(blocked(make_plan(repo)), [("bad-json", CONFIG)])

    def test_missing_and_legacy_records(self):
        repo = installed_repo()
        nothing = {"version": None, "commit": None}
        (repo / LOCAL).unlink()
        (repo / COMMITTED).write_text(json.dumps({"source": "x", "installer": "2.0", "installed_at": "2026-11-25"}))
        plan = make_plan(repo)
        self.assertEqual(blocked(plan), [])
        self.assertEqual(plan["installed"], {"committed": nothing, "local": nothing})


class AgentsSectionTest(unittest.TestCase):
    def section(self, text):
        repo = installed_repo()
        if text is None:
            (repo / "AGENTS.md").unlink()
        else:
            write(repo, "AGENTS.md", text)
        self.plan = make_plan(repo, newer(files={
            "AGENTS-factory-section.md": template("AGENTS-factory-section.md") + b"\nNewer.\n"}))
        return self.plan["agents_section"]

    def test_classes(self):
        old = template("AGENTS-factory-section.md").decode().rstrip() + "\n"
        new = old + "\nNewer.\n"
        for before, after in (("", ""), ("# Rules\n\nBe kind.\n\n", "\n## Ours\n\ntext"), ("", "\n# End\n")):
            self.assertEqual(self.section(before + new + after)["class"], "same")
            self.assertEqual(self.section(before + old + after)["class"], "replace")
            edited = self.section(before + old + "\nOur rule.\n" + after)
            self.assertEqual((edited["class"], edited["reason"]), ("edited", "edited since install"))
            self.assertIn("-Our rule.\n+Newer.\n", edited["diff"])
            self.assertNotIn("kind", edited["diff"])
        self.assertEqual(self.section("# Rules\n")["class"], "new")
        self.assertEqual(self.section(None)["class"], "new")
        self.assertEqual(self.plan["blocked_by"], [])

    def test_two_headings(self):
        text = template("AGENTS-factory-section.md").decode()
        for second in ("## Software factory\n", "## Software factory  \r\n",
                       "x" * MOD.MAX_FILE + "\n## Software factory"):
            self.assertIsNone(self.section(text + second))
            self.assertEqual(blocked(self.plan), [("agents-section", "AGENTS.md")])

    def test_large_file(self):
        big = "x\n" * MOD.MAX_FILE
        for added in ("", "\nNewer.\n"):
            section = self.section(template("AGENTS-factory-section.md").decode() + added + "# Big\n" + big)
            self.assertEqual((section["class"], section["diff"]), ("edited", None))
        self.assertEqual(self.section(big)["class"], "new")


class ProjectLineTest(unittest.TestCase):
    BAD = ("One.\nTwo.", "x" * 501, "a\x07b", "a\tb", "a‮b", "a​b", "a b", "a\r", "a {{b", " ")

    def fill(self, repo, line):
        data = template("claude-agents/intake.md")
        write(repo, INTAKE, data.replace(b"{{PROJECT_LINE}}", line if isinstance(line, bytes) else line.encode()))

    def intake(self, repo, mod=MOD):
        plan = make_plan(repo, mod)
        self.assertEqual(plan["needs_project_line"], plan["project_line"]["line"] is None)
        return entry(plan, INTAKE), plan["project_line"]

    def test_valid_line(self):
        repo = installed_repo()
        later = newer(files={"claude-agents/intake.md": template("claude-agents/intake.md") + b"Newer.\n"})
        for line in (LINE, "x" * 500, "Ünïcode — line {x}"):
            self.fill(repo, line)
            item, found = self.intake(repo)
            self.assertEqual((item["class"], found), ("same", {"line": line, "source": "installed"}))
            item, found = self.intake(repo, later)
            self.assertEqual((item["class"], found), ("replace", {"line": line, "source": "installed"}))

    def test_invalid_line(self):
        repo = installed_repo()
        later = newer(files={"claude-agents/intake.md": template("claude-agents/intake.md") + b"Newer.\n"})
        for line in (*self.BAD, b"a\xffb"):
            for mod in (MOD, later):
                with self.subTest(line=line[:20], release=mod.SKILL):
                    self.fill(repo, line)
                    item, found = self.intake(repo, mod)
                    self.assertEqual(item["class"], "edited")
                    self.assertEqual(found, {"line": None, "source": None})
                    self.assertIn("+{{PROJECT_LINE}}\n", item["diff"])

    def test_record_line(self):
        repo = installed_repo()
        write(repo, INTAKE, (repo / INTAKE).read_bytes() + b"Our rule.\n")
        item, found = self.intake(repo)
        self.assertEqual((item["class"], found), ("edited", {"line": LINE, "source": "record"}))
        self.assertNotIn("PROJECT_LINE", item["diff"])
        write(repo, INTAKE, template("claude-agents/intake.md"))
        item, found = self.intake(repo)
        self.assertEqual((item["class"], found["source"]), ("replace", "record"))
        (repo / INTAKE).unlink()
        item, found = self.intake(repo)
        self.assertEqual((item["class"], found["source"]), ("edited", "record"))
        for line in (*self.BAD, "", "\ud800"):
            edit_json(repo, LOCAL, project_line=line)
            self.assertEqual(self.intake(repo)[1], {"line": None, "source": None}, line[:20])

    def test_template_without_any_line_is_never_same(self):
        repo = installed_repo()
        write(repo, INTAKE, template("claude-agents/intake.md"))
        (repo / LOCAL).unlink()
        item, found = self.intake(repo)
        self.assertEqual((item["class"], found["line"]), ("replace", None))

    def test_limits_before_is_shipped(self):
        repo = installed_repo()
        data = (repo / INTAKE).read_bytes()
        extra = {"lines": b"a\n" * 21, "bytes": b"a" * MOD.MAX_INTAKE}
        for name, text in extra.items():
            write(repo, INTAKE, data + text)
            with mock.patch.object(MOD, "is_shipped", wraps=MOD.is_shipped) as is_shipped:
                self.assertEqual(self.intake(repo)[0]["class"], "edited", name)
            self.assertNotIn(INTAKE, [call.args[0] for call in is_shipped.call_args_list])
        # 20 lines beyond the template are still searched: a 21-line block is found, and is invalid.
        self.fill(repo, "a\n" * 20 + "a")
        self.assertEqual(self.intake(repo)[1]["line"], None)

    def test_many_added_lines_are_planned_quickly(self):
        repo = installed_repo()
        self.fill(repo, "\n".join(f"line {i}" for i in range(5_000)))
        start = time.monotonic()
        item, found = self.intake(repo)
        self.assertLess(time.monotonic() - start, 5)
        self.assertEqual((item["class"], found["source"]), ("edited", "record"))

    def test_shipped_files_without_a_line(self):
        unfilled, filled = MOD.shipped_files(None), MOD.shipped_files("x")
        self.assertEqual(unfilled[INTAKE].data, template("claude-agents/intake.md"))
        del unfilled[INTAKE], filled[INTAKE]
        self.assertEqual(unfilled, filled)


class ChangelogTest(unittest.TestCase):
    def test_sections_newer_than_the_older_install(self):
        mod = newer(NEXT_MINOR)
        repo = installed_repo()
        changelog = mod.SKILL / "CHANGELOG.md"
        if changelog.exists():
            changelog.unlink()
        self.assertEqual(make_plan(repo, mod)["changelog"], [])
        changelog.write_text(f"# Changelog\n\nIntro.\n\n## {NEXT_MINOR}\n\n### Part\n- é\n\n## Notes\n\nno\n\n"
                             f"## {NEXT_PATCH}\nfix\n\n## {NEXT_PATCH} \nno\n\n## {VERSION}\n\nfirst\n")
        first = {"version": NEXT_MINOR, "text": "### Part\n- é"}
        second = {"version": NEXT_PATCH, "text": "fix"}
        self.assertEqual(make_plan(repo, mod)["changelog"], [first, second])
        edit_json(repo, LOCAL, version=NEXT_PATCH)
        self.assertEqual(make_plan(repo, mod)["changelog"], [first, second])
        edit_json(repo, COMMITTED, version=NEXT_PATCH)
        self.assertEqual(make_plan(repo, mod)["changelog"], [first])
        (repo / LOCAL).unlink()
        (repo / COMMITTED).write_text('{"source": "x"}')
        third = {"version": VERSION, "text": "first"}
        self.assertEqual(make_plan(repo, mod)["changelog"], [first, second, third])


class MigrationsTest(unittest.TestCase):
    def test_listed_and_hashed_but_never_called(self):
        self.assertEqual(MOD.MIGRATIONS, [])
        repo = installed_repo()
        apply = mock.Mock()
        fake = [MOD.Migration(n, f"step {n}", ["factory/checks.sh"], apply) for n in (1, 2)]
        listed = [{"number": n, "description": f"step {n}", "files": ["factory/checks.sh"]} for n in (1, 2)]
        with opened_paths() as opened:
            first = make_plan(repo)["plan_id"]
        self.assertNotIn(str(repo / "factory/checks.sh"), opened)
        with mock.patch.object(MOD, "MIGRATIONS", fake):
            plan = make_plan(repo)
            self.assertEqual(plan["migrations"], listed)
            self.assertNotEqual(plan["plan_id"], first)
            write(repo, "factory/checks.sh", "exit 0\n")
            self.assertNotEqual(make_plan(repo)["plan_id"], plan["plan_id"])
            edit_json(repo, COMMITTED, migrations=[1])
            self.assertEqual(make_plan(repo)["migrations"], listed[1:])
            (repo / "factory/checks.sh").unlink()
            os.symlink("x", repo / "factory/checks.sh")
            self.assertEqual(blocked(make_plan(repo)), [("bad-path", "factory/checks.sh")])
        apply.assert_not_called()
        self.assertEqual(blocked(make_plan(repo)), [])


class BrokenReleaseTest(unittest.TestCase):
    def test_broken_release_dies(self):
        repo = installed_repo()

        def unlink(rel):
            return lambda skill: (skill / rel).unlink()

        def put(rel, data):
            return lambda skill: (skill / rel).write_bytes(data)

        for break_it in (unlink("VERSION"), put("VERSION", b"x"), unlink("shipped-hashes.json"),
                         put("shipped-hashes.json", b"{"), unlink("template/factory/bin/job"),
                         unlink("template/AGENTS-factory-section.md"),
                         put("template/AGENTS-factory-section.md", b"# Nothing\n"),
                         put("template/claude-agents/builder.md", b"{{X}}"),
                         put("template/claude-agents/intake.md", b"{{PROJECT_LINE}} {{X}}"),
                         lambda skill: shutil.rmtree(skill / "template/factory/tests")):
            skill = copy_skill(scratch() / "install-factory")
            break_it(skill)
            res = run_update(repo, skill)
            self.assertEqual((res.returncode, res.stdout), (1, ""))
            self.assertTrue(res.stderr.startswith("install-factory: "), res.stderr)


# ---------- apply and rollback ----------

OK = {"policy tests": "ok", "checks.sh syntax": "ok", "job summary": "ok"}
NEW_LINE = "A new project line."


def passing(repo, timeout=None):
    return dict(OK)


def failing(repo, timeout=None):
    return {**OK, "policy tests": "exit 1: broken"}


def tree(repo):
    """path -> (mode, SHA-256) of everything under repo but .git/, job locks and backups."""
    found = {}
    for folder, dirs, names in os.walk(repo):
        base = os.path.relpath(folder, repo)
        prefix = "" if base == "." else base + "/"
        dirs[:] = [d for d in dirs if prefix + d not in (".git", ".claude/factory-backups")]
        for name in dirs + names:
            rel = prefix + name
            if re.fullmatch(r"factory/jobs/[^/]+/\.lock", rel):
                continue
            st = os.lstat(repo / rel)
            data = (repo / rel).read_bytes() if stat.S_ISREG(st.st_mode) else \
                os.readlink(repo / rel).encode() if stat.S_ISLNK(st.st_mode) else b""
            found[rel] = (st.st_mode, hashlib.sha256(data).hexdigest())
    return found


def changed(before, after):
    return {path for path in set(before) | set(after) if before.get(path) != after.get(path)}


def edited_paths(plan):
    paths = {f["path"] for f in plan["files"] if f["class"] == "edited"}
    return paths | ({SECTION} if (plan["agents_section"] or {}).get("class") == "edited" else set())


def answers_for(repo, mod=MOD, files=None, **extra):
    """Answers keeping every edited file, but for those in files."""
    plan = make_plan(repo, mod)
    return {"plan_id": plan["plan_id"], "files": {**{p: "keep" for p in edited_paths(plan)}, **(files or {})},
            **extra}


def write_answers(answers):
    path = scratch() / "answers.json"
    path.write_text(json.dumps(answers))
    return path


def apply(repo, answers, mod=MOD, verify=passing):
    """update --apply in this process: (exit code, result JSON or None, stderr)."""
    path = write_answers(answers)
    out, err, code = io.StringIO(), io.StringIO(), 0
    with mock.patch.object(mod, "verify", verify), contextlib.redirect_stdout(out), \
            contextlib.redirect_stderr(err):
        try:
            mod.main(["update", str(repo), "--apply", str(path)])
        except SystemExit as e:
            code = e.code
    text = out.getvalue()
    return code, json.loads(text) if text.strip().startswith("{") else None, err.getvalue()


def rollback(repo, mod=MOD):
    out, err, code = io.StringIO(), io.StringIO(), 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            mod.main(["update", str(repo), "--rollback"])
        except SystemExit as e:
            code = e.code
    return code, out.getvalue(), err.getvalue()


def backups(repo):
    folder = repo / ".claude/factory-backups"
    return sorted(folder.iterdir()) if folder.exists() else []


def manifest(folder):
    return json.loads((folder / "manifest.json").read_text())


def busy_release():
    """A newer release that changes most kinds of path: a new skill in a new folder, a replaced and a
    removed file, the AGENTS.md section, and (in the repo) a missing config key, deny rule and ignore line."""
    return newer(files={"factory/bin/job": template("factory/bin/job") + b"# newer\n",
                        "factory/tests/test_notify.py": None,
                        "factory-skill/later/SKILL.md": b"later\n",
                        "claude-agents/builder.md": template("claude-agents/builder.md") + b"Newer.\n",
                        "AGENTS-factory-section.md": template("AGENTS-factory-section.md") + b"\nNewer.\n"},
                 code=[('FACTORY_SKILLS = ["factory", "catchup"]', 'FACTORY_SKILLS = ["factory", "catchup", "later"]')])


def busy_repo():
    repo = installed_repo()
    config = json.loads((repo / CONFIG).read_text())
    del config["ports"]
    (repo / CONFIG).write_text(json.dumps(config, indent=2) + "\n")
    settings = json.loads((repo / SETTINGS).read_text())
    settings["permissions"]["deny"].remove("Bash(rmdir:*)")
    (repo / SETTINGS).write_text(json.dumps(settings, indent=2) + "\n")
    (repo / ".gitignore").write_text((repo / ".gitignore").read_text().replace("/.worktrees/\n", ""))
    return repo


KILLER = r"""
import importlib.util, os, signal, sys
skill, repo, answers, where, k = sys.argv[1:]
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("install_factory", skill + "/scripts/install_factory.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
mod.verify = lambda repo, timeout=None: {"policy tests": "ok"}
count = [0]
if where == "write":
    real = mod.change_path
    def change_path(*args):
        real(*args)
        count[0] += 1
        if count[0] == int(k):
            os.kill(os.getpid(), signal.SIGKILL)
    mod.change_path = change_path
else:
    real = os.replace
    def replace(src, dst):
        if "factory-backups" not in str(dst):
            count[0] += 1
            if count[0] == int(k):
                os.kill(os.getpid(), signal.SIGKILL)
        real(src, dst)
    os.replace = replace
mod.main(["update", repo, "--apply", answers])
"""


def killed_apply(repo, mod, answers, where="write", k=3):
    """Run apply in a child that SIGKILLs itself at the k-th write (where="write", after it) or just
    before the k-th os.replace of a repo file (where="replace", its temp file written)."""
    res = subprocess.run([sys.executable, "-I", "-c", KILLER, str(mod.SKILL), str(repo),
                          str(write_answers(answers)), where, str(k)], capture_output=True, text=True, timeout=60)
    assert res.returncode == -signal.SIGKILL, res.stderr
    return res


def old_install():
    """A repo installed by the installer at OLD_COMMIT, or None when the commit is missing."""
    tar = subprocess.run(["git", "-c", "tar.umask=0022", "archive", OLD_COMMIT, "installer/install-factory"],
                         cwd=SKILL.parents[1], capture_output=True)
    if tar.returncode != 0:
        return None
    folder = scratch()
    with tarfile.open(fileobj=io.BytesIO(tar.stdout)) as archive:
        archive.extractall(folder)
    return install(make_repo(), load(folder / "installer/install-factory"))


class ApplyOldInstallTest(unittest.TestCase):
    def test_old_install_updates_and_verifies(self):
        repo = old_install()
        if repo is None:
            if os.environ.get("FACTORY_REQUIRE_HISTORY") == "1":
                self.fail(f"commit {OLD_COMMIT} is not in this checkout")
            self.skipTest(f"commit {OLD_COMMIT} is not in this checkout")
        self.assertFalse(edited_paths(make_plan(repo)))
        self.assertFalse((repo / "factory/bin/job-diff").exists())
        path = write_answers(answers_for(repo, project_line=LINE))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            MOD.main(["update", str(repo), "--apply", str(path)])  # the real verify
        result = json.loads(out.getvalue())
        self.assertEqual(result["verify"], OK)
        for path in ("factory/bin/job-diff", ".claude/skills/catchup/SKILL.md", "factory/tests/test_job_diff.py"):
            self.assertTrue((repo / path).is_file(), path)
        plan = make_plan(repo)
        self.assertEqual(set(classes(plan).values()), {"same"})
        self.assertEqual(plan["agents_section"]["class"], "same")
        self.assertEqual(plan["installed"]["committed"]["version"], VERSION)


class ApplyClassesTest(unittest.TestCase):
    def test_new(self):
        repo = installed_repo()
        mod = newer(files={"factory/tests/test_later.py": b"pass\n"})
        code, result, _ = apply(repo, answers_for(repo, mod), mod)
        self.assertEqual(code, 0)
        self.assertEqual((repo / "factory/tests/test_later.py").read_bytes(), b"pass\n")
        self.assertEqual(stat.S_IMODE((repo / "factory/tests/test_later.py").stat().st_mode), 0o644)
        self.assertEqual(result["files"], {"factory/tests/test_later.py": "written"})
        self.assertEqual(set(classes(make_plan(repo, mod)).values()), {"same"})

    def test_replace(self):
        repo = installed_repo()
        mod = newer(files={JOB: b"#!/usr/bin/env python3\n"})
        self.assertEqual(apply(repo, answers_for(repo, mod), mod)[0], 0)
        self.assertEqual((repo / JOB).read_bytes(), b"#!/usr/bin/env python3\n")
        self.assertEqual(stat.S_IMODE((repo / JOB).stat().st_mode), 0o755)

    def test_mode_only_replace(self):
        repo = installed_repo()
        (repo / JOB).chmod(0o644)
        self.assertEqual(apply(repo, answers_for(repo))[0], 0)
        self.assertEqual(stat.S_IMODE((repo / JOB).stat().st_mode), 0o755)

    def test_edited_keep_and_replace(self):
        mod = newer(files={JOB: b"new\n"})
        for answer, expected in (("keep", template(JOB) + b"# ours\n"), ("replace", b"new\n")):
            repo = installed_repo()
            write(repo, JOB, template(JOB) + b"# ours\n")
            code, result, _ = apply(repo, answers_for(repo, mod, {JOB: answer}), mod)
            self.assertEqual(code, 0)
            self.assertEqual((repo / JOB).read_bytes(), expected)
            self.assertEqual(result["files"][JOB], "kept" if answer == "keep" else "written")

    def test_removed_and_retained(self):
        gone = {"files": {"factory/tests/test_notify.py": None, "factory/bin/rtk-hook": None},
                "code": [(', "rtk-hook"]', "]")]}
        mod = newer(**gone)
        repo = installed_repo()
        write(repo, "factory/bin/rtk-hook", "ours\n")
        answers = answers_for(repo, mod)
        self.assertEqual(answers["files"], {})
        code, result, _ = apply(repo, answers, mod)
        self.assertEqual(code, 0)
        self.assertFalse((repo / "factory/tests/test_notify.py").exists())
        self.assertEqual((repo / "factory/bin/rtk-hook").read_text(), "ours\n")
        self.assertEqual(result["files"], {"factory/tests/test_notify.py": "deleted"})
        self.assertEqual(result["git_add"], "git add -- factory/tests/test_notify.py factory/install.json")
        plan = make_plan(repo, mod)
        self.assertEqual(plan["retained"], ["factory/bin/rtk-hook"])
        self.assertNotIn("factory/bin/rtk-hook", json.loads((repo / COMMITTED).read_text())["files"])

    def test_locally_deleted_and_kept(self):
        repo = installed_repo()
        (repo / ".claude/agents/builder.md").unlink()
        (repo / JOB).unlink()
        mod = newer(files={"claude-agents/builder.md": b"newer\n"})
        code, result, _ = apply(repo, answers_for(repo, mod), mod)
        self.assertEqual(code, 0)
        self.assertFalse((repo / ".claude/agents/builder.md").exists())
        self.assertFalse((repo / JOB).exists())
        local, committed = (json.loads((repo / path).read_text()) for path in (LOCAL, COMMITTED))
        self.assertEqual(local["files"][".claude/agents/builder.md"], MOD.sha256(b"newer\n"))
        self.assertEqual(local["edited"], [".claude/agents/builder.md"])
        self.assertEqual(committed["edited"], [JOB])
        plan = make_plan(repo, mod)
        self.assertEqual(entry(plan, ".claude/agents/builder.md")["reason"], "deleted locally")
        self.assertEqual(entry(plan, JOB)["reason"], "deleted locally")

    def test_user_file_at_a_newly_shipped_path(self):
        mod = newer(files={"factory/tests/test_later.py": b"pass\n"})
        for answer, expected in (("keep", b"ours\n"), ("replace", b"pass\n")):
            repo = installed_repo()
            write(repo, "factory/tests/test_later.py", "ours\n")
            self.assertEqual(apply(repo, answers_for(repo, mod, {"factory/tests/test_later.py": answer}), mod)[0], 0)
            self.assertEqual((repo / "factory/tests/test_later.py").read_bytes(), expected)

    def test_kept_files_are_recorded_and_not_asked_again(self):
        repo = installed_repo()
        mod = newer(files={JOB: b"new\n", "claude-agents/builder.md": b"newer\n"})
        for path in (JOB, ".claude/agents/builder.md"):
            write(repo, path, "ours\n")
        self.assertEqual(apply(repo, answers_for(repo, mod), mod)[0], 0)
        for record, path, release in ((COMMITTED, JOB, b"new\n"), (LOCAL, ".claude/agents/builder.md", b"newer\n")):
            value = json.loads((repo / record).read_text())
            self.assertEqual(value["edited"], [path])
            self.assertEqual(value["files"][path], MOD.sha256(b"ours\n"))
            self.assertEqual(value["declined"], {path: MOD.sha256(release)})
            self.assertEqual(value["version"], NEXT_MINOR)
        plan = make_plan(repo, mod)
        self.assertEqual(edited_paths(plan), set())
        self.assertEqual(entry(plan, JOB)["class"], "kept")
        self.assertEqual(entry(plan, ".claude/agents/builder.md")["class"], "kept")
        self.assertTrue(plan["up_to_date"])

    def test_kept_file_is_asked_again_when_it_or_the_release_changes(self):
        repo = installed_repo()
        mod = newer(files={JOB: b"new\n"})
        write(repo, JOB, "ours\n")
        self.assertEqual(apply(repo, answers_for(repo, mod), mod)[0], 0)
        later = newer(files={JOB: b"newer still\n"})
        self.assertEqual(entry(make_plan(repo, later), JOB)["class"], "edited")
        write(repo, JOB, "ours, changed\n")
        self.assertEqual(entry(make_plan(repo, mod), JOB)["class"], "edited")

    def test_kept_file_can_still_be_replaced(self):
        repo = installed_repo()
        mod = newer(files={JOB: b"new\n"})
        write(repo, JOB, "ours\n")
        self.assertEqual(apply(repo, answers_for(repo, mod), mod)[0], 0)
        self.assertEqual(answers_for(repo, mod)["files"], {})
        code, result, _ = apply(repo, answers_for(repo, mod, {JOB: "replace"}), mod)
        self.assertEqual((code, result["files"][JOB]), (0, "written"))
        self.assertEqual((repo / JOB).read_bytes(), b"new\n")
        value = json.loads((repo / COMMITTED).read_text())
        self.assertEqual((value["edited"], "declined" in value), ([], False))
        self.assertEqual(entry(make_plan(repo, mod), JOB)["class"], "same")

    def test_up_to_date(self):
        repo = installed_repo()
        self.assertTrue(make_plan(repo)["up_to_date"])
        self.assertFalse(make_plan(repo, newer(files={JOB: b"new\n"}))["up_to_date"])
        write(repo, JOB, "ours\n")
        self.assertFalse(make_plan(repo)["up_to_date"])


class ApplyPreservesTest(unittest.TestCase):
    def test_hand_edits_survive(self):
        repo = installed_repo()
        write(repo, "factory/jobs/1-a/job.json", '{"stage": "merged"}')
        write(repo, "factory/jobs/1-a/spec.md", "spec\n")
        config = json.loads((repo / CONFIG).read_text())
        config.update(concurrency=9, ours={"a": 1})
        del config["auto_merge"]["deny_surfaces"], config["ports"]
        price = config["prices_usd_per_mtok"].pop("claude-opus-5-5")
        config["protected_paths"].remove(".rtk/**")
        (repo / CONFIG).write_text(json.dumps(config, indent=4))
        settings = json.loads((repo / SETTINGS).read_text())
        settings["permissions"]["deny"] = ["Bash(ours)"] + settings["permissions"]["deny"][1:]
        settings["hooks"] = {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "x"}]}]}
        settings["model"] = "ours"
        (repo / SETTINGS).write_text(json.dumps(settings))
        rtk = {"rtk": "wired", "rtk_path": "/opt/rtk/bin/rtk", "rtk_version": "0.9.1"}
        edit_json(repo, COMMITTED, **rtk)
        write(repo, "factory/checks.sh", "#!/bin/sh\necho ours\n")
        keep = {path: (repo / path).read_bytes() for path in ("factory/checks.sh", "factory/jobs/1-a/job.json",
                                                              "factory/jobs/1-a/spec.md", INTAKE)}
        mod = newer(files={JOB: b"new\n"})
        code, result, _ = apply(repo, answers_for(repo, mod), mod)
        self.assertEqual(code, 0)
        expected = {**config, "ports": {"base": 5100, "step": 10}}
        expected["prices_usd_per_mtok"]["claude-opus-5-5"] = price
        expected["protected_paths"].append(".rtk/**")
        self.assertEqual(json.loads((repo / CONFIG).read_text()), expected)
        self.assertEqual(list(json.loads((repo / CONFIG).read_text())), list(expected))
        settings_now = json.loads((repo / SETTINGS).read_text())
        self.assertEqual(settings_now["permissions"]["deny"],
                         settings["permissions"]["deny"] + [MOD.DENY_RULES[0]] + MOD.RTK_DENY_RULES)
        self.assertEqual((settings_now["hooks"], settings_now["model"]), (settings["hooks"], "ours"))
        record = json.loads((repo / COMMITTED).read_text())
        self.assertEqual({key: record[key] for key in rtk}, rtk)
        self.assertEqual(json.loads((repo / LOCAL).read_text())["project_line"], LINE)
        for path, data in keep.items():
            self.assertEqual((repo / path).read_bytes(), data, path)
        self.assertEqual(result["config"]["add"], {"ports": {"base": 5100, "step": 10}})

    def test_nothing_missing_leaves_the_config_bytes(self):
        repo = installed_repo()
        write(repo, CONFIG, (repo / CONFIG).read_text().replace("  ", "\t"))
        before = (repo / CONFIG).read_bytes(), (repo / SETTINGS).read_bytes(), (repo / ".gitignore").read_bytes()
        mod = newer(files={JOB: b"new\n"})
        code, result, _ = apply(repo, answers_for(repo, mod), mod)
        self.assertEqual(code, 0)
        self.assertEqual(((repo / CONFIG).read_bytes(), (repo / SETTINGS).read_bytes(),
                          (repo / ".gitignore").read_bytes()), before)
        self.assertEqual(set(result["files"]), {JOB})

    def test_records(self):
        repo = installed_repo()
        edit_json(repo, COMMITTED, source="x", installer="2.0")
        mod = newer(files={JOB: b"new\n", "claude-agents/builder.md": b"newer\n"})
        self.assertEqual(apply(repo, answers_for(repo, mod), mod)[0], 0)
        committed, local = (json.loads((repo / path).read_text()) for path in (COMMITTED, LOCAL))
        self.assertEqual(list(committed), ["format", "version", "commit", "installed_at", "rtk", "mode", "updated_at",
                                           "files", "edited", "migrations"])
        self.assertEqual(committed["mode"], "committed")
        self.assertEqual(list(local), ["format", "version", "commit", "installed_at", "updated_at", "project_line",
                                       "files", "edited"])
        self.assertRegex(committed["updated_at"], r"\A\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\Z")
        self.assertEqual((committed["version"], committed["migrations"], committed["edited"]), (NEXT_MINOR, [], []))
        self.assertEqual(committed["files"][JOB], MOD.sha256(b"new\n"))
        section = MOD.factory_section((repo / "AGENTS.md").read_bytes())
        self.assertEqual(committed["files"][SECTION], MOD.sha256(section))
        self.assertEqual(set(local["files"]), {p for p in MOD.shipped_files("x") if p.startswith(".claude/")})
        self.assertEqual(local["files"][INTAKE], MOD.sha256((repo / INTAKE).read_bytes()))


class ApplyRefusedTest(unittest.TestCase):
    def setUp(self):
        self.repo = installed_repo()
        write(self.repo, JOB, template(JOB) + b"# ours\n")
        self.mod = newer(files={JOB: b"new\n", "claude-agents/builder.md": b"newer\n"})

    def assert_refused(self, answers, code, raw=None):
        before = tree(self.repo)
        if raw is not None:
            path = scratch() / "answers.json"
            path.write_bytes(raw)
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as exit:
                self.mod.main(["update", str(self.repo), "--apply", str(path)])
            result = (exit.exception.code, None, err.getvalue())
        else:
            result = apply(self.repo, answers, self.mod)
        self.assertEqual(result[0], 2, result)
        self.assertIsNone(result[1])
        self.assertIn(code, result[2])
        self.assertEqual(tree(self.repo), before)
        self.assertEqual(backups(self.repo), [])
        return result[2]

    def test_answers(self):
        good = answers_for(self.repo, self.mod, {JOB: "keep"})
        self.assert_refused({**good, "files": {}}, f"missing-answer {JOB}: ")
        self.assert_refused({**good, "plan_id": "0" * 64}, "stale-plan plan_id: ")
        self.assert_refused({**good, "files": {JOB: "keep", "src/app.py": "keep"}}, "unknown-path src/app.py: ")
        self.assert_refused({**good, "files": {JOB: "keep", "factory/bin/gate": "replace"}}, "unknown-path")
        self.assert_refused({**good, "files": {JOB: "merge"}}, f"bad-answer {JOB}: ")
        self.assert_refused({**good, "files": {JOB: ["keep"]}}, f"bad-answer {JOB}: ")
        self.assert_refused({**good, "extra": 1}, "bad-answers extra: ")
        self.assert_refused({**good, "files": []}, "bad-answers files: ")
        self.assert_refused({**good, "plan_id": None}, "bad-answers plan_id: ")
        self.assert_refused({**good, "project_line": 3}, "bad-answers project_line: ")
        self.assert_refused(None, "bad-answers", raw=b"[]")
        self.assert_refused(None, "bad-answers", raw=b"{")
        self.assert_refused(None, "bad-answers", raw=b"\xff")
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as exit:
            self.mod.main(["update", str(self.repo), "--apply", str(scratch() / "missing.json")])
        self.assertEqual(exit.exception.code, 2)
        self.assertIn("cannot be read", err.getvalue())
        self.assertEqual(apply(self.repo, good, self.mod)[0], 0)

    def test_untrusted_paths_are_escaped(self):
        good = answers_for(self.repo, self.mod, {JOB: "keep"})
        err = self.assert_refused({**good, "files": {JOB: "keep", "\x1b[2J": "keep"}}, "unknown-path")
        self.assertNotIn("\x1b", err)

    def test_a_file_changed_after_the_plan(self):
        good = answers_for(self.repo, self.mod, {JOB: "keep"})
        write(self.repo, "factory/bin/gate", template("factory/bin/gate") + b"# later\n")
        self.assert_refused(good, "stale-plan")
        (self.repo / "factory/bin/gate").write_bytes(template("factory/bin/gate"))
        self.assertEqual(apply(self.repo, good, self.mod)[0], 0)

    def test_a_file_changed_while_apply_computes(self):
        good = answers_for(self.repo, self.mod, {JOB: "keep"})
        real = self.mod.run_migrations

        def run_migrations(*args):
            write(self.repo, ".claude/agents/builder.md", "later\n")
            return real(*args)

        with mock.patch.object(self.mod, "run_migrations", run_migrations):
            err = apply(self.repo, good, self.mod)[2]
        self.assertIn("changed .claude/agents/builder.md: ", err)
        self.assertEqual(backups(self.repo), [])

    def test_blocked_plan(self):
        for version in ("999.0.0", "x"):
            edit_json(self.repo, COMMITTED, version=version)
            self.assert_refused({"plan_id": "x", "files": {}}, f"-version {COMMITTED}: ")


class ApplyJobsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = newer(files={JOB: template(JOB) + b"# newer\n"})

    def setUp(self):
        self.repo = installed_repo()

    def refused(self, code):
        before = tree(self.repo)
        result = apply(self.repo, {"plan_id": "x", "files": {}}, self.mod)
        self.assertEqual(result[0], 2, result)
        self.assertIn(code, result[2])
        self.assertEqual(tree(self.repo), before)
        self.assertEqual(backups(self.repo), [])

    def test_stages(self):
        path = "factory/jobs/1-a/job.json"
        for stage in ("intake", "spec", "build", "gate", "review", "approve", "merging"):
            write(self.repo, path, json.dumps({"stage": stage}))
            self.refused(f"job-running {path}: ")
        for job in ('{"stage": "new"}', "{"):
            write(self.repo, path, job)
            self.refused(f"bad-job {path}: ")
        for stage in ("needs-info", "needs-human", "failed", "merged", "rejected"):
            repo = installed_repo()
            write(repo, path, json.dumps({"stage": stage}))
            self.assertEqual(apply(repo, answers_for(repo, self.mod), self.mod)[0], 0, stage)
            self.assertTrue((repo / "factory/jobs/1-a/.lock").is_file())

    def test_held_lock(self):
        write(self.repo, "factory/jobs/1-a/job.json", '{"stage": "merged"}')
        answers = answers_for(self.repo, self.mod)
        holder = subprocess.Popen([sys.executable, "-c", "import fcntl, sys, time\n"
                                   "f = open(sys.argv[1], 'w'); fcntl.flock(f, fcntl.LOCK_EX)\n"
                                   "print('held', flush=True); time.sleep(60)",
                                   str(self.repo / "factory/jobs/1-a/.lock")], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline(), "held\n")
            before = tree(self.repo)
            start = time.monotonic()
            code, _, err = apply(self.repo, answers, self.mod)
            self.assertLess(time.monotonic() - start, 10)
        finally:
            holder.kill()
            holder.wait()
            holder.stdout.close()
        self.assertEqual(code, 2)
        self.assertIn("job-locked factory/jobs/1-a/.lock: ", err)
        self.assertEqual(tree(self.repo), before)
        self.assertEqual(apply(self.repo, answers, self.mod)[0], 0)

    def test_a_job_that_starts_after_the_plan(self):
        answers = answers_for(self.repo, self.mod)
        real = self.mod.lock_jobs

        def lock_jobs(repo):
            write(repo, "factory/jobs/1-a/job.json", '{"stage": "intake"}')
            return real(repo)

        before = tree(self.repo)
        with mock.patch.object(self.mod, "lock_jobs", lock_jobs):
            code, _, err = apply(self.repo, answers, self.mod)
        self.assertEqual(code, 2)
        self.assertIn("job-running factory/jobs/1-a/job.json: ", err)
        self.assertEqual(changed(before, tree(self.repo)) - {"factory/jobs"}, {"factory/jobs/1-a",
                                                                               "factory/jobs/1-a/job.json"})

    def test_job_script_is_never_run(self):
        write(self.repo, "factory/jobs/1-a/job.json", '{"stage": "merged"}')
        answers = answers_for(self.repo, self.mod)
        calls = []
        real = subprocess.Popen

        def popen(args, *rest, **kwargs):
            calls.append(args)
            return real(args, *rest, **kwargs)

        with mock.patch.object(subprocess, "Popen", popen):
            self.assertEqual(apply(self.repo, answers, self.mod)[0], 0)
        self.assertTrue(calls)
        self.assertFalse([c for c in calls if any("factory/bin/job" in str(arg) for arg in c)])


class ApplyRollbackTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = busy_release()

    def test_a_busy_apply_succeeds(self):
        repo = busy_repo()
        code, result, _ = apply(repo, answers_for(repo, self.mod), self.mod)
        self.assertEqual(code, 0)
        self.assertEqual(result["files"], {".claude/agents/builder.md": "written", JOB: "written",
                                           ".claude/skills/later/SKILL.md": "written",
                                           "factory/tests/test_notify.py": "deleted"})
        self.assertEqual((result["agents_section"], result["deny_rules"], result["gitignore"]),
                         ("written", ["Bash(rmdir:*)"], ["/.worktrees/"]))
        [folder] = backups(repo)
        self.assertEqual(result["backup"], f".claude/factory-backups/{folder.name}")
        self.assertRegex(folder.name, r"\A\d{8}T\d{6}Z\Z")
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        self.assertEqual((folder / ".gitignore").read_text(), "*\n")
        found = manifest(folder)
        self.assertEqual((found["format"], found["state"], found["release"]), (1, "done", NEXT_MINOR))
        self.assertEqual(found["created_dirs"], [".claude/skills/later"])
        self.assertEqual(list(found["paths"])[-2:], [COMMITTED, LOCAL])
        item = found["paths"][JOB]
        self.assertEqual((item["existed"], item["mode"], item["sha256"], item["new_mode"]),
                         (True, 0o755, MOD.sha256(template(JOB)), 0o755))
        self.assertEqual((folder / item["file"]).read_bytes(), template(JOB))
        self.assertEqual(found["paths"]["factory/tests/test_notify.py"]["new_sha256"], None)
        self.assertEqual(found["paths"][".claude/skills/later/SKILL.md"]["existed"], False)
        self.assertIn("Software factory updated", (repo / ".claude/agent-usage.md").read_text())
        self.assertEqual(set(classes(make_plan(repo, self.mod)).values()), {"same"})

    def assert_rolled_back(self, repo, before, state="rolled-back"):
        self.assertEqual(tree(repo), before)
        self.assertEqual([manifest(folder)["state"] for folder in backups(repo)][-1], state)

    def test_failing_verify(self):
        repo = busy_repo()
        before = tree(repo)
        log = (repo / ".claude/agent-usage.md").read_bytes()
        code, result, err = apply(repo, answers_for(repo, self.mod), self.mod, failing)
        self.assertEqual(code, 1)
        self.assertIn("verify failed: policy tests: exit 1: broken", err)
        self.assertEqual((result["error"], result["left"]), (err.split("rolling back: ")[1].strip(), []))
        self.assert_rolled_back(repo, before)
        self.assertFalse((repo / ".claude/skills/later").exists())
        self.assertEqual((repo / ".claude/agent-usage.md").read_bytes(), log)

    def test_verify_gets_the_time_limit(self):
        repo = busy_repo()
        limits = []
        apply(repo, answers_for(repo, self.mod), self.mod, lambda repo, timeout=None: limits.append(timeout) or OK)
        self.assertEqual(limits, [600])

    def test_signal(self):
        repo = busy_repo()
        before = tree(repo)
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            code, _, err = apply(repo, answers_for(repo, self.mod), self.mod,
                                 lambda repo, timeout=None: os.kill(os.getpid(), signum) or OK)
            self.assertEqual(code, 1)
            self.assertIn(f"interrupted by {signal.Signals(signum).name}", err)
            self.assert_rolled_back(repo, before)
        self.assertEqual(signal.getsignal(signal.SIGINT), signal.default_int_handler)

    def test_an_exception_at_each_write(self):
        repo = busy_repo()
        before = tree(repo)
        real = self.mod.change_path
        runs = 0
        for k, after in ((k, after) for k in itertools.count() for after in (False, True)):
            calls = [0]

            def change_path(*args):
                calls[0] += 1
                if calls[0] == k + 1:
                    if after:
                        real(*args)
                    raise RuntimeError(f"injected at write {k + 1}")
                return real(*args)

            with mock.patch.object(self.mod, "change_path", change_path):
                code, _, err = apply(repo, answers_for(repo, self.mod), self.mod)
            if code == 0:
                break
            runs += 1
            self.assertEqual(code, 1, err)
            self.assertIn(f"injected at write {k + 1}", err)
            self.assert_rolled_back(repo, before)
        self.assertEqual(k, 10)  # 8 files and 2 records
        self.assertEqual(runs, 20)

    def test_a_third_content_is_left_alone(self):
        repo = busy_repo()
        before = tree(repo)

        def verify(repo, timeout=None):
            write(repo, JOB, "third\n")
            return failing(repo)

        code, result, err = apply(repo, answers_for(repo, self.mod), self.mod, verify)
        self.assertEqual(code, 3)
        self.assertEqual(result["left"], [JOB])
        self.assertIn(f"left alone, changed by something else since the apply: {JOB}", err)
        self.assertEqual((repo / JOB).read_text(), "third\n")
        self.assertEqual(changed(before, tree(repo)), {JOB})
        self.assertEqual(manifest(backups(repo)[-1])["state"], "rolled-back")

    def test_killed_then_rolled_back(self):
        for where, k in (("write", 1), ("write", 5), ("write", 9), ("replace", 4)):
            with self.subTest(where=where, k=k):
                repo = busy_repo()
                before = tree(repo)
                killed_apply(repo, self.mod, answers_for(repo, self.mod), where, k)
                self.assertNotEqual(tree(repo), before)
                [folder] = backups(repo)
                self.assertEqual(manifest(folder)["state"], "applying")
                plan = make_plan(repo, self.mod)
                self.assertEqual(blocked(plan), [("interrupted-apply", f".claude/factory-backups/{folder.name}")])
                self.assertIn("--rollback", plan["blocked_by"][0]["message"])
                self.assertEqual(apply(repo, {"plan_id": "x", "files": {}}, self.mod)[0], 2)
                res = run_update(repo, self.mod.SKILL, "--rollback")
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(json.loads(res.stdout)["left"], [])
                self.assert_rolled_back(repo, before)
                self.assertEqual(blocked(make_plan(repo, self.mod)), [])

    def test_killed_then_changed_then_rolled_back(self):
        repo = busy_repo()
        killed_apply(repo, self.mod, answers_for(repo, self.mod), "write", 9)
        write(repo, JOB, "third\n")
        code, out, err = rollback(repo, self.mod)
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(out)["left"], [JOB])
        self.assertEqual((repo / JOB).read_text(), "third\n")

    def test_nothing_to_roll_back(self):
        repo = installed_repo()
        before = snapshot(repo)
        self.assertEqual(rollback(repo), (0, "nothing to roll back\n", ""))
        self.assertEqual(apply(repo, answers_for(repo))[0], 0)
        self.assertEqual(rollback(repo), (0, "nothing to roll back\n", ""))
        self.assertEqual(snapshot(repo), before)

    def test_several_interrupted_applies_refuse(self):
        repo = busy_repo()
        killed_apply(repo, self.mod, answers_for(repo, self.mod), "write", 1)
        folder = backups(repo)[0]
        shutil.copytree(folder, folder.parent / "20000101T000000Z")
        before = snapshot(repo)
        code, _, err = rollback(repo, self.mod)
        self.assertEqual(code, 2)
        self.assertEqual(err.count("interrupted-apply"), 2)
        self.assertEqual(snapshot(repo), before)


class ApplyIdempotentTest(unittest.TestCase):
    def test_second_apply_writes_nothing(self):
        repo = installed_repo()
        mod = newer(files={JOB: b"new\n", "claude-agents/builder.md": b"newer\n"})
        write(repo, "factory/bin/gate", "ours\n")
        self.assertEqual(apply(repo, answers_for(repo, mod), mod)[0], 0)
        write(repo, "factory/jobs/1-a/job.json", '{"stage": "merged"}')
        before = snapshot(repo)
        answers = answers_for(repo, mod)
        self.assertEqual(answers["files"], {})
        self.assertEqual(entry(make_plan(repo, mod), "factory/bin/gate")["class"], "kept")
        with opened_for_writing() as writing:
            make_plan(repo, mod)
            code, result, _ = apply(repo, answers, mod)
        self.assertEqual([p for p in writing if p.startswith(str(repo))], [])
        self.assertEqual((code, result["backup"], result["files"], result["git_add"], result["verify"]),
                         (0, None, {"factory/bin/gate": "kept"}, None, None))
        self.assertEqual(snapshot(repo), before)
        self.assertFalse((repo / "factory/jobs/1-a/.lock").exists())

    def test_fresh_install_writes_nothing(self):
        repo = installed_repo()
        before = snapshot(repo)
        self.assertEqual(apply(repo, answers_for(repo))[0], 0)
        self.assertEqual(snapshot(repo), before)


class ApplyPartialTest(unittest.TestCase):
    def test_new_factory_old_claude(self):
        mod = newer(files={JOB: b"new\n", "claude-agents/builder.md": b"newer\n"})
        repo = install(make_repo(), mod)
        old = installed_repo()
        shutil.rmtree(repo / ".claude")
        shutil.copytree(old / ".claude", repo / ".claude")
        before = tree(repo)
        code, result, _ = apply(repo, answers_for(repo, mod), mod)
        self.assertEqual(code, 0)
        self.assertEqual(changed(before, tree(repo)), {".claude/agents/builder.md", LOCAL, ".claude/agent-usage.md"})
        self.assertIsNone(result["git_add"])

    def test_no_claude_directory(self):
        repo = installed_repo()
        shutil.rmtree(repo / ".claude")
        before = tree(repo)
        code, _, err = apply(repo, answers_for(repo))
        self.assertEqual(code, 2)
        self.assertIn(f"needs-project-line {INTAKE}: ", err)
        self.assertEqual(tree(repo), before)
        code, _, err = apply(repo, answers_for(repo, project_line=NEW_LINE), verify=failing)
        self.assertEqual(code, 1)
        after = tree(repo)
        self.assertEqual(changed(before, after), {".claude"})
        self.assertEqual(os.listdir(repo / ".claude"), ["factory-backups"])
        self.assertEqual(apply(repo, answers_for(repo, project_line=NEW_LINE))[0], 0)
        self.assertIn(NEW_LINE, (repo / INTAKE).read_text())
        self.assertEqual(json.loads((repo / LOCAL).read_text())["project_line"], NEW_LINE)
        self.assertEqual(json.loads((repo / SETTINGS).read_text())["permissions"]["deny"], MOD.DENY_RULES)


class ApplyPathsTest(unittest.TestCase):
    def test_symlinks_are_refused(self):
        for rel in ("factory/bin", ".claude", ".claude/agents", JOB, "AGENTS.md", ".claude/factory-backups"):
            with self.subTest(path=rel):
                repo, outside = PathsTest.link(None, rel)
                before = snapshot(outside), tree(repo)
                code, _, err = apply(repo, {"plan_id": "x", "files": {}})
                self.assertEqual(code, 2)
                self.assertIn(f"bad-path {rel}: is a symlink", err)
                self.assertEqual((snapshot(outside), tree(repo)), before)

    def test_linked_worktree(self):
        repo = installed_repo()
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "factory")
        work = scratch() / "tree"
        git(repo, "worktree", "add", "-q", str(work))
        before = tree(work)
        code, _, err = apply(work, {"plan_id": "x", "files": {}})
        self.assertEqual((code, err), (2, "linked-worktree: a linked worktree: run it on the main checkout\n"))
        self.assertEqual(rollback(work)[0], 2)
        self.assertEqual(tree(work), before)

    def test_backup_entries(self):
        repo = installed_repo()
        folder = repo / ".claude/factory-backups"
        (folder / "empty").mkdir(parents=True)
        self.assertEqual(blocked(make_plan(repo)), [])
        write(repo, ".claude/factory-backups/bad/manifest.json", "{")
        self.assertEqual(blocked(make_plan(repo)), [("bad-json", ".claude/factory-backups/bad/manifest.json")])
        shutil.rmtree(folder / "bad")
        write(repo, ".claude/factory-backups/file", "x")
        self.assertEqual(blocked(make_plan(repo)), [("bad-path", ".claude/factory-backups/file")])
        (folder / "file").unlink()
        os.symlink(repo / "factory", folder / "link")
        self.assertEqual(blocked(make_plan(repo)), [("bad-path", ".claude/factory-backups/link")])


class ApplyForgedTest(unittest.TestCase):
    def test_recorded_hash_of_an_altered_file(self):
        repo = installed_repo()
        write(repo, JOB, "altered\n")
        edit_json(repo, COMMITTED, files={**json.loads((repo / COMMITTED).read_text())["files"],
                                          JOB: MOD.sha256(b"altered\n")})
        code, _, err = apply(repo, {"plan_id": make_plan(repo)["plan_id"], "files": {}})
        self.assertEqual(code, 2)
        self.assertIn(f"missing-answer {JOB}: ", err)

    def test_extra_record_entries_are_never_used(self):
        repo = installed_repo({"src/app.py": "secret\n"})
        outside = repo.parent / "x"
        outside.write_text("outside\n")
        for record in (COMMITTED, LOCAL):
            files = json.loads((repo / record).read_text())["files"]
            edit_json(repo, record, files={**files, "src/app.py": "0" * 64, "../../x": "0" * 64},
                      edited=["src/app.py", "../../x"])
        mod = newer(files={JOB: b"new\n"})
        answers = answers_for(repo, mod)
        with opened_paths() as opened:
            self.assertEqual(apply(repo, answers, mod)[0], 0)
        self.assertFalse([p for p in opened if p.endswith(("app.py", "/x"))])
        self.assertEqual(((repo / "src/app.py").read_text(), outside.read_text()), ("secret\n", "outside\n"))
        for record in (COMMITTED, LOCAL):
            self.assertNotIn("app.py", (repo / record).read_text())
            self.assertNotIn("../x", (repo / record).read_text())

    def test_tampered_manifest(self):
        mod = busy_release()
        repo = busy_repo()
        outside = repo.parent / "outside"
        outside.write_text("outside\n")
        killed_apply(repo, mod, answers_for(repo, mod), "write", 5)
        [folder] = backups(repo)
        good = (folder / "manifest.json").read_bytes()
        item = manifest(folder)["paths"][JOB]

        def forged(edit):
            value = manifest(folder)
            edit(value)
            return json.dumps(value).encode()

        cases = [
            forged(lambda m: m["paths"].update({"../../outside": item})),
            forged(lambda m: m["paths"].update({"src/app.py": item})),
            forged(lambda m: m["paths"].update({"factory/checks.sh": item})),
            forged(lambda m: m["created_dirs"].append("src")),
            forged(lambda m: m["paths"][JOB].update(mode=0o4755)),
            forged(lambda m: m["paths"][JOB].update(file="../../../outside")),
        ]
        for data in cases:
            with self.subTest(manifest=data[-200:]):
                (folder / "manifest.json").write_bytes(data)
                before = snapshot(repo), outside.read_bytes()
                code, _, err = rollback(repo, mod)
                self.assertEqual(code, 2, err)
                self.assertEqual((snapshot(repo), outside.read_bytes()), before)
        (folder / "manifest.json").write_bytes(good)
        backup = folder / item["file"]
        backup.write_bytes(b"forged\n")
        before = snapshot(repo)
        code, _, err = rollback(repo, mod)
        self.assertEqual(code, 2)
        self.assertIn(f"bad-backup .claude/factory-backups/{folder.name}/{item['file']}: ", err)
        self.assertEqual(snapshot(repo), before)
        backup.write_bytes(template(JOB))
        self.assertEqual(rollback(repo, mod)[0], 0)
        self.assertEqual((repo / JOB).read_bytes(), template(JOB))


class ApplyAgentsSectionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = newer(files={"AGENTS-factory-section.md": template("AGENTS-factory-section.md") + b"\nNewer.\n"})

    def test_text_around_the_section_is_kept(self):
        old = template("AGENTS-factory-section.md").decode().rstrip() + "\n"
        for before, after in (("# Rules\n\nBe kind.\n\n", "\n## Ours\n\ntext"), ("", ""), ("x\n", "# End\n")):
            repo = installed_repo()
            write(repo, "AGENTS.md", before + old + after)
            self.assertEqual(apply(repo, answers_for(repo, self.mod), self.mod)[0], 0)
            text = (repo / "AGENTS.md").read_text()
            self.assertTrue(text.startswith(before + "## Software factory\n"))
            self.assertTrue(text.endswith("Newer.\n" + ("\n" + after.lstrip("\n") if after else "")), text[-80:])
            self.assertEqual(make_plan(repo, self.mod)["agents_section"]["class"], "same")

    def test_edited_section(self):
        old = template("AGENTS-factory-section.md").decode().rstrip() + "\n"
        text = "# Rules\n\n" + old + "\nOur rule.\n\n## Ours\n"
        repo = installed_repo()
        write(repo, "AGENTS.md", text)
        answers = answers_for(repo, self.mod)
        self.assertEqual(answers["files"], {SECTION: "keep"})
        code, result, _ = apply(repo, answers, self.mod)
        self.assertEqual((code, result["agents_section"]), (0, "kept"))
        self.assertEqual((repo / "AGENTS.md").read_text(), text)
        self.assertEqual(json.loads((repo / COMMITTED).read_text())["edited"], [SECTION])
        code, result, _ = apply(repo, answers_for(repo, self.mod, {SECTION: "replace"}), self.mod)
        self.assertEqual((code, result["agents_section"]), (0, "written"))
        self.assertEqual((repo / "AGENTS.md").read_text(),
                         "# Rules\n\n" + old + "\nNewer.\n\n## Ours\n")

    def test_new_section(self):
        repo = installed_repo()
        write(repo, "AGENTS.md", "# Rules\n\n\n")
        self.assertEqual(apply(repo, answers_for(repo))[0], 0)
        self.assertEqual((repo / "AGENTS.md").read_bytes(), b"# Rules\n\n" + template("AGENTS-factory-section.md"))
        (repo / "AGENTS.md").unlink()
        self.assertEqual(apply(repo, answers_for(repo))[0], 0)
        self.assertEqual((repo / "AGENTS.md").read_bytes(), f"# {repo.name} — rules for every agent\n\n".encode()
                         + template("AGENTS-factory-section.md"))


class ApplyMigrationsTest(unittest.TestCase):
    def test_runs_once_and_is_undone(self):
        def migrate(files):
            return {"factory/checks.sh": files["factory/checks.sh"] + b"# migrated\n"}

        step = mock.Mock(side_effect=migrate)
        with mock.patch.object(MOD, "MIGRATIONS", [MOD.Migration(1, "add a line", ["factory/checks.sh"], step)]):
            repo = installed_repo()
            checks = (repo / "factory/checks.sh").read_bytes()
            before = tree(repo)
            self.assertEqual([m["number"] for m in make_plan(repo)["migrations"]], [1])
            self.assertEqual(apply(repo, answers_for(repo), verify=failing)[0], 1)
            self.assertEqual(tree(repo), before)
            code, result, _ = apply(repo, answers_for(repo))
            self.assertEqual((code, result["migrations"]), (0, [1]))
            self.assertEqual((repo / "factory/checks.sh").read_bytes(), checks + b"# migrated\n")
            self.assertEqual(stat.S_IMODE((repo / "factory/checks.sh").stat().st_mode), 0o755)
            self.assertEqual(json.loads((repo / COMMITTED).read_text())["migrations"], [1])
            self.assertEqual(make_plan(repo)["migrations"], [])
            calls = step.call_count
            code, result, _ = apply(repo, answers_for(repo))
            self.assertEqual((code, result["migrations"], result["backup"]), (0, [], None))
            self.assertEqual(step.call_count, calls)

    def test_undeclared_path(self):
        fake = MOD.Migration(1, "x", ["factory/checks.sh"], lambda files: {CONFIG: b"{}\n"})
        with mock.patch.object(MOD, "MIGRATIONS", [fake]):
            repo = installed_repo()
            before = tree(repo)
            code, _, err = apply(repo, answers_for(repo))
            self.assertEqual(code, 1)
            self.assertIn("migration 1 failed", err)
            self.assertEqual(tree(repo), before)
            self.assertEqual(backups(repo), [])


class ApplyProjectLineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.later = newer(files={"claude-agents/intake.md": template("claude-agents/intake.md") + b"Newer.\n"})

    def test_required_when_intake_is_written(self):
        repo = installed_repo()
        plan = make_plan(repo, self.later)
        self.assertEqual((plan["project_line"]["line"], entry(plan, INTAKE)["class"]), (LINE, "replace"))
        before = tree(repo)
        code, _, err = apply(repo, answers_for(repo, self.later), self.later)
        self.assertEqual(code, 2)
        self.assertIn("needs-project-line", err)
        self.assertEqual(tree(repo), before)
        for bad in ProjectLineTest.BAD:
            code, _, err = apply(repo, answers_for(repo, self.later, project_line=bad), self.later)
            self.assertEqual(code, 2, bad)
            self.assertIn("bad-project-line project_line: ", err)
            self.assertEqual(tree(repo), before)
        self.assertEqual(apply(repo, answers_for(repo, self.later, project_line=LINE), self.later)[0], 0)
        self.assertIn(f"{LINE}\n", (repo / INTAKE).read_text())

    def test_ignored_when_intake_is_not_written(self):
        repo = installed_repo()
        before = snapshot(repo)
        self.assertEqual(apply(repo, answers_for(repo, project_line=NEW_LINE))[0], 0)
        self.assertEqual(snapshot(repo), before)
        self.assertEqual(apply(repo, answers_for(repo, project_line="a\nb"))[0], 2)

    def test_invalid_block_does_not_survive_replace(self):
        for block in ("One.\nTwo.", "x" * 501, "a\x07b"):
            for mod in (MOD, self.later):
                with self.subTest(block=block[:10], release=mod.SKILL):
                    repo = installed_repo()
                    ProjectLineTest.fill(None, repo, block)
                    self.assertEqual(entry(make_plan(repo, mod), INTAKE)["class"], "edited")
                    answers = answers_for(repo, mod, {INTAKE: "replace"}, project_line=NEW_LINE)
                    self.assertEqual(apply(repo, answers, mod)[0], 0)
                    text = (repo / INTAKE).read_text()
                    self.assertEqual(text, mod.shipped_files(NEW_LINE)[INTAKE].data.decode())
                    for part in block.split("\n"):
                        self.assertNotIn(part, text)
                    self.assertEqual(json.loads((repo / LOCAL).read_text())["project_line"], NEW_LINE)


class ApplyOutputTest(unittest.TestCase):
    def test_result(self):
        repo = busy_repo()
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "factory")
        mod = busy_release()
        before = tree(repo)
        code, result, _ = apply(repo, answers_for(repo, mod), mod)
        self.assertEqual(code, 0)
        committed = sorted(p for p in changed(before, tree(repo)) if not p.startswith(".claude"))
        self.assertEqual(result["git_add"].split()[:3], ["git", "add", "--"])
        self.assertEqual(sorted(result["git_add"].split()[3:]), committed)
        self.assertEqual(committed, [".gitignore", "AGENTS.md", JOB, CONFIG, COMMITTED,
                                     "factory/tests/test_notify.py"])
        self.assertIn("origin/main", result["push_note"])
        self.assertEqual((result["mode"], result["exclude"]), ("committed", []))
        self.assertIn("committed", result["uncommitted"])
        self.assertEqual(result["verify"], OK)
        status = subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True).stdout
        status = {line[3:] for line in status.splitlines()}
        self.assertEqual(status, set(committed))
        git(repo, *result["git_add"].split()[1:])
        edit_json(repo, CONFIG, base_branch="trunk")
        self.assertIn("origin/trunk", apply(repo, answers_for(repo, mod), mod)[1]["push_note"])


class ApplyLocalOnlyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = newer(files={JOB: b"new\n"})

    def local_repo(self):
        """A local-only install with no recorded mode and a missing exclude line, as a hand-made one may be."""
        repo = installed_repo(local_only=True)
        drop_mode(repo)
        (repo / EXCLUDE).write_text((repo / EXCLUDE).read_text().replace("/AGENTS.md\n", ""))
        return repo

    def status(self, repo):
        return subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True).stdout

    def test_apply(self):
        repo = self.local_repo()
        exclude = (repo / EXCLUDE).read_bytes()
        code, result, _ = apply(repo, answers_for(repo, self.mod), self.mod)
        self.assertEqual(code, 0)
        self.assertEqual((result["mode"], result["exclude"], result["gitignore"]), ("local-only", ["/AGENTS.md"], []))
        self.assertEqual((result["git_add"], result["push_note"]), (None, None))
        self.assertEqual((repo / EXCLUDE).read_bytes(), exclude + b"/AGENTS.md\n")
        self.assertFalse((repo / ".gitignore").exists())
        self.assertEqual(json.loads((repo / COMMITTED).read_text())["mode"], "local-only")
        self.assertEqual((repo / JOB).read_bytes(), b"new\n")
        self.assertEqual(self.status(repo), "")
        self.assertEqual(mode(make_plan(repo, self.mod)), ("local-only", "record"))

    def test_gitignore_is_never_written(self):
        repo = installed_repo(local_only=True)
        write(repo, ".gitignore", "ours")
        git(repo, "add", ".gitignore")
        git(repo, "commit", "-qm", "ignore")
        code, result, _ = apply(repo, answers_for(repo, self.mod), self.mod)
        self.assertEqual((code, result["gitignore"]), (0, []))
        self.assertEqual((repo / ".gitignore").read_bytes(), b"ours")
        self.assertEqual(self.status(repo), "")

    def test_failing_verify_restores_the_exclude_file(self):
        repo = self.local_repo()
        before, exclude = tree(repo), (repo / EXCLUDE).read_bytes()
        code, _, _ = apply(repo, answers_for(repo, self.mod), self.mod, failing)
        self.assertEqual(code, 1)
        self.assertEqual((repo / EXCLUDE).read_bytes(), exclude)
        self.assertEqual(tree(repo), before)

    def test_a_created_info_directory_is_removed(self):
        repo = installed_repo(local_only=True)
        shutil.rmtree(repo / ".git/info")
        code, _, _ = apply(repo, answers_for(repo, self.mod), self.mod, failing)
        self.assertEqual(code, 1)
        self.assertFalse((repo / ".git/info").exists())
        [folder] = backups(repo)
        self.assertEqual(manifest(folder)["created_dirs"], [".git/info"])
        self.assertEqual(apply(repo, answers_for(repo, self.mod), self.mod)[0], 0)
        self.assertEqual((repo / EXCLUDE).read_text().splitlines(), MOD.GITIGNORE_LINES + ["/factory/", "/AGENTS.md"])

    def test_killed_then_rolled_back(self):
        repo = self.local_repo()
        exclude = (repo / EXCLUDE).read_bytes()
        killed_apply(repo, self.mod, answers_for(repo, self.mod), "write", 2)
        self.assertNotEqual((repo / EXCLUDE).read_bytes(), exclude)
        code, out, _ = rollback(repo, self.mod)
        self.assertEqual((code, json.loads(out)["left"]), (0, []))
        self.assertEqual((repo / EXCLUDE).read_bytes(), exclude)

    def test_committed_mode_never_writes_the_exclude_file(self):
        repo = installed_repo()
        (repo / EXCLUDE).write_text("")
        (repo / ".gitignore").unlink()
        code, result, _ = apply(repo, answers_for(repo, self.mod), self.mod)
        self.assertEqual((code, result["exclude"]), (0, []))
        self.assertEqual((repo / EXCLUDE).read_bytes(), b"")
        self.assertEqual((repo / ".gitignore").read_text().splitlines(), MOD.GITIGNORE_LINES)
        self.assertNotIn(".git/", result["git_add"])


class VerifyTest(unittest.TestCase):
    def test_time_limit(self):
        repo = scratch()
        write(repo, "factory/tests/__init__.py", "")
        write(repo, "factory/checks.sh", "true\n")
        write(repo, JOB, "#!/bin/sh\nsleep 30\n")
        (repo / JOB).chmod(0o755)
        start = time.monotonic()
        result = MOD.verify(repo, timeout=3)
        self.assertLess(time.monotonic() - start, 10)
        self.assertEqual(result["checks.sh syntax"], "ok")
        self.assertEqual(result["job summary"], "killed: exceeded the 3s limit")


if __name__ == "__main__":
    unittest.main()
