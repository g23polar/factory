"""Tests for installer/update-factory/scripts/fetch_release.py, with a fake gh on PATH and no network.

Run: python3 -m unittest discover -q -s installer/update-factory/tests
"""

import argparse
import ast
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
import tarfile
import tempfile
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

SKILL = Path(__file__).resolve().parents[1]
ROOT = SKILL.parents[1]
SCRIPT = SKILL / "scripts" / "fetch_release.py"
OLD_COMMIT = "86f7e37"
REPO = "g23polar/factory"
COMMIT = "c" * 40
TAG_SHA = "a" * 40
ATTEST_FLAGS = ["--repo", REPO, "--signer-workflow", f"{REPO}/.github/workflows/release.yml",
                "--source-ref", "refs/heads/main", "--source-digest", COMMIT, "--deny-self-hosted-runners"]
MB = 1024 * 1024

# Serves the release set in its state folder and logs each call. Written with the folder's path in it.
FAKE_GH = '''import json, os, shutil, sys
from urllib.parse import parse_qs
STATE = {state!r}
args = sys.argv[1:]
with open(os.path.join(STATE, "log.jsonl"), "a") as log:
    log.write(json.dumps({{"argv": args, "cwd": os.getcwd(), "GH_REPO": os.environ.get("GH_REPO"),
                          "GH_HOST": os.environ.get("GH_HOST")}}) + "\\n")
config = json.load(open(os.path.join(STATE, "config.json")))
if args[:1] == ["api"]:
    path = args[-1]
    base = "repos/g23polar/factory/releases?"
    if path.startswith(base):
        query = parse_qs(path[len(base):])
        size, page = int(query["per_page"][0]), int(query["page"][0])
        print(json.dumps(config["releases"][(page - 1) * size:page * size]))
    elif path in config["api"]:
        print(json.dumps(config["api"][path]))
    else:
        sys.exit("gh: Not Found (HTTP 404)")
elif args[:2] == ["release", "download"]:
    source = os.path.join(STATE, "assets", args[2])
    if not os.path.isdir(source):
        sys.exit("release not found")
    for name in os.listdir(source):
        shutil.copy(os.path.join(source, name), args[args.index("--dir") + 1])
elif args[:2] == ["attestation", "verify"]:
    if config["attestation"] == "unknown":
        sys.exit('unknown command "attestation" for "gh"')
    sys.exit(config["attestation"])
else:
    sys.exit("fake gh: unexpected call")
'''


def scratch():
    return Path(os.path.realpath(tempfile.mkdtemp(prefix="ifactory-fetch-")))


def info(name, type=tarfile.REGTYPE, size=0, mode=0o644, linkname=""):
    member = tarfile.TarInfo(name)
    member.type, member.size, member.mode, member.linkname = type, size, mode, linkname
    return member


class Zeros(io.RawIOBase):
    """Reads as size zero bytes without holding them, for members past the size limits."""

    def __init__(self, size):
        self.left = size

    def readable(self):
        return True

    def readinto(self, buf):
        n = min(len(buf), self.left)
        buf[:n] = bytes(n)
        self.left -= n
        return n


def tree(version="3.0.0", commit=COMMIT, files=None):
    """The members of a good release archive: [(TarInfo, data)]; files adds or replaces by path."""
    top = f"factory-{version}"
    content = {
        "LICENSE": (b"license\n", 0o644),
        "NOTICE": (b"notice\n", 0o600),
        "installer/install-factory/VERSION": (f"{version}\n".encode(), 0o664),
        "installer/install-factory/COMMIT": (f"{commit}\n".encode(), 0o644),
        "installer/install-factory/scripts/install_factory.py": (b"print('hi')\n", 0o4775),
        "installer/update-factory/scripts/fetch_release.py": (b"pass\n", 0o755),
        **(files or {}),
    }
    members = [(info(top, tarfile.DIRTYPE, mode=0o775), None)]
    dirs = set()
    for rel, (data, mode) in sorted(content.items()):
        parts = rel.split("/")
        for i in range(1, len(parts)):
            folder = "/".join(parts[:i])
            if folder not in dirs:
                dirs.add(folder)
                members.append((info(f"{top}/{folder}", tarfile.DIRTYPE, mode=0o700), None))
        members.append((info(f"{top}/{rel}", size=len(data), mode=mode), data))
    return members


