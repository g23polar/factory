"""Tests for `install_factory.py update-skills`: refreshing install-factory/ and update-factory/ in a
skills directory. Every test runs on scratch directories, never on ~/.claude.

Run: python3 -m unittest discover -q -s ~/.claude/skills/install-factory/tests
"""

import contextlib
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import unittest
from pathlib import Path
from unittest import mock

from test_update import OLD_COMMIT, SKILL, copy_skill, load, scratch, snapshot

MOD = load()
RELEASE = MOD.load_skills_release()
KEYS = {"plan_id", "installed", "release", "changelog", "files", "retained", "blocked_by"}


def skills_dir():
    skills = scratch() / "skills"
    skills.mkdir()
    return skills


def run_main(*args, mod=MOD, check="ok"):
    """main() in this process, with the --help check replaced: (exit code, stdout, stderr)."""
    out, err, code = io.StringIO(), io.StringIO(), 0
    with mock.patch.object(mod, "check_skills", lambda root: check), contextlib.redirect_stdout(out), \
            contextlib.redirect_stderr(err):
        try:
            mod.main(["update-skills", *map(str, args)])
        except SystemExit as e:
            code = e.code
    return code, out.getvalue(), err.getvalue()


def make_plan(skills, mod=MOD):
    code, out, _ = run_main(skills, mod=mod)
    assert code == 0, code
    plan = json.loads(out)
    assert set(plan) == KEYS, plan
    assert (plan["plan_id"] is None) == bool(plan["blocked_by"]), plan
    return plan


def write_answers(answers):
    path = scratch() / "answers.json"
    path.write_text(json.dumps(answers))
    return path


def apply(skills, files=None, plan_id=None, check="ok", **extra):
    """update-skills --apply: (exit code, result JSON or None, stderr)."""
    if plan_id is None:
        plan_id = make_plan(skills)["plan_id"]
    path = write_answers({"plan_id": plan_id, "files": files or {}, **extra})
    code, out, err = run_main(skills, "--apply", path, check=check)
    return code, json.loads(out) if out.strip().startswith("{") else None, err


def rollback(skills):
    code, out, err = run_main(skills, "--rollback")
    return code, out, err


def run_skills(skills, *extra):
    """update-skills in a subprocess under python3 -I, as a downloaded release runs it."""
    return subprocess.run([sys.executable, "-I", str(SKILL / "scripts/install_factory.py"), "update-skills",
                           str(skills), *map(str, extra)], capture_output=True, text=True, timeout=120)


def installed():
    """A skills directory holding this release."""
    skills = skills_dir()
    code, _, err = apply(skills)
    assert code == 0, err
    for folder in (skills.parent / "factory-backups").iterdir():
        shutil.rmtree(folder)
    return skills


def contents(*roots):
    """path -> (mode, SHA-256 of a regular file, link target) of everything under the roots: what a
    rollback restores, without the times it can't."""
    found = {}
    for root in roots:
        for folder, dirs, names in os.walk(root):
            for path in [folder, *(os.path.join(folder, name) for name in names + dirs)]:
                st = os.lstat(path)
                data = Path(path).read_bytes() if stat.S_ISREG(st.st_mode) else b""
                link = os.readlink(path) if stat.S_ISLNK(st.st_mode) else None
                found[path] = (st.st_mode, hashlib.sha256(data).hexdigest(), link)
    return found


def classes(plan):
    return {f["path"]: f["class"] for f in plan["files"]}


def blocked(plan):
    return [(b["code"], b["path"]) for b in plan["blocked_by"]]


def backups(skills):
    folder = skills.parent / "factory-backups"
    return sorted(folder.iterdir()) if folder.exists() else []


def manifest(folder):
    return json.loads((folder / "manifest.json").read_text())


def assert_release(test, skills):
    for path, file in RELEASE.files.items():
        test.assertEqual((skills / path).read_bytes(), file.data, path)
        test.assertEqual(stat.S_IMODE(os.lstat(skills / path).st_mode), file.mode, path)


