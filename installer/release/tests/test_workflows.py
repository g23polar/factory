"""Tests for .github/workflows: what the files may contain, and the release's shell steps run with a fake gh.

Run: python3 -m unittest discover -q -s installer/release/tests
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_release import HOSTILE_VERSIONS, VERSION as VERSION_FILE, release_repo
from test_shipped_hashes import ROOT, commit_all, git

CI = (ROOT / ".github/workflows/ci.yml").read_text()
RELEASE = (ROOT / ".github/workflows/release.yml").read_text()
USES = re.compile(r"\s*(?:- )?uses: actions/(checkout|upload-artifact|download-artifact|attest-build-provenance)"
                  r"@[0-9a-f]{40} # v\d+\.\d+\.\d+")
ONLY_MAIN = "github.ref == 'refs/heads/main'"
SUITES = [f"python3 -m unittest discover -q -s {path}"
          for path in ("factory/tests", "installer/install-factory/tests", "installer/release/tests",
                       "installer/update-factory/tests")]
TOKEN = "${{ github.token }}"
PUBLISH_PERMISSIONS = {"contents": "write", "id-token": "write", "attestations": "write"}


# ---------- a parser for the YAML the workflows use; anything else is an error ----------

def scalar(text):
    text = re.sub(r"(\A|\s)#.*", "", text).strip()
    quoted = re.fullmatch(r'"([^"\\]*)"', text)
    if quoted:
        return quoted.group(1)
    if text == "{}":
        return {}
    flow = re.fullmatch(r"\[([\w./-]+(?:, [\w./-]+)*)\]", text)
    if flow:
        return flow.group(1).split(", ")
    if not text:
        return None
    if text[0] in "{}[]&*!|>'\"%@`?,-" or ": " in text or text.endswith(":"):
        raise ValueError(f"unsupported value: {text}")
    return text


def parse(text):
    """The workflow as dicts, lists and strings; ValueError on YAML outside the subset."""
    if "\t" in text or "\r" in text:
        raise ValueError("tab or carriage return")
    lines = text.split("\n")
    pos = 0

    def indent(line):
        return len(line) - len(line.lstrip(" "))

    def skip():
        nonlocal pos
        while pos < len(lines) and (not lines[pos].strip() or lines[pos].lstrip().startswith("#")):
            pos += 1
        return pos < len(lines)

    def block_scalar(parent):
        nonlocal pos
        body = []
        while pos < len(lines) and (not lines[pos].strip() or indent(lines[pos]) > parent):
            body.append(lines[pos])
            pos += 1
        while body and not body[-1].strip():
            body.pop()
        if not body:
            raise ValueError("empty block")
        depth = indent(body[0])
        if any(line.strip() and indent(line) < depth for line in body):
            raise ValueError("block indentation")
        return "".join(line[depth:] + "\n" for line in body)

    def node(depth):
        nonlocal pos
        if lines[pos][depth:].startswith("- "):
            items = []
            while skip() and indent(lines[pos]) == depth and lines[pos][depth:].startswith("- "):
                lines[pos] = " " * (depth + 2) + lines[pos][depth + 2:]
                items.append(node(depth + 2))
            return items
        result = {}
        while skip() and indent(lines[pos]) == depth:
            match = re.fullmatch(r"([A-Za-z_][\w-]*):(?: (.*))?", lines[pos][depth:])
            if not match:
                raise ValueError(f"unsupported line: {lines[pos]}")
            key, rest = match.group(1), match.group(2) or ""
            if key in result:
                raise ValueError(f"duplicate key: {key}")
            pos += 1
            if rest == "|":
                result[key] = block_scalar(depth)
                continue
            result[key] = scalar(rest)
            if result[key] is None and skip() and indent(lines[pos]) > depth:
                result[key] = node(indent(lines[pos]))
        return result

    if not skip() or indent(lines[pos]):
        raise ValueError("no top-level mapping")
    result = node(0)
    if skip():
        raise ValueError(f"unexpected indentation: {lines[pos]}")
    return result


# ---------- the rules ----------

def uses(step):
    return step.get("uses", "").split("@")[0].strip()


def strings(value):
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return [text for item in value for text in strings(item)]
    return [value] if isinstance(value, str) else []


def problems(text):
    """What breaks the rules that both workflows share."""
    found = []

    def rule(ok, message):
        if not ok:
            found.append(message)

    flow = parse(text)
    rule(flow.get("permissions") == {}, "top-level permissions")
    rule("pull_request_target" not in text, "pull_request_target")
    rule("secrets" not in text, "secrets")
    rule("env" not in flow, "top-level env")
    rule("continue-on-error" not in text, "continue-on-error")
    rule(flow.get("defaults") == {"run": {"shell": "bash"}}, "defaults")  # bash -eo pipefail
    rule(flow.get("jobs"), "no jobs")
    steps_seen = 0
    for line in text.split("\n"):
        if re.match(r"\s*(- )?uses\s*:", line):
            steps_seen += 1
            rule(USES.fullmatch(line), f"uses: {line.strip()}")
    steps_parsed = runs_parsed = 0
    for name, job in flow["jobs"].items():
        steps = job.get("steps") or []
        rule(steps, f"{name}: no steps")
        rule(job.get("timeout-minutes") == ("45" if name == "test" else "10"), f"{name}: timeout-minutes")
        rule(job.get("runs-on") == ("macos-latest" if name == "test" else "ubuntu-latest"), f"{name}: runs-on")
        want = PUBLISH_PERMISSIONS if name == "publish" else {"contents": "read"}
        rule(job.get("permissions") == want, f"{name}: permissions")
        rule(TOKEN not in strings(job.get("env", {})), f"{name}: token in the job's env")
        checkouts = [step for step in steps if uses(step) == "actions/checkout"]
        rule(len(checkouts) == (0 if name == "publish" else 1), f"{name}: checkouts")
        for step in checkouts:
            rule(step.get("with") == {"fetch-depth": "0", "persist-credentials": "false"}, f"{name}: checkout options")
        for step in steps:
            steps_parsed += "uses" in step
            rule(("uses" in step) != ("run" in step), f"{name}: step is not one of uses and run")
            if "run" in step:
                runs_parsed += 1
                rule("${{" not in step["run"], f"{name}: expression in run")
                rule("shell" not in step, f"{name}: shell")
            tokens = [text for text in strings(step) if "github.token" in text or "GITHUB_TOKEN" in text]
            gh = re.search(r"\bgh (api|release)\b", step.get("run", ""))
            rule(tokens == ([TOKEN] if gh and name == "publish" else []), f"{name}: token")
    rule(steps_parsed == steps_seen, "uses outside a step")
    rule(runs_parsed > 0, "no run steps")
    rule(text.count("contents: write") == ("publish" in flow["jobs"]), "contents: write")
    return found


def suite_problems(job, extra):
    runs = [step["run"].strip() for step in job["steps"] if "run" in step]
    found = [] if job.get("env") == {"FACTORY_REQUIRE_HISTORY": "1"} else ["FACTORY_REQUIRE_HISTORY"]
    agents = "mkdir -p .claude/agents\ncp installer/install-factory/template/claude-agents/* .claude/agents/"
    return found + ([] if runs == [agents, *SUITES, *extra] else ["test steps"])


class RulesTest(unittest.TestCase):
    def test_ci(self):
        self.assertEqual(problems(CI), [])
        flow = parse(CI)
        self.assertEqual(flow["on"], {"pull_request": None, "push": {"branches": ["main"]}})
        self.assertEqual(set(flow["jobs"]), {"test", "check-bump"})
        self.assertEqual(suite_problems(flow["jobs"]["test"], []), [])
        self.assertEqual([step["run"] for step in flow["jobs"]["check-bump"]["steps"] if "run" in step],
                         ["python3 installer/release/release.py check-bump"])
        for job in flow["jobs"].values():
            self.assertNotIn("needs", job)
            self.assertNotIn("if", job)

    def test_release(self):
        self.assertEqual(problems(RELEASE), [])
        flow = parse(RELEASE)
        self.assertEqual(flow["on"], {"push": {"branches": ["main"], "paths": ["installer/install-factory/VERSION"]},
                                      "workflow_dispatch": None})
        self.assertEqual(flow["concurrency"], {"group": "release", "cancel-in-progress": "false"})
        self.assertEqual({name: (job.get("needs"), job.get("if")) for name, job in flow["jobs"].items()},
                         {"test": (None, ONLY_MAIN), "build": ("test", ONLY_MAIN), "publish": ("build", ONLY_MAIN)})
        self.assertEqual(suite_problems(flow["jobs"]["test"],
                                           ["python3 installer/release/shipped_hashes.py --check"]), [])

    def test_publish_uses_nothing_from_the_repository(self):
        job = parse(RELEASE)["jobs"]["publish"]
        self.assertEqual([uses(step) for step in job["steps"] if "uses" in step],
                         ["actions/download-artifact", "actions/attest-build-provenance"])
        text = "\n".join(strings(job))
        for word in ("installer", "factory/", "python", "git clone", "git fetch", "release.py", ".github"):
            self.assertNotIn(word, text)

    def test_artifact_is_exactly_the_three_files(self):
        jobs = parse(RELEASE)["jobs"]
        upload = [step["with"] for step in jobs["build"]["steps"] if uses(step) == "actions/upload-artifact"]
        download = [step["with"] for step in jobs["publish"]["steps"] if uses(step) == "actions/download-artifact"]
        archive = "dist/factory-${{ steps.version.outputs.version }}.tar.gz"
        self.assertEqual([step["path"] for step in upload], [f"{archive}\n{archive}.sha256\ndist/notes.md\n"])
        self.assertEqual(upload[0]["if-no-files-found"], "error")
        self.assertEqual(download, [{"name": upload[0]["name"], "path": "dist"}])

    def test_bad_input_is_rejected(self):
        self.assertEqual(problems(RELEASE), [])
        checkout = re.search(r"actions/checkout@.*", RELEASE).group(0)
        suite = f"run: {SUITES[0]}"
        for old, new, message in (
            (checkout, "actions/checkout@v7 # v7.0.1", "uses: "),
            (checkout, checkout.split(" #")[0], "uses: "),
            (checkout, "someone/" + checkout.split("/")[1], "uses: "),
            (checkout, checkout.replace("actions/checkout", "actions/cache"), "uses: "),
            (suite, "run: echo ${{ github.ref }}", "test: expression in run"),
            (suite, "run: |\n          true\n\n          echo ${{ github.ref }}", "test: expression in run"),
            (suite, suite + "\n      - name: Extra", "test: step is not one of uses and run"),
            ("contents: read", "contents: write", "test: permissions"),
            ("contents: read", "contents: write", "contents: write"),
            ("contents: read", "contents: read\n      actions: write", "test: permissions"),
            ("attestations: write", "attestations: write\n      packages: write", "publish: permissions"),
            ("permissions: {}\n", "", "top-level permissions"),
            ("  workflow_dispatch:", "  workflow_dispatch:\n  pull_request_target:", "pull_request_target"),
            ("persist-credentials: false", "persist-credentials: true", "test: checkout options"),
            ("fetch-depth: 0", "fetch-depth: 1", "test: checkout options"),
            ("    timeout-minutes: 45\n", "    timeout-minutes: 45\n    continue-on-error: true\n",
             "continue-on-error"),
            ("    shell: bash\n", "    shell: sh\n", "defaults"),
            ("    timeout-minutes: 45\n", "", "test: timeout-minutes"),
            ("timeout-minutes: 10", "timeout-minutes: 45", "build: timeout-minutes"),
            ("      VERSION: ${{ needs", "      GH_TOKEN: ${{ github.token }}\n      VERSION: ${{ needs",
             "publish: token in the job's env"),
            ("GH_TOKEN: ${{ github.token }}", "GH_TOKEN: ${{ secrets.OTHER }}", "secrets"),
            ("          LC_ALL: C", "          LC_ALL: C\n          GH_TOKEN: ${{ github.token }}", "publish: token"),
            ("    steps:\n      - uses: actions/download", f"    steps:\n      - uses: {checkout}\n"
             "      - uses: actions/download", "publish: checkouts"),
        ):
            with self.subTest(new=new, message=message):
                self.assertIn(old, RELEASE)
                found = problems(RELEASE.replace(old, new, 1))
                self.assertTrue(any(item.startswith(message) for item in found), found)
        extra = "\n  other:\n    uses: someone/repo/.github/workflows/x.yml@main\n"
        self.assertIn("uses outside a step", problems(CI + extra))
        job = parse(CI.replace(SUITES[1], "true"))["jobs"]["test"]
        self.assertEqual(suite_problems(job, []), ["test steps"])

    def test_unsupported_yaml_is_rejected(self):
        for text in ("", "# only a comment\n", "a: {b: c}\n", "a: >\n  b\n", "a: |-\n  b\n", "a: &x b\n", "a: *x\n",
                     '"run": x\n', "a: 'x'\n", "a: b\na: c\n", "a:\tb\n", "a: b: c\n", "- a\n  b\n",
                     "a:\n  b: c\n d: e\n", "a: b\n  c: d\n", "a\n", "a: [b, [c]]\n", "? a\n: b\n", "a: |\n",
                     "a:\n  - b\n"):
            with self.subTest(text=text):
                self.assertRaises(ValueError, parse, text)

    def test_parse(self):
        text = ("# c\na:\n  - x: 1 # c\n    y: |\n      one\n\n        two\n  - x: \"2\"\n\nb: {}\nc: [d, e]\nf:\n"
                "g: it's # fine\n")
        self.assertEqual(parse(text), {"a": [{"x": "1", "y": "one\n\n  two\n"}, {"x": "2"}], "b": {}, "c": ["d", "e"],
                                       "f": None, "g": "it's"})


# ---------- running the release's shell steps ----------

FAKE_GH = f"""#!{sys.executable}
import json, os, sys
with open(os.environ["GH_LOG"], "a") as f:
    f.write(json.dumps([sys.argv[1:], os.environ.get("GH_TOKEN"), os.getcwd()]) + "\\n")