def archive(members):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz", format=tarfile.PAX_FORMAT) as tar:
        for member, data in members:
            if isinstance(data, Zeros):
                tar.addfile(member, io.BufferedReader(data))
            else:
                tar.addfile(member, io.BytesIO(data) if data is not None and member.size else None)
    return out.getvalue()


class Fake:
    """A scripted release set served by a fake gh, and a TMPDIR for the script's temp directories."""

    def __init__(self):
        self.root = scratch()
        self.state = self.root / "state"
        self.bin = self.root / "bin"
        self.tmp = self.root / "tmp"
        for folder in (self.state, self.bin, self.tmp):
            folder.mkdir()
        gh = self.bin / "gh"
        gh.write_text(f"#!{sys.executable} -I\n" + FAKE_GH.format(state=str(self.state)))
        gh.chmod(0o755)
        self.config = {"releases": [], "api": {}, "attestation": 0}

    def release(self, tag, data=None, assets=None, draft=False, prerelease=False, checksum=None, commit=COMMIT):
        """Adds a release; data is the archive, assets its asset files by name (default: the archive and .sha256)."""
        if assets is None:
            name = f"factory-{tag[1:]}.tar.gz"
            digest = hashlib.sha256(data).hexdigest()
            assets = {name: data, f"{name}.sha256": checksum if checksum is not None
                      else f"{digest}  {name}\n".encode()}
        folder = self.state / "assets" / tag
        folder.mkdir(parents=True)
        for name, content in assets.items():
            (folder / name).write_bytes(content)
        self.config["releases"].append({"tag_name": tag, "draft": draft, "prerelease": prerelease,
                                        "assets": [{"name": name} for name in assets]})
        self.ref(tag, "commit", commit)

    def ref(self, tag, type, sha):
        self.config["api"][f"repos/{REPO}/git/ref/tags/{tag}"] = {
            "ref": f"refs/tags/{tag}", "object": {"type": type, "sha": sha}}

    def run(self, *args, env=None):
        (self.state / "config.json").write_text(json.dumps(self.config))
        environ = {**os.environ, "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}", "TMPDIR": str(self.tmp),
                   **(env or {})}
        return subprocess.run([sys.executable, "-I", str(SCRIPT), *args], capture_output=True, text=True,
                              env=environ, cwd=self.root, timeout=120)

    def calls(self):
        log = self.state / "log.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def extracted(self):
        """Every path under the extract/ folders of the script's temp directories."""
        return [p for folder in self.tmp.glob("*/extract") for p in folder.rglob("*")]


class FetchTestCase(unittest.TestCase):
    def setUp(self):
        self.fake = Fake()

    def assert_ok(self, res):
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        return json.loads(res.stdout)

    def assert_fails(self, res, message):
        self.assertNotEqual(res.returncode, 0, res.stdout)
        self.assertEqual(res.stdout, "")
        self.assertEqual(len(res.stderr.strip().splitlines()), 1, res.stderr)
        self.assertNotIn("Traceback", res.stderr)
        self.assertIn(message, res.stderr)

    def assert_refused(self, res, message):
        """Fails with the message, and nothing was extracted."""
        self.assert_fails(res, message)
        self.assertEqual(self.fake.extracted(), [])