class LegacyRefreshTest(unittest.TestCase):
    def test_first_release_copy_refreshes_without_a_question(self):
        tar = subprocess.run(["git", "-c", "tar.umask=0022", "archive", OLD_COMMIT, "installer/install-factory"],
                             cwd=SKILL.parents[1], capture_output=True)
        if tar.returncode != 0:
            if os.environ.get("FACTORY_REQUIRE_HISTORY") == "1":
                self.fail(f"commit {OLD_COMMIT} is not in this checkout")
            self.skipTest(f"commit {OLD_COMMIT} is not in this checkout")
        folder = scratch()
        with tarfile.open(fileobj=io.BytesIO(tar.stdout)) as archive:
            archive.extractall(folder)
        skills = skills_dir()
        os.rename(folder / "installer/install-factory", skills / "install-factory")
        (skills / "install-factory/scripts/__pycache__").mkdir()
        (skills / "install-factory/scripts/__pycache__/x.pyc").write_bytes(b"\0bytecode")
        (skills / "install-factory/.DS_Store").write_bytes(b"finder")

        res = run_skills(skills)
        self.assertEqual(res.returncode, 0, res.stderr)
        plan = json.loads(res.stdout)
        self.assertEqual(plan["blocked_by"], [])
        self.assertRegex(plan["plan_id"], r"\A[0-9a-f]{64}\Z")
        found = classes(plan)
        self.assertNotIn("edited", found.values())
        update = {path for path in RELEASE.files if path.startswith("update-factory/")}
        self.assertTrue(update)
        self.assertEqual({path for path in found if path.startswith("update-factory/")}, update)
        self.assertEqual({found[path] for path in update}, {"new"})
        self.assertFalse([path for path in found if "__pycache__" in path or ".DS_Store" in path])
        self.assertEqual(plan["installed"], {"version": None})
        self.assertEqual([s["version"] for s in plan["changelog"]][0], RELEASE.version)
        self.assertEqual(plan["changelog"], MOD.changelog_sections({"skills": {"version": None}}))
        self.assertEqual(sorted(os.listdir(skills)), ["install-factory"])

        res = run_skills(skills, "--apply", write_answers({"plan_id": plan["plan_id"], "files": {}}))
        self.assertEqual(res.returncode, 0, res.stderr)
        result = json.loads(res.stdout)
        self.assertEqual(result["check"], "ok")
        assert_release(self, skills)
        self.assertEqual((skills / "install-factory/scripts/__pycache__/x.pyc").read_bytes(), b"\0bytecode")
        self.assertEqual((skills / "install-factory/.DS_Store").read_bytes(), b"finder")
        self.assertEqual(manifest(Path(result["backup"]))["state"], "done")
        self.assertEqual(set(classes(make_plan(skills)).values()), {"same"})


