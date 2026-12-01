"""Tests for `install_factory.py update`, the read-only update plan.

Run: python3 -m unittest discover -q -s ~/.claude/skills/install-factory/tests
"""

import argparse
import ast
import contextlib
import fcntl
import hashlib
import importlib.util
import io
import json
import os
import shutil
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
INTAKE = ".claude/agents/intake.md"
JOB = "factory/bin/job"
SECTION = "AGENTS.md#software-factory"
CONFIG = "factory/config.json"
SETTINGS = ".claude/settings.local.json"
COMMITTED = "factory/install.json"
LOCAL = ".claude/factory-install.json"
LINE = "A tiny test project."
ANSWERS = {"checks": [{"label": "smoke", "cmd": "test -f README.md", "limit": 60}], "project_line": LINE}
KEYS = {"plan_id", "installed", "release", "changelog", "files", "config", "deny_rules", "gitignore",
        "agents_section", "migrations", "project_line", "needs_project_line", "retained", "blocked_by"}

OPENED = None  # a list while opened_paths() records


def audit(event, args):
    if OPENED is not None and event == "open" and isinstance(args[0], (str, bytes)):
        OPENED.append(os.fsdecode(args[0]))


sys.addaudithook(audit)


@contextlib.contextmanager
def opened_paths():
    global OPENED
    OPENED = []
    try:
        yield OPENED
    finally:
        OPENED = None


def load(skill=SKILL):
    """The installer module of a skill directory, loaded without leaving bytecode beside it."""
    spec = importlib.util.spec_from_file_location("install_factory", skill / "scripts" / "install_factory.py")
    mod = importlib.util.module_from_spec(spec)
    with mock.patch.object(sys, "dont_write_bytecode", True):
        spec.loader.exec_module(mod)
    return mod


MOD = load()


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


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


def newer(version="3.1.0", files=None, code=(), list_templates=True):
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
        self.assertEqual((found[JOB], found["factory/dashboard.html"]), ("replace", "same"))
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
        self.assertEqual(plan["installed"]["committed"]["version"], "3.0.0")
        self.assertEqual(plan["release"]["version"], "3.0.0")
        self.assertEqual((plan["retained"], plan["migrations"]), ([], []))
        self.assertTrue(all("diff" not in f for f in plan["files"]))

    def test_same_version_still_compares_by_content(self):
        repo = installed_repo()
        mod = newer("3.0.0", {"factory/bin/job": template("factory/bin/job") + b"# more\n"})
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
        self.assertEqual((plan["deny_rules"], plan["gitignore"]), ([], []))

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
                     ".gitignore", CONFIG, SETTINGS, COMMITTED, LOCAL):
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
            MOD, newer("3.0.1", list_templates=False),
            newer("3.0.0", code=[("# Job stages", "# The job stages")], list_templates=False),
            newer("3.0.0", {"factory/bin/job": b"x\n"}, list_templates=False), newer("3.0.0"),
            newer("3.0.0", {"AGENTS-factory-section.md": template("AGENTS-factory-section.md") + b"x\n"},
                  list_templates=False))]
        self.assertEqual(len(set(ids)), len(ids))
        self.assertEqual(make_plan(repo, newer("3.0.0", list_templates=False))["plan_id"], ids[0])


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
        for stage in ("needs-info", "needs-human", "merged", "rejected"):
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
        self.assertEqual(MOD.TERMINAL_STAGES, values["TERMINAL"])
        self.assertEqual(MOD.WAITING_STAGES, values["WAITING"])
        self.assertEqual(MOD.RUNNING_STAGES, stages - values["TERMINAL"] - values["WAITING"])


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

    def test_no_other_option(self):
        repo = installed_repo()
        for extra in (("--apply", "x"), ("--rollback",)):
            before = snapshot(repo)
            res = run_update(repo, SKILL, *extra)
            self.assertEqual((res.returncode, res.stdout), (2, ""))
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
                    ".claude/agent-usage.md", CONFIG, SETTINGS, COMMITTED, LOCAL):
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
            for version in ("999.0.0", "3.0.1", "3.10.0", "9" * 5000 + ".0.0"):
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
        edit_json(repo, COMMITTED, version="3.9.0")
        self.assertEqual(blocked(make_plan(repo, newer("3.10.0"))), [])
        self.assertEqual(blocked(make_plan(repo, newer("3.8.0"))), [("newer-version", COMMITTED)])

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
                       {"migrations": {}}, {"migrations": [True]}, {"migrations": ["1"]}):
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
        mod = newer("3.1.0")
        repo = installed_repo()
        changelog = mod.SKILL / "CHANGELOG.md"
        if changelog.exists():
            changelog.unlink()
        self.assertEqual(make_plan(repo, mod)["changelog"], [])
        changelog.write_text("# Changelog\n\nIntro.\n\n## 3.1.0\n\n### Part\n- é\n\n## Notes\n\nno\n\n## 3.0.1\nfix\n"
                             "\n## 3.0.1 \nno\n\n## 3.0.0\n\nfirst\n")
        first = {"version": "3.1.0", "text": "### Part\n- é"}
        second = {"version": "3.0.1", "text": "fix"}
        self.assertEqual(make_plan(repo, mod)["changelog"], [first, second])
        edit_json(repo, LOCAL, version="3.0.1")
        self.assertEqual(make_plan(repo, mod)["changelog"], [first, second])
        edit_json(repo, COMMITTED, version="3.0.1")
        self.assertEqual(make_plan(repo, mod)["changelog"], [first])
        (repo / LOCAL).unlink()
        (repo / COMMITTED).write_text('{"source": "x"}')
        third = {"version": "3.0.0", "text": "first"}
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


if __name__ == "__main__":
    unittest.main()