class HappyPathTest(FetchTestCase):
    def test_fetch(self):
        self.fake.release("v3.0.0", archive(tree()))
        res = self.fake.run(env={"GH_REPO": "evil/repo", "GH_HOST": "evil.example"})
        out = self.assert_ok(res)
        top = Path(out["dir"])
        self.assertEqual(out, {"version": "3.0.0", "commit": COMMIT, "dir": out["dir"]})
        self.assertTrue(top.is_absolute())
        self.assertEqual(top.name, "factory-3.0.0")
        self.assertEqual(top.parent.name, "extract")
        self.assertEqual(top.parent.parent.parent, self.fake.tmp)
        self.assertEqual(stat.S_IMODE(top.parent.parent.stat().st_mode), 0o700)

        found = {str(p.relative_to(top)): stat.S_IMODE(p.stat().st_mode) for p in top.rglob("*")}
        self.assertEqual(found, {
            "LICENSE": 0o644, "NOTICE": 0o644, "installer": 0o755,
            "installer/install-factory": 0o755, "installer/install-factory/VERSION": 0o644,
            "installer/install-factory/COMMIT": 0o644, "installer/install-factory/scripts": 0o755,
            "installer/install-factory/scripts/install_factory.py": 0o755,
            "installer/update-factory": 0o755, "installer/update-factory/scripts": 0o755,
            "installer/update-factory/scripts/fetch_release.py": 0o755})
        self.assertEqual(stat.S_IMODE(top.stat().st_mode), 0o755)
        self.assertEqual((top / "installer/install-factory/scripts/install_factory.py").read_bytes(),
                         b"print('hi')\n")

        calls = self.fake.calls()
        self.assertEqual([c["argv"][:2] for c in calls],
                         [["api", "--hostname"], ["release", "download"], ["api", "--hostname"],
                          ["attestation", "verify"]])
        work = str(top.parents[1])
        for call in calls:
            self.assertEqual((call["GH_REPO"], call["GH_HOST"], call["cwd"]), (None, "github.com", work))
            if call["argv"][0] == "api":
                self.assertEqual(call["argv"][1:3], ["--hostname", "github.com"])
                self.assertTrue(call["argv"][3].startswith(f"repos/{REPO}/"), call)
                self.assertEqual(len(call["argv"]), 4)
        download = calls[1]["argv"]
        self.assertEqual(download[:5], ["release", "download", "v3.0.0", "--repo", REPO])
        self.assertEqual(download[5:], ["--dir", f"{work}/download"])
        self.assertEqual(calls[2]["argv"][3], f"repos/{REPO}/git/ref/tags/v3.0.0")
        attest = calls[3]["argv"]
        self.assertEqual(attest, ["attestation", "verify", f"{work}/download/factory-3.0.0.tar.gz", *ATTEST_FLAGS])

    def test_annotated_tag(self):
        self.fake.release("v3.0.0", archive(tree()))
        self.fake.ref("v3.0.0", "tag", TAG_SHA)
        self.fake.config["api"][f"repos/{REPO}/git/tags/{TAG_SHA}"] = {"object": {"type": "tag", "sha": "b" * 40}}
        self.fake.config["api"][f"repos/{REPO}/git/tags/{'b' * 40}"] = {"object": {"type": "commit", "sha": COMMIT}}
        self.assertEqual(self.assert_ok(self.fake.run())["commit"], COMMIT)
        self.assertEqual(self.fake.calls()[-1]["argv"], ["attestation", "verify", self.fake.calls()[-1]["argv"][2],
                                                         *ATTEST_FLAGS])

    def test_tag_that_is_not_a_commit(self):
        self.fake.release("v3.0.0", archive(tree()))
        self.fake.ref("v3.0.0", "tree", TAG_SHA)
        self.assert_refused(self.fake.run(), "does not resolve to a commit")

    def test_annotated_tags_too_deep(self):
        self.fake.release("v3.0.0", archive(tree()))
        self.fake.ref("v3.0.0", "tag", TAG_SHA)
        self.fake.config["api"][f"repos/{REPO}/git/tags/{TAG_SHA}"] = {"object": {"type": "tag", "sha": TAG_SHA}}
        self.assert_refused(self.fake.run(), "does not resolve to a commit")

    def test_bad_ref(self):
        for ref in ({"ref": "refs/tags/v3.0.0-x", "object": {"type": "commit", "sha": COMMIT}},
                    {"ref": "refs/tags/v3.0.0", "object": {"type": "commit", "sha": "C" * 40}},
                    {"ref": "refs/tags/v3.0.0", "object": {"type": "commit", "sha": "c" * 39}},
                    [{"ref": "refs/tags/v3.0.0", "object": {"type": "commit", "sha": COMMIT}}]):
            with self.subTest(ref=ref):
                self.setUp()
                self.fake.release("v3.0.0", archive(tree()))
                self.fake.config["api"][f"repos/{REPO}/git/ref/tags/v3.0.0"] = ref
                self.assert_refused(self.fake.run(), "")

    def test_arguments_are_refused_before_gh(self):
        self.fake.release("v3.0.0", archive(tree()))
        for args in (["--skip-attestation"], ["-h"], ["v3.0.0"]):
            with self.subTest(args=args):
                self.assert_refused(self.fake.run(*args), "takes no arguments")
        self.assertEqual(self.fake.calls(), [])