class PlanTest(unittest.TestCase):
    def test_empty_directory_is_all_new(self):
        skills = skills_dir()
        plan = make_plan(skills)
        self.assertEqual(classes(plan), {path: "new" for path in RELEASE.files})
        self.assertEqual(plan["release"]["version"], RELEASE.version)
        self.assertEqual(os.listdir(skills), [])

    def test_edited_file_needs_an_answer(self):
        skills = installed()
        (skills / "install-factory/SKILL.md").write_text("my notes\n")
        plan = make_plan(skills)
        item = next(f for f in plan["files"] if f["path"] == "install-factory/SKILL.md")
        self.assertEqual(item["class"], "edited")
        self.assertIn("--- installed/install-factory/SKILL.md\n", item["diff"])
        self.assertIn("\n-my notes\n", item["diff"])

        before = snapshot(skills.parent)
        code, _, err = apply(skills)
        self.assertEqual(code, 2)
        self.assertIn("missing-answer install-factory/SKILL.md", err)
        self.assertEqual(snapshot(skills.parent), before)

        code, result, err = apply(skills, {"install-factory/SKILL.md": "keep"})
        self.assertEqual(code, 0, err)
        self.assertEqual(result["files"], {"install-factory/SKILL.md": "kept"})
        self.assertIsNone(result["backup"])
        self.assertEqual((skills / "install-factory/SKILL.md").read_text(), "my notes\n")

        code, result, err = apply(skills, {"install-factory/SKILL.md": "replace"})
        self.assertEqual(code, 0, err)
        self.assertEqual(result["files"], {"install-factory/SKILL.md": "written"})
        self.assertEqual((skills / "install-factory/SKILL.md").read_bytes(),
                         RELEASE.files["install-factory/SKILL.md"].data)
        folder = Path(result["backup"])
        entry = manifest(folder)["paths"]["install-factory/SKILL.md"]
        self.assertEqual((folder / entry["file"]).read_text(), "my notes\n")

    def test_bad_answers(self):
        skills = installed()
        (skills / "install-factory/SKILL.md").write_text("my notes\n")
        code, _, err = apply(skills, {"install-factory/SKILL.md": "keep"}, project_line="x")
        self.assertEqual(code, 2)
        self.assertIn("bad-answers project_line: not an answers key", err)
        code, _, err = apply(skills, {"install-factory/SKILL.md": "merge", "install-factory/nope": "keep"})
        self.assertEqual(code, 2)
        self.assertIn("bad-answer install-factory/SKILL.md", err)
        self.assertIn("unknown-path install-factory/nope", err)
        self.assertEqual((skills / "install-factory/SKILL.md").read_text(), "my notes\n")

    def test_stale_plan(self):
        skills = installed()
        (skills / "install-factory/VERSION").write_text("2.0.0\n")
        before = snapshot(skills.parent)
        code, _, err = apply(skills, plan_id="0" * 64)
        self.assertEqual(code, 2)
        self.assertIn("stale-plan plan_id", err)
        self.assertEqual(snapshot(skills.parent), before)

    def test_data_file_is_replaced(self):
        skills = installed()
        (skills / "install-factory/VERSION").write_text("2.0.0\n")
        (skills / "install-factory/CHANGELOG.md").write_text("mine\n")
        plan = make_plan(skills)
        found = classes(plan)
        self.assertEqual((found["install-factory/VERSION"], found["install-factory/CHANGELOG.md"]),
                         ("replace", "replace"))
        self.assertEqual(plan["installed"], {"version": "2.0.0"})
        self.assertEqual(apply(skills)[0], 0)
        assert_release(self, skills)

    def test_unknown_file_is_left_alone(self):
        skills = installed()
        (skills / "install-factory/notes.md").write_text("keep me\n")
        (skills / "other-skill").mkdir()
        (skills / "other-skill/SKILL.md").write_text("other\n")
        (skills / "install-factory/VERSION").write_text("2.0.0\n")
        plan = make_plan(skills)
        self.assertNotIn("install-factory/notes.md", classes(plan))
        self.assertEqual(plan["retained"], [])
        code, result, err = apply(skills)
        self.assertEqual(code, 0, err)
        self.assertEqual(result["files"], {"install-factory/VERSION": "written"})
        self.assertEqual((skills / "install-factory/notes.md").read_text(), "keep me\n")
        self.assertEqual((skills / "other-skill/SKILL.md").read_text(), "other\n")

    def test_file_the_release_dropped(self):
        skills = installed()
        release = RELEASE._replace(known={**RELEASE.known, "install-factory/old.md": [MOD.sha256(b"old\n")],
                                          "install-factory/mine.md": [MOD.sha256(b"old\n")]})
        (skills / "install-factory/old.md").write_text("old\n")
        (skills / "install-factory/mine.md").write_text("edited\n")
        with mock.patch.object(MOD, "load_skills_release", lambda: release):
            plan = make_plan(skills)
            self.assertEqual(classes(plan)["install-factory/old.md"], "removed")
            self.assertNotIn("install-factory/mine.md", classes(plan))
            self.assertEqual(plan["retained"], ["install-factory/mine.md"])
            code, result, err = apply(skills)
        self.assertEqual(code, 0, err)
        self.assertEqual(result["files"], {"install-factory/old.md": "deleted"})
        self.assertFalse((skills / "install-factory/old.md").exists())
        self.assertEqual((skills / "install-factory/mine.md").read_text(), "edited\n")

    def test_newer_installed_version(self):
        skills = installed()
        (skills / "install-factory/VERSION").write_text("99.0.0\n")
        plan = make_plan(skills)
        self.assertEqual(blocked(plan), [("newer-installed", "install-factory/VERSION")])
        before = snapshot(skills.parent)
        self.assertEqual(apply(skills, plan_id="0" * 64)[0], 2)
        self.assertEqual(snapshot(skills.parent), before)

    def test_skills_directory_must_exist(self):
        missing = scratch() / "nope"
        plan = make_plan(missing)
        self.assertEqual(blocked(plan), [("bad-path", None)])
        self.assertEqual(apply(missing, plan_id="0" * 64)[0], 2)
        self.assertEqual(rollback(missing)[0], 2)
        self.assertFalse(missing.exists())
        self.assertFalse((missing.parent / "factory-backups").exists())

    def test_release_without_update_factory_is_blocked(self):
        mod = load(copy_skill(scratch() / "install-factory"))
        plan = make_plan(skills_dir(), mod=mod)
        self.assertEqual(blocked(plan), [("bad-release", "update-factory")])