if sys.argv[1] == "api":
    sys.stdout.write(os.environ["GH_RESPONSE"])
    sys.exit(int(os.environ["GH_EXIT"]))
"""
REASONS = {200: "OK", 403: "Forbidden", 404: "Not Found", 500: "Internal Server Error"}


def response(status):
    body = '{"message": "HTTP/2.0 404 Not Found"}' if status != 404 else '{"message": "Not Found", "status": "404"}'
    return f"HTTP/2.0 {status} {REASONS.get(status, '')}\r\nContent-Type: application/json\r\n\r\n{body}"


def expand(env, values):
    """Resolves the ${{ }} expressions of an env mapping; KeyError on one that isn't in values."""
    return {k: re.sub(r"\$\{\{ (.*?) \}\}", lambda m: values[m.group(1)], v) for k, v in (env or {}).items()}


def run_steps(job, cwd, env, values):
    """Runs a job's run steps as the runner does, until one fails. Returns the results."""
    results = []
    for step in job["steps"]:
        if "run" not in step:
            continue
        script = Path(tempfile.mkdtemp(prefix="ifactory-step-")) / "step.sh"
        script.write_text(step["run"])
        res = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)], cwd=cwd, text=True,
                             capture_output=True, env={**env, **expand(job.get("env"), values),
                                                       **expand(step.get("env"), values)})
        results.append(res)
        if res.returncode:
            break
        output = re.search(r"(?m)^version=(.*)$", Path(env["GITHUB_OUTPUT"]).read_text()) \
            if "GITHUB_OUTPUT" in env else None
        if output:
            values["steps.version.outputs.version"] = output.group(1)
    return results