class RefusalTest(FetchTestCase):
    def test_wrong_checksum(self):
        self.fake.release("v3.0.0", archive(tree()), checksum=f"{'0' * 64}  factory-3.0.0.tar.gz\n".encode())
        self.assert_refused(self.fake.run(), "does not match")

    def test_checksum_names_another_file(self):
        data = archive(tree())
        line = f"{hashlib.sha256(data).hexdigest()}  factory-3.0.1.tar.gz\n".encode()
        self.fake.release("v3.0.0", data, checksum=line)
        self.assert_refused(self.fake.run(), "names b'factory-3.0.1.tar.gz'")

    def test_malformed_checksum(self):
        data = archive(tree())
        digest = hashlib.sha256(data).hexdigest()
        for line in (f"{digest} factory-3.0.0.tar.gz\n", f"{digest.upper()}  factory-3.0.0.tar.gz\n",
                     f"{digest}  factory-3.0.0.tar.gz\n\n", f"{digest}  factory-3.0.0.tar.gz\nmore\n", ""):
            with self.subTest(line=line):
                self.setUp()
                self.fake.release("v3.0.0", data, checksum=line.encode())
                self.assert_refused(self.fake.run(), "not one line")

    def test_checksum_without_newline(self):
        data = archive(tree())
        self.fake.release("v3.0.0", data, checksum=f"{hashlib.sha256(data).hexdigest()}  factory-3.0.0.tar.gz".encode())
        self.assert_ok(self.fake.run())

    def test_attestation_fails(self):
        self.fake.release("v3.0.0", archive(tree()))
        self.fake.config["attestation"] = 1
        self.assert_refused(self.fake.run(), "gh attestation verify failed")

    def test_gh_without_attestation(self):
        self.fake.release("v3.0.0", archive(tree()))
        self.fake.config["attestation"] = "unknown"
        self.assert_refused(self.fake.run(), 'unknown command "attestation"')

    def test_missing_asset(self):
        data = archive(tree())
        self.fake.release("v3.0.0", assets={"factory-3.0.0.tar.gz": data})
        self.assert_refused(self.fake.run(), "assets are")
        self.assertEqual([c["argv"][0] for c in self.fake.calls()], ["api"])

    def test_extra_asset(self):
        data = archive(tree())
        sha = f"{hashlib.sha256(data).hexdigest()}  factory-3.0.0.tar.gz\n".encode()
        self.fake.release("v3.0.0", assets={"factory-3.0.0.tar.gz": data, "factory-3.0.0.tar.gz.sha256": sha,
                                            "install.sh": b"#!/bin/sh\n"})
        self.assert_refused(self.fake.run(), "assets are")

    def test_malformed_asset_list(self):
        for assets in ([{"name": ["factory-3.0.0.tar.gz"]}, {"name": "factory-3.0.0.tar.gz.sha256"}],
                       [{"name": {}}, {}], ["factory-3.0.0.tar.gz", "factory-3.0.0.tar.gz.sha256"], {}):
            with self.subTest(assets=assets):
                self.setUp()
                self.fake.release("v3.0.0", archive(tree()))
                self.fake.config["releases"][0]["assets"] = assets
                self.assert_refused(self.fake.run(), "asset list is malformed")

    def test_download_differs_from_the_asset_list(self):
        data = archive(tree())
        self.fake.release("v3.0.0", data)
        (self.fake.state / "assets/v3.0.0/extra").write_bytes(b"x")
        self.assert_refused(self.fake.run(), "the download holds")

    def test_malformed_tags_only(self):
        for tag in ("v3.0", "3.0.0", "v03.0.0", "v3.0.0-rc1", "v3.0.0.0", "V3.0.0", "v٣.0.0", "v3.0.0\n"):
            self.fake.config["releases"].append({"tag_name": tag, "draft": False, "prerelease": False,
                                                 "assets": []})
        self.assert_refused(self.fake.run(), "no release found")

    def test_version_differs_from_the_tag(self):
        self.fake.release("v3.0.0", archive(tree(files={"installer/install-factory/VERSION": (b"3.0.1\n", 0o644)})))
        self.assert_fails(self.fake.run(), "VERSION is not 3.0.0")

    def test_commit_differs_from_the_tag(self):
        self.fake.release("v3.0.0", archive(tree(commit="d" * 40)))
        self.assert_fails(self.fake.run(), f"COMMIT is not {COMMIT}")

    def test_malformed_version_file(self):
        self.fake.release("v3.0.0", archive(tree(files={"installer/install-factory/VERSION": (b"3.0.0\n\n", 0o644)})))
        self.assert_fails(self.fake.run(), "VERSION is not 3.0.0")

    def test_not_a_gzip(self):
        self.fake.release("v3.0.0", b"not an archive")
        self.assert_refused(self.fake.run(), "fetch_release:")

    def test_gh_missing(self):
        self.fake.release("v3.0.0", archive(tree()))
        (self.fake.bin / "gh").unlink()
        empty = scratch()
        self.assert_refused(self.fake.run(env={"PATH": str(empty)}), "fetch_release:")

    def test_bad_json(self):
        self.fake.release("v3.0.0", archive(tree()))
        self.fake.config["api"][f"repos/{REPO}/git/ref/tags/v3.0.0"] = "not an object"
        self.assert_refused(self.fake.run(), "refs/tags/v3.0.0")