class SymlinkTest(unittest.TestCase):
    def assert_refused(self, skills, path, target):
        before = snapshot(target)
        plan = make_plan(skills)
        self.assertIsNone(plan["plan_id"])
        self.assertEqual(blocked(plan), [("bad-path", path)])
        message = plan["blocked_by"][0]["message"]
        self.assertIn(path, message)
        self.assertIn("symlink", message)
        self.assertIn("source checkout", message)
        code, _, err = apply(skills, plan_id="0" * 64)
        self.assertEqual(code, 2)
        self.assertIn("symlink", err)
        self.assertEqual(snapshot(target), before)
        self.assertTrue(os.path.islink(skills / path))

    def test_symlinked_skill_directory(self):
        checkout = scratch() / "checkout"
        shutil.copytree(installed() / "install-factory", checkout)
        (checkout / "SKILL.md").write_text("work in progress\n")
        skills = skills_dir()
        os.symlink(checkout, skills / "install-factory")
        self.assert_refused(skills, "install-factory", checkout)

    def test_symlinked_file(self):
        skills = installed()
        source = scratch() / "SKILL.md"
        source.write_text("work in progress\n")
        (skills / "install-factory/SKILL.md").unlink()
        os.symlink(source, skills / "install-factory/SKILL.md")
        self.assert_refused(skills, "install-factory/SKILL.md", source.parent)

    def test_symlink_in_an_ignored_directory(self):
        skills = installed()
        target = scratch()
        (skills / "update-factory/scripts/__pycache__").mkdir()
        os.symlink(target, skills / "update-factory/scripts/__pycache__/link")
        self.assert_refused(skills, "update-factory/scripts/__pycache__/link", target)

    def test_symlinked_skills_directory_is_accepted(self):
        real = installed()
        link = scratch() / "skills"
        os.symlink(real, link)
        plan = make_plan(link)
        self.assertEqual(plan["blocked_by"], [])
        self.assertEqual(set(classes(plan).values()), {"same"})
        (real / "install-factory/VERSION").write_text("2.0.0\n")
        code, result, err = apply(link)
        self.assertEqual(code, 0, err)
        self.assertEqual(Path(result["backup"]).parent, link.parent / "factory-backups")
        self.assertEqual(backups(real), [])
        assert_release(self, real)