class PublishTest(unittest.TestCase):
    SHA = "0123456789abcdef0123456789abcdef01234567"
    ARCHIVE = "factory-1.2.3.tar.gz"
    NOTES = "- `id` $(id) \"quotes\" 'single'\n"

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="ifactory-publish-"))
        self.dist = self.work / "dist"
        self.dist.mkdir()
        (self.dist / self.ARCHIVE).write_bytes(b"archive")
        self.line = f"{hashlib.sha256(b'archive').hexdigest()}  {self.ARCHIVE}\n"
        (self.dist / f"{self.ARCHIVE}.sha256").write_text(self.line)
        (self.dist / "notes.md").write_text(self.NOTES)

    def publish(self, version="1.2.3", status=404, answer=None):
        bin_dir = Path(tempfile.mkdtemp(prefix="ifactory-bin-"))
        (bin_dir / "gh").write_text(FAKE_GH)
        (bin_dir / "gh").chmod(0o755)
        log = bin_dir / "log"
        log.touch()
        env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(bin_dir), "GH_LOG": str(log),
               "GH_RESPONSE": response(status) if answer is None else answer, "GH_EXIT": "0" if status == 200 else "1",
               "GITHUB_REPOSITORY": "owner/repo", "GITHUB_SHA": self.SHA}
        values = {"needs.build.outputs.version": version, "github.token": "the-token"}
        self.results = run_steps(parse(RELEASE)["jobs"]["publish"], self.work, env, values)
        return [json.loads(line) for line in log.read_text().splitlines()]

    def assert_stopped(self, calls, at):
        self.assertFalse([args for args, _, _ in calls if args[0] == "release"], calls)
        self.assertNotEqual(self.results[-1].returncode, 0)
        self.assertEqual(len(self.results), at)

    def test_a_404_creates_one_release(self):
        calls = self.publish()
        self.assertEqual([res.returncode for res in self.results], [0] * 4, self.results[-1].stderr)
        self.assertEqual([args for args, _, _ in calls], [
            ["api", "--include", "repos/owner/repo/git/ref/tags/v1.2.3"],
            ["release", "create", "v1.2.3", "--repo", "owner/repo", "--target", self.SHA, "--notes-file", "notes.md",
             self.ARCHIVE, f"{self.ARCHIVE}.sha256"]])
        self.assertEqual([token for _, token, _ in calls], ["the-token"] * 2)
        self.assertEqual(Path(calls[1][2]).resolve(), self.dist.resolve())

    def test_any_other_lookup_stops(self):
        for status in (200, 201, 301, 400, 401, 403, 500, 503):
            with self.subTest(status=status):
                self.assert_stopped(self.publish(status=status), at=3)

    def test_no_http_answer_stops(self):
        for answer in ("", "\n", "error connecting to api.github.com\n", "\nHTTP/2.0 404 Not Found\r\n", "404\n",
                       "HTTP/2.0 4040 X\r\n", "HTTP/2.0 500 404\r\n", '{"status": "404"}'):
            with self.subTest(answer=answer):
                self.assert_stopped(self.publish(answer=answer), at=3)

    def test_the_lookup_accepts_other_http_versions(self):
        self.publish(answer="HTTP/1.1 404\r\n\r\n")
        self.assertEqual(self.results[-1].returncode, 0, self.results[-1].stderr)

    def test_hostile_version_stops(self):
        stripped = {text.strip("\n") for text in HOSTILE_VERSIONS} - {"3.0.0"}
        for version in [*HOSTILE_VERSIONS, *sorted(stripped), "1.2.3\n", "1.2.3/../x", "1.2.3 --draft", "-1.2.3"]:
            with self.subTest(version=version):
                calls = self.publish(version=version)
                self.assert_stopped(calls, at=1)
                self.assertEqual(calls, [])

    def test_altered_archive_stops(self):
        (self.dist / self.ARCHIVE).write_bytes(b"altered")
        self.assert_stopped(self.publish(), at=2)
        (self.dist / self.ARCHIVE).unlink()
        self.assert_stopped(self.publish(), at=2)

    def test_checksum_that_is_not_one_line_for_the_archive_stops(self):
        digest = self.line.split()[0]
        (self.dist / "other").write_bytes(b"archive")
        for text in ("", self.line * 2, self.line + f"{digest}  other\n", f"{digest}  other\n" + self.line,
                     f"{digest}  other\n", self.line.rstrip("\n"), self.line + "\n", "# c\n" + self.line,
                     f"{digest}  ../dist/{self.ARCHIVE}\n", f"{digest}\n", self.line.replace("\n", "\r\n")):
            with self.subTest(text=text):
                (self.dist / f"{self.ARCHIVE}.sha256").write_bytes(text.encode())
                self.assert_stopped(self.publish(), at=2)
        (self.dist / f"{self.ARCHIVE}.sha256").unlink()
        self.assert_stopped(self.publish(), at=2)