class HostileArchiveTest(FetchTestCase):
    def assert_hostile(self, extra, message, version="3.0.0"):
        """The good tree with extra members after it is refused before any file is written."""
        self.fake.release(f"v{version}", archive(tree(version) + extra))
        self.assert_refused(self.fake.run(), message)
        self.assertEqual(list(self.fake.tmp.glob("*/extract")), [])

    def test_paths(self):
        for name in ("factory-3.0.0/../x", "/etc/x", "/factory-3.0.0/x", "other/x", "factory-3.0.1/x",
                     "factory-3.0.0x/y", "factory-3.0.0/a\\b", "factory-3.0.0/a\x01b", "factory-3.0.0/a\x7fb",
                     "factory-3.0.0/a\nb", "factory-3.0.0/./x", "factory-3.0.0//x", "x"):
            with self.subTest(name=name):
                self.setUp()
                self.assert_hostile([(info(name, size=1), b"x")], "archive member")

    def test_member_types(self):
        for member in (info("factory-3.0.0/link", tarfile.SYMTYPE, linkname="/etc/passwd"),
                       info("factory-3.0.0/hard", tarfile.LNKTYPE, linkname="factory-3.0.0/LICENSE"),
                       info("factory-3.0.0/fifo", tarfile.FIFOTYPE),
                       info("factory-3.0.0/dev", tarfile.CHRTYPE),
                       info("factory-3.0.0/cont", tarfile.CONTTYPE)):
            with self.subTest(type=member.type):
                self.setUp()
                self.assert_hostile([(member, None)], "not a regular file or directory")

    def test_sparse(self):
        sparse = info("factory-3.0.0/sparse", size=1)
        sparse.pax_headers = {"GNU.sparse.size": "1", "GNU.sparse.map": "0,1"}
        self.assert_hostile([(sparse, b"x")], "not a regular file or directory")

    def test_duplicates(self):
        nfc = unicodedata.normalize("NFC", "factory-3.0.0/café")
        nfd = unicodedata.normalize("NFD", nfc)
        self.assertNotEqual(nfc, nfd)
        for first, second in (("factory-3.0.0/a", "factory-3.0.0/a"), ("factory-3.0.0/a", "factory-3.0.0/A"),
                              (nfc, nfd), ("factory-3.0.0/LICENSE", "factory-3.0.0/license")):
            with self.subTest(first=first, second=second):
                self.setUp()
                extra = [] if first.endswith("LICENSE") else [(info(first, size=1), b"x")]
                self.assert_hostile(extra + [(info(second, size=1), b"y")], "duplicates")

    def test_duplicate_directory(self):
        self.assert_hostile([(info("factory-3.0.0/INSTALLER", tarfile.DIRTYPE), None)], "duplicates")

    def test_file_and_directory(self):
        self.assert_hostile([(info("factory-3.0.0/LICENSE/x", size=1), b"x")], "both a file and a directory")
        self.setUp()
        self.assert_hostile([(info("factory-3.0.0/d/x", size=1), b"x"), (info("factory-3.0.0/D", size=1), b"y")],
                            "both a file and a directory")

    def test_too_many_members(self):
        good = tree()
        extra = [(info(f"factory-3.0.0/f{i}", size=0), b"") for i in range(2001 - len(good))]
        self.fake.release("v3.0.0", archive(good + extra[:-1]))
        self.assert_ok(self.fake.run())
        self.setUp()
        self.assert_hostile(extra, "more than 2000 members")

    def test_one_member_too_large(self):
        self.assert_hostile([(info("factory-3.0.0/big", size=50 * MB + 1), Zeros(50 * MB + 1))],
                            "larger than 52428800 bytes")

    def test_total_too_large(self):
        extra = [(info(f"factory-3.0.0/big{i}", size=20 * MB), Zeros(20 * MB)) for i in range(3)]
        self.assert_hostile(extra, "larger than 52428800 bytes")