class ApplyTest(unittest.TestCase):
    def test_backup_location_and_rerun(self):
        skills = skills_dir()
        (skills / "other-skill").mkdir()
        code, result, err = apply(skills)
        self.assertEqual(code, 0, err)
        assert_release(self, skills)
        self.assertEqual(sorted(os.listdir(skills)), ["install-factory", "other-skill", "update-factory"])
        self.assertEqual(sorted(os.listdir(skills / "other-skill")), [])
        folder = Path(result["backup"])
        self.assertEqual(folder.parent, skills.parent / "factory-backups")
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        data = manifest(folder)
        self.assertEqual(data["state"], "done")
        self.assertEqual(set(data["paths"]), set(RELEASE.files))
        self.assertIn("update-factory", data["created_dirs"])
        self.assertEqual(set(result["files"].values()), {"written"})

        plan = make_plan(skills)
        self.assertEqual(set(classes(plan).values()), {"same"})
        before = snapshot(skills.parent)
        code, result, err = apply(skills)
        self.assertEqual(code, 0, err)
        self.assertEqual((result["backup"], result["files"]), (None, {}))
        self.assertEqual(snapshot(skills.parent), before)

    def test_failed_check_restores_everything(self):
        skills = installed()
        shutil.rmtree(skills / "update-factory")
        (skills / "install-factory/VERSION").write_text("2.0.0\n")
        os.chmod(skills / "install-factory/SKILL.md", 0o600)
        (skills / "install-factory/scripts/__pycache__").mkdir()
        (skills / "install-factory/scripts/__pycache__/x.pyc").write_bytes(b"\0bytecode")
        (skills / "install-factory/.DS_Store").write_bytes(b"finder")
        before = contents(skills)
        code, result, err = apply(skills, check="exit 1: broken")
        self.assertEqual(code, 1, err)
        self.assertIn("exit 1: broken", err)
        self.assertEqual(contents(skills), before)
        [folder] = backups(skills)
        self.assertEqual(manifest(folder)["state"], "rolled-back")
        self.assertEqual((result["rolled_back"], result["left"]), (True, []))
        self.assertEqual(result["skills"], str(skills))

    def test_real_check_runs_the_installed_installer(self):
        skills = skills_dir()
        self.assertTrue(MOD.check_skills(skills).startswith("exit 2: "))
        code, result, err = apply(skills)
        self.assertEqual(code, 0, err)
        self.assertEqual(MOD.check_skills(skills), "ok")

    def test_interrupted_apply_and_rollback(self):
        skills = installed()
        (skills / "install-factory/VERSION").write_text("2.0.0\n")
        os.remove(skills / "update-factory/scripts/fetch_release.py")
        before = contents(skills)
        real = MOD.change_path
        calls = [0]

        def change_path(*args):
            calls[0] += 1
            real(*args)
            if calls[0] == 2:
                raise KeyboardInterrupt

        def roll_back(*args):
            raise OSError("disk gone")

        with mock.patch.object(MOD, "change_path", change_path), mock.patch.object(MOD, "roll_back", roll_back):
            code, _, err = apply(skills)
        self.assertEqual(code, 3, err)
        self.assertIn("run update-skills --rollback", err)
        self.assertNotEqual(contents(skills), before)

        plan = make_plan(skills)
        [folder] = backups(skills)
        self.assertEqual(blocked(plan), [("interrupted-apply", str(folder))])
        self.assertEqual(plan["blocked_by"][0]["message"], "an update was interrupted: run update-skills --rollback")
        self.assertEqual(apply(skills, plan_id="0" * 64)[0], 2)

        code, out, err = rollback(skills)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["left"], [])
        self.assertEqual(contents(skills), before)
        self.assertEqual(manifest(folder)["state"], "rolled-back")
        self.assertEqual(rollback(skills)[1], "nothing to roll back\n")
        self.assertEqual(make_plan(skills)["blocked_by"], [])

    def test_rollback_refuses_a_path_it_does_not_manage(self):
        skills = installed()
        (skills / "install-factory/VERSION").write_text("2.0.0\n")
        with mock.patch.object(MOD, "set_state", lambda *args: None):
            code, result, err = apply(skills)
        self.assertEqual(code, 0, err)
        folder = Path(result["backup"])
        data = manifest(folder)
        data["paths"]["other-skill/SKILL.md"] = data["paths"].pop("install-factory/VERSION")
        (folder / "manifest.json").write_text(json.dumps(data))
        code, _, err = rollback(skills)
        self.assertEqual(code, 2)
        self.assertIn("bad-manifest other-skill/SKILL.md", err)


if __name__ == "__main__":
    unittest.main()