class BuildStepsTest(unittest.TestCase):
    def setUp(self):
        self.repo = release_repo()
        (self.repo / "installer/install-factory/CHANGELOG.md").write_text("## 1.2.3\n- new\n")
        self.commit = commit_all(self.repo)
        self.origin = Path(tempfile.mkdtemp(prefix="ifactory-origin-")) / "origin.git"
        git(self.repo, "clone", "-q", "--bare", str(self.repo), str(self.origin))
        git(self.repo, "remote", "add", "origin", str(self.origin))

    def build(self):
        self.output = Path(tempfile.mkdtemp(prefix="ifactory-output-")) / "output"
        self.output.touch()
        env = {**os.environ, "GITHUB_OUTPUT": str(self.output), "GITHUB_SHA": self.commit}
        return run_steps(parse(RELEASE)["jobs"]["build"], self.repo, env, {})

    def test_builds_the_three_files(self):
        results = self.build()
        self.assertEqual([res.returncode for res in results], [0] * 3, results[-1].stderr)
        self.assertEqual(self.output.read_text(), "version=1.2.3\n")
        self.assertEqual(sorted(p.name for p in (self.repo / "dist").iterdir()),
                         ["factory-1.2.3.tar.gz", "factory-1.2.3.tar.gz.sha256", "notes.md"])

    def test_an_invalid_version_never_reaches_the_output(self):
        (self.repo / VERSION_FILE).write_text("1.2.3\nversion=6.6.6\n")
        results = self.build()
        self.assertEqual([bool(res.returncode) for res in results], [True])
        self.assertEqual(self.output.read_text(), "")

    def test_an_existing_tag_or_a_failed_lookup_stops(self):
        git(self.origin, "tag", "v1.2.3")
        self.assertEqual([bool(res.returncode) for res in self.build()], [False, True])
        git(self.repo, "remote", "set-url", "origin", str(self.origin / "missing"))
        self.assertEqual([bool(res.returncode) for res in self.build()], [False, True])

    def test_a_failed_build_stops(self):
        git(self.repo, "rm", "-q", "LICENSE")
        self.commit = commit_all(self.repo)
        self.assertEqual([bool(res.returncode) for res in self.build()], [False, False, True])


if __name__ == "__main__":
    unittest.main()