class ReleaseChoiceTest(FetchTestCase):
    def test_numeric_order(self):
        for version in ("3.9.0", "3.10.0", "3.2.0"):
            self.fake.release(f"v{version}", archive(tree(version)))
        self.assertEqual(self.assert_ok(self.fake.run())["version"], "3.10.0")
        self.assertEqual(self.fake.calls()[1]["argv"][2], "v3.10.0")

    def test_ignored(self):
        self.fake.release("v3.0.0", archive(tree()))
        self.fake.release("v4.0.0", archive(tree("4.0.0")), draft=True)
        self.fake.release("v5.0.0", archive(tree("5.0.0")), prerelease=True)
        for tag in ("v9.0.0-beta", "latest", "v10.0"):
            self.fake.config["releases"].append({"tag_name": tag, "draft": False, "prerelease": False,
                                                 "assets": []})
        self.fake.config["releases"].append({"tag_name": "v8.0.0", "assets": []})
        self.fake.config["releases"].append("v7.0.0")
        self.assertEqual(self.assert_ok(self.fake.run())["version"], "3.0.0")

    def test_every_page_is_read(self):
        for i in range(150):
            self.fake.config["releases"].append({"tag_name": "nope", "draft": False, "prerelease": False,
                                                 "assets": []})
        self.fake.release("v3.0.0", archive(tree()))
        self.assertEqual(self.assert_ok(self.fake.run())["version"], "3.0.0")
        pages = [c["argv"][3] for c in self.fake.calls() if "releases?" in c["argv"][-1]]
        self.assertEqual(pages, [f"repos/{REPO}/releases?per_page=100&page={n}" for n in (1, 2)])

    def test_no_releases(self):
        self.assert_refused(self.fake.run(), "no release found")

    def test_release_list_not_a_list(self):
        self.fake.config["releases"] = {"tag_name": "v3.0.0"}
        self.assert_refused(self.fake.run(), "")


class SourceTest(unittest.TestCase):
    def test_python_39_and_standard_library_only(self):
        source = SCRIPT.read_text()
        module = ast.parse(source, feature_version=(3, 9))
        names = set()
        for node in ast.walk(module):
            if isinstance(node, ast.Import):
                names |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                names.add(node.module.split(".")[0])
        if not hasattr(sys, "stdlib_module_names"):
            self.skipTest("needs Python 3.10+ to list the standard library")
        self.assertEqual(names - set(sys.stdlib_module_names), set())
        self.assertIn("sys.dont_write_bytecode = True", source)


# ---------- end to end: a release.py build archive, fetched, runs its update plan ----------

LINE = "A tiny test project."
ANSWERS = {"checks": [{"label": "smoke", "cmd": "test -f README.md", "limit": 60}], "project_line": LINE}


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True).stdout


def git_repo():
    repo = scratch()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    return repo


def commit_all(repo):
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "commit")
    return git(repo, "rev-parse", "HEAD").decode().strip()


def load(skill):
    spec = importlib.util.spec_from_file_location("install_factory", skill / "scripts/install_factory.py")
    mod = importlib.util.module_from_spec(spec)
    with mock.patch.object(sys, "dont_write_bytecode", True):
        spec.loader.exec_module(mod)
    return mod


def install(repo, mod):
    """Install in this process, without the slow verify step, as test_update.py does."""
    path = scratch() / "answers.json"
    path.write_text(json.dumps(ANSWERS))
    args = argparse.Namespace(repo=str(repo), answers=str(path), force=False, no_labels=True)
    with mock.patch.object(mod, "verify", lambda repo: {"policy tests": "ok"}), \
            mock.patch.object(mod, "detect_rtk", lambda: None, create=True), \
            contextlib.redirect_stdout(io.StringIO()):
        mod.cmd_install(args)
    return repo


class EndToEndTest(unittest.TestCase):
    def old_installer(self):
        tar = subprocess.run(["git", "-c", "tar.umask=0022", "archive", OLD_COMMIT, "installer/install-factory"],
                             cwd=ROOT, capture_output=True)
        if tar.returncode != 0:
            if os.environ.get("FACTORY_REQUIRE_HISTORY") == "1":
                self.fail(f"commit {OLD_COMMIT} is not in this checkout")
            self.skipTest(f"commit {OLD_COMMIT} is not in this checkout")
        folder = scratch()
        with tarfile.open(fileobj=io.BytesIO(tar.stdout)) as old:
            old.extractall(folder)
        return load(folder / "installer/install-factory")

    def build(self):
        """A release.py build archive of the working tree's tracked files plus installer/update-factory."""
        repo = git_repo()
        tracked = [p for p in git(ROOT, "ls-files", "-z").decode().split("\0") if p]
        new = [str(p.relative_to(ROOT)) for p in SKILL.rglob("*") if p.is_file() and "__pycache__" not in p.parts]
        for rel in sorted(set(tracked) | set(new)):
            if (ROOT / rel).is_file():
                (repo / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / rel, repo / rel)
        commit = commit_all(repo)
        out = scratch()
        res = subprocess.run([sys.executable, str(repo / "installer/release/release.py"), "build", commit, str(out)],
                             capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        version = (repo / "installer/install-factory/VERSION").read_text().strip()
        return version, commit, out

    def test_built_release_prints_an_update_plan(self):
        mod = self.old_installer()
        version, commit, out = self.build()
        name = f"factory-{version}.tar.gz"
        data = (out / name).read_bytes()
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            self.assertIn(f"factory-{version}/installer/update-factory/scripts/fetch_release.py", tar.getnames())

        fake = Fake()
        fake.release(f"v{version}", assets={name: data, f"{name}.sha256": (out / f"{name}.sha256").read_bytes()},
                     commit=commit)
        res = fake.run()
        self.assertEqual(res.returncode, 0, res.stderr)
        result = json.loads(res.stdout)
        self.assertEqual((result["version"], result["commit"]), (version, commit))
        top = Path(result["dir"])
        self.assertEqual((top / "installer/update-factory/scripts/fetch_release.py").read_bytes(), SCRIPT.read_bytes())

        repo = git_repo()
        (repo / "README.md").write_text("hi\n")
        commit_all(repo)
        install(repo, mod)
        res = subprocess.run([sys.executable, "-I", str(top / "installer/install-factory/scripts/install_factory.py"),
                              "update", str(repo)], capture_output=True, text=True, timeout=60)
        self.assertEqual(res.returncode, 0, res.stderr)
        plan = json.loads(res.stdout)
        self.assertRegex(plan["plan_id"], r"\A[0-9a-f]{64}\Z")
        self.assertEqual(plan["blocked_by"], [])
        self.assertEqual(plan["release"]["version"], version)


if __name__ == "__main__":
    unittest.main()
