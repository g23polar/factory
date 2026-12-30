#!/usr/bin/env python3
"""Install the software factory into a git repository.

  install_factory.py detect  <repo>
      Read-only. Prints JSON: repo state, detected stacks, proposed checks.

  install_factory.py install <repo> --answers <file.json> [--force] [--no-labels]
      Writes the factory. The answers file is produced by the install-factory skill
      after the user confirms the checks. Shape:
        {
          "checks":        [{"label": str, "cmd": str, "limit": int,          # required, non-empty
                             "lock": str}, ...],   # lock optional: a shared resource (bin/locked)
          "project_line":  str,                                               # required
          "base_branch":   str,                                               # optional, default from detect
          "concurrency":   int,                                               # optional, default 1
          "max_rounds":    int,                                               # optional, default 3
          "max_risk":      "low" | "medium" | "high",                         # optional, default "low"
          "escalate_paths": [str, ...],                                       # optional, default []
          "rtk":           bool,                                              # optional, default false
          "local_only":    bool                                               # optional, default false
        }
With local_only, the ignore lines and /factory/ and /AGENTS.md go to .git/info/exclude, not .gitignore.

Refuses a repo that already has factory/ unless --force, which rewrites the factory
files, config.json and checks.sh and keeps factory/jobs/ (job state). Use update instead.

  install_factory.py update  <repo>
      Read-only. Prints JSON: the plan for updating the installed factory to this release.
      up_to_date is true when the repo is on this release and an apply would change nothing.
      Exits 0 whenever it prints a plan; a plan that can't be applied says why in blocked_by.

  install_factory.py update  <repo> --apply <answers.json>
      Applies the plan. The answers file holds an answer for every edited file of the plan
      (a kept file may have one too: replace takes the release's content):
        {
          "plan_id":      str,                                   # the plan's plan_id
          "files":        {path: "keep" | "replace", ...},       # the section is AGENTS.md#software-factory
          "project_line": str                                    # required when intake.md is written
        }
      Backs up every file it changes under .claude/factory-backups/<stamp>/ first, and restores
      them after a failure, a signal or a failed verify. Exits 0 on success (changes uncommitted),
      2 when it refuses (nothing written), 1 when it failed and rolled back, 3 when the rollback
      left a file that something else changed.

  install_factory.py update  <repo> --rollback
      Restores the files of an interrupted apply from its backup. Same exit codes.

  install_factory.py update-skills <skills-dir>
      Read-only. Prints JSON: the plan for updating <skills-dir>/install-factory/ and
      <skills-dir>/update-factory/ to this release. Nothing else in <skills-dir> is touched. Refuses
      a symlink in either skill directory, and an installed version newer than this release.
      Exits 0 whenever it prints a plan; a plan that can't be applied says why in blocked_by.

  install_factory.py update-skills <skills-dir> --apply <answers.json>
      Applies the plan. The answers file holds an answer for every edited file of the plan:
        {
          "plan_id":      str,                                   # the plan's plan_id
          "files":        {path: "keep" | "replace", ...}        # e.g. "install-factory/SKILL.md"
        }
      Backs up every file it changes under factory-backups/<stamp>/ beside <skills-dir> first, then
      runs the refreshed install_factory.py --help, and restores the files after a failure, a signal
      or a failed check. Same exit codes as update --apply.

  install_factory.py update-skills <skills-dir> --rollback
      Restores the files of an interrupted apply from its backup. Same exit codes.
"""

import argparse
import contextlib
import datetime as dt
import difflib
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import Callable, Dict, List, NamedTuple, Optional

SKILL = Path(__file__).resolve().parents[1]
TEMPLATE = SKILL / "template"
SHIPPED_HASHES = SKILL / "shipped-hashes.json"
CHANGELOG = SKILL / "CHANGELOG.md"
VERSION = re.compile(rb"((?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2})\n?")
COMMIT = re.compile(rb"([0-9a-f]{40})\n?")
RECORD_FORMAT = 1

# Factory agents run as their own sessions in bypassPermissions (intake excepted), so the
# project's deny rules are their guard. Merged into .claude/settings.local.json; never removed.
DENY_RULES = ["Bash(rm *)", "Bash(rm:*)", "Bash(*&& rm *)", "Bash(*; rm *)", "Bash(*| xargs rm*)",
              "Bash(rmdir:*)", "Bash(unlink:*)", "Bash(find * -delete*)"]
# Added with the rtk hook (or a user-level one): keep rtk's own deletes and its raw-exec escapes out.
RTK_DENY_RULES = ["Bash(rtk find * -delete*)", "Bash(*rtk find * -delete*)", "Bash(*find * -delete*)",
                  "Bash(rtk run *)", "Bash(rtk proxy *)"]
RTK_TIMEOUT = 10
LOCK_NAME = re.compile(r"[a-z][a-z0-9-]*\Z")

# Prices copied from the reference factory's config.json, dated 2026-11-24. Update when they change.
PRICES = {
    "claude-fable-5-2": {"input": 8.0, "output": 40.0, "cache_write_5m": 10.0, "cache_write_1h": 16.0, "cache_read": 0.2},
    "claude-fable-5-1": {"input": 10.0, "output": 50.0, "cache_write_5m": 12.5, "cache_write_1h": 20.0, "cache_read": 0.25},
    "claude-opus-5-5": {"input": 4.0, "output": 20.0, "cache_write_5m": 5.0, "cache_write_1h": 8.0, "cache_read": 0.2},
    "claude-sonnet-5-5": {"input": 2.0, "output": 10.0, "cache_write_5m": 2.5, "cache_write_1h": 4.0, "cache_read": 0.2},
    "claude-haiku-5-5": {"input": 0.1, "output": 0.5, "cache_write_5m": 0.125, "cache_write_1h": 0.2, "cache_read": 0.01},
}

# Agents copied into .claude/agents/. Project agents (ios-developer, architecture, ...) are not factory agents.
FACTORY_AGENTS = ["approver", "builder", "intake", "reviewer-code", "reviewer-security",
                  "reviewer-ui", "reviewer-ux", "spec-writer"]

FACTORY_BIN = ["job", "gate", "route", "locked", "job-watch", "job-diff", "rtk-hook"]
FACTORY_SKILLS = ["factory", "catchup"]
INTAKE = ".claude/agents/intake.md"
PROJECT_PLACEHOLDER = "{{PROJECT_LINE}}"
AGENTS_SECTION = "AGENTS.md#software-factory"
AGENTS_HEADING = "## Software factory"

LABELS = {
    "factory": ("0E8A16", "Queued for the software factory"),
    "factory:needs-info": ("FBCA04", "Factory is waiting for the author"),
    "factory:needs-human": ("D93F0B", "Factory escalated this job to a human"),
    "factory:failed": ("B60205", "Factory gave up on this job"),
    "locked": ("5319E7", "A factory is working on this issue"),
}

GITIGNORE_LINES = [".claude", "CLAUDE.md", "/factory/jobs/", "/.worktrees/"]
# A local-only install keeps the whole factory out of git through the repo's own exclude file.
EXCLUDE = ".git/info/exclude"
EXCLUDE_LINES = GITIGNORE_LINES + ["/factory/", "/AGENTS.md"]
FACTORY_EXCLUDES = {"/factory/", "/factory", "factory/", "factory"}
MODES = ("committed", "local-only")

CONFIG = "factory/config.json"
SETTINGS = ".claude/settings.local.json"
COMMITTED_RECORD = "factory/install.json"
LOCAL_RECORD = ".claude/factory-install.json"
JOBS = "factory/jobs"
AGENT_LOG = ".claude/agent-usage.md"
BACKUPS = ".claude/factory-backups"

# Job stages of template/factory/bin/job.
RUNNING_STAGES = {"intake", "spec", "build", "gate", "review", "approve", "merging"}
WAITING_STAGES = {"needs-info", "needs-human", "spec-review", "paused"}
TERMINAL_STAGES = {"merged", "rejected", "failed"}

# Limits of `update` on what it compares; larger files count as edited.
MAX_FILE = 1024 * 1024
MAX_INTAKE = 64 * 1024
MAX_INTAKE_EXTRA_LINES = 20
MAX_PROJECT_LINE = 500
MAX_DIFF_PAIRS = 5_000_000
# Control, format and surrogate characters, line and paragraph separators: they can hide instructions.
HIDDEN_CATEGORIES = {"Cc", "Cf", "Cs", "Zl", "Zp"}

UPDATE_POINTER = ("to update it and keep its edits, use /update-factory or run `install_factory.py update <repo>`; "
                  "--force rewrites config.json and checks.sh")

SKIP_DIRS = {"node_modules", ".venv", "venv", "build", "dist", "target", "DerivedData",
             "vendor", "factory", ".worktrees", "__pycache__", "Pods", "Carthage"}
PLACEHOLDER = re.compile(r"<[A-Z][A-Z_]*>")


def die(msg, code=1):
    print(f"install-factory: {msg}", file=sys.stderr)
    sys.exit(code)


def git_env():
    """The environment for git: without optional locks it never refreshes an index it only reads."""
    return {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}


def run(cmd, cwd, check=False):
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=check, env=git_env())


def is_git(repo):
    return run(["git", "rev-parse", "--is-inside-work-tree"], repo).returncode == 0 and \
        run(["git", "rev-parse", "--show-toplevel"], repo).stdout.strip() == str(repo)


def default_branch(repo):
    res = run(["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], repo)
    if res.returncode == 0 and res.stdout.strip():
        return res.stdout.strip().split("/", 1)[-1]
    res = run(["git", "branch", "--show-current"], repo)
    return res.stdout.strip() or "main"


# ---------- version and commit ----------

def installer_version():
    try:
        match = VERSION.fullmatch((SKILL / "VERSION").read_bytes())
    except OSError as e:
        die(f"cannot read VERSION: {e}")
    if not match:
        die(f"{SKILL / 'VERSION'} must hold exactly X.Y.Z")
    return match.group(1).decode()


def skill_git(*args):
    """Output of a git command run in the skill directory, or None when it fails or git is missing.
    An fsmonitor hook is never run: the skill directory may be inside the repo being updated."""
    try:
        res = subprocess.run(["git", "-c", "core.fsmonitor=", *args], cwd=SKILL, capture_output=True, env=git_env())
    except OSError:
        return None
    return res.stdout if res.returncode == 0 else None


def source_commit():
    """The commit stamped by `git archive`, else HEAD of a clean checkout of this repository, else None."""
    try:
        stamped = COMMIT.fullmatch((SKILL / "COMMIT").read_bytes())
    except OSError:
        stamped = None
    if stamped:
        return stamped.group(1).decode()
    if skill_git("rev-parse", "--show-prefix") != b"installer/install-factory/\n":
        return None
    if skill_git("ls-files", "--error-unmatch", "--", "scripts/install_factory.py") is None:
        return None
    if skill_git("status", "--porcelain", "--", ".") != b"":
        return None
    head = COMMIT.fullmatch(skill_git("rev-parse", "HEAD") or b"")
    return head.group(1).decode() if head else None


# ---------- shipped files and their hashes ----------

class ShippedFile(NamedTuple):
    data: bytes
    mode: int
    record: str  # "committed" (factory/install.json) or "local" (.claude/factory-install.json)


class ShippedMatch(NamedTuple):
    """Result of is_shipped: truthy when shipped; project_line is the line found filled in, if any."""
    shipped: bool
    project_line: Optional[str] = None

    def __bool__(self):
        return self.shipped


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def installed_path(template_path):
    """Installed POSIX path (or AGENTS_SECTION) of a path under template/; None when it has no mapping."""
    if template_path == "AGENTS-factory-section.md":
        return AGENTS_SECTION
    if template_path == "factory/dashboard.html" or re.fullmatch(r"factory/(bin/[^/]+|tests/[^/]+\.py)", template_path):
        return template_path
    agent = re.fullmatch(r"claude-agents/([^/]+\.md)", template_path)
    if agent:
        return f".claude/agents/{agent.group(1)}"
    skill = re.fullmatch(r"factory-skill/([^/]+/SKILL\.md)", template_path)
    if skill:
        return f".claude/skills/{skill.group(1)}"
    return None


def shipped_files(project_line):
    """Every file an install copies: installed POSIX path -> ShippedFile, project line filled in.
    With None as the line, intake.md keeps the placeholder."""
    sources = [f"factory/bin/{name}" for name in FACTORY_BIN]
    sources += sorted(f"factory/tests/{src.name}" for src in (TEMPLATE / "factory" / "tests").glob("*.py"))
    sources += ["factory/dashboard.html"]
    sources += [f"claude-agents/{name}.md" for name in FACTORY_AGENTS]
    sources += [f"factory-skill/{skill}/SKILL.md" for skill in FACTORY_SKILLS]
    files = {}
    for source in sources:
        path = installed_path(source)
        data = filled = (TEMPLATE / source).read_bytes()
        if path == INTAKE:
            filled = data.replace(PROJECT_PLACEHOLDER.encode(), (project_line or "").strip().encode("utf-8"))
            if project_line is not None:
                data = filled
        if path.startswith(".claude/agents/"):
            assert b"{{" not in filled, f"unfilled placeholder in {path}"
        files[path] = ShippedFile(data, 0o755 if path.startswith("factory/bin/") else 0o644,
                                  "local" if path.startswith(".claude/") else "committed")
    return files


def factory_section(data):
    """The `## Software factory` section of AGENTS.md bytes, ending in one newline; None when there is none."""
    lines = data.split(b"\n")
    start = next((i for i, line in enumerate(lines) if line.rstrip() == AGENTS_HEADING.encode()), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith((b"# ", b"## "))), len(lines))
    return b"\n".join(lines[start:end]).rstrip() + b"\n"


def parse_shipped_hashes(data):
    """The shipped-hashes.json content; ValueError when it is malformed."""
    known = json.loads(data)
    if not isinstance(known, dict) or set(known) != {"format", "repo_files", "skill_files"} \
            or known["format"] != RECORD_FORMAT:
        raise ValueError("expected format 1 with repo_files and skill_files")
    for section in ("repo_files", "skill_files"):
        if not isinstance(known[section], dict):
            raise ValueError(f"{section} is not an object")
        for path, hashes in known[section].items():
            if not isinstance(hashes, list) or \
                    not all(isinstance(h, str) and re.fullmatch(r"[0-9a-f]{64}", h) for h in hashes):
                raise ValueError(f"{section}[{path!r}] is not a list of SHA-256 hashes")
    return known


def load_shipped_hashes():
    try:
        return parse_shipped_hashes(SHIPPED_HASHES.read_bytes())
    except (OSError, ValueError) as e:
        die(f"cannot read {SHIPPED_HASHES}: {e}")


def is_shipped(path, data, known):
    """Whether data was ever shipped at path. known maps path -> hashes; for AGENTS_SECTION, data is the
    factory_section. A filled-in intake.md counts, and its project line is returned in the result."""
    hashes = known.get(path, ())
    if sha256(data) in hashes:
        return ShippedMatch(True)
    if path != INTAKE or not hashes:
        return ShippedMatch(False)
    lines = data.split(b"\n")
    count = len(lines) - (lines[-1] == b"")  # a final newline ends the last line, it doesn't start another
    for size in range(1, count + 1):
        prefix = hashlib.sha256()
        for start in range(count - size + 1):
            digest = prefix.copy()
            digest.update(b"\n".join([PROJECT_PLACEHOLDER.encode(), *lines[start + size:]]))
            if digest.hexdigest() in hashes:
                block = b"\n".join(lines[start:start + size])
                return ShippedMatch(True, block.decode("utf-8", "surrogateescape"))
            prefix.update(lines[start] + b"\n")
    return ShippedMatch(False)


def write_json(path, value):
    """Write indented JSON through a temp file in the same directory, mode 0644."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json_text(value))
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def json_text(value):
    return json.dumps(value, indent=2) + "\n"


# ---------- stack detection ----------

def stack_checks(repo):
    """Propose checks by looking at the repo root and its immediate subdirectories."""
    dirs = [repo] + sorted(p for p in repo.iterdir()
                           if p.is_dir() and not p.name.startswith(".") and p.name not in SKIP_DIRS)
    checks, stacks, needs_input = [], [], []

    def add(label, cmd, limit=600):
        checks.append({"label": label, "cmd": cmd, "limit": limit})

    for d in dirs:
        rel = d.relative_to(repo)
        prefix = "" if str(rel) == "." else f"cd {shlex.quote(str(rel))} && "
        where = "" if str(rel) == "." else f" ({rel})"

        pyproject = d / "pyproject.toml"
        if pyproject.exists() or (d / "requirements.txt").exists() or (d / "setup.py").exists():
            text = pyproject.read_text() if pyproject.exists() else ""
            runner = "uv run " if (d / "uv.lock").exists() else ""
            stacks.append("python" + where)
            if "ruff" in text or (d / "ruff.toml").exists() or (d / ".ruff.toml").exists():
                add(f"python lint{where}", f"{prefix}{runner}ruff check .")
                add(f"python format{where}", f"{prefix}{runner}ruff format --check .")
            if "pytest" in text or (d / "requirements.txt").exists() and "pytest" in (d / "requirements.txt").read_text():
                add(f"python tests{where}", f"{prefix}{runner}pytest -q", 900)

        pkg = d / "package.json"
        if pkg.exists():
            try:
                scripts = json.loads(pkg.read_text()).get("scripts", {})
            except json.JSONDecodeError:
                scripts = {}
            stacks.append("node" + where)
            installer = ("npm ci" if (d / "package-lock.json").exists() else
                         "pnpm install --frozen-lockfile" if (d / "pnpm-lock.yaml").exists() else
                         "yarn install --frozen-lockfile" if (d / "yarn.lock").exists() else "npm install")
            add(f"node install{where}", f"{prefix}{installer}", 900)
            for name in ("lint", "typecheck", "test"):
                if name in scripts:
                    add(f"node {name}{where}", f"{prefix}npm run --silent {name}", 900)

        xcodeprojs = sorted(d.glob("*.xcodeproj"))
        if xcodeprojs or (d / "Package.swift").exists():
            stacks.append("swift/xcode" + where)
            if xcodeprojs:
                add(f"xcode tests{where}",
                    f"{prefix}xcodebuild test -project {xcodeprojs[0].name} -scheme <SCHEME> "
                    f"-destination '<DESTINATION>'", 900)
                needs_input.append("xcode scheme and destination")
            else:
                add(f"swift tests{where}", f"{prefix}swift test", 900)

        if (d / "Cargo.toml").exists():
            stacks.append("rust" + where)
            add(f"cargo fmt{where}", f"{prefix}cargo fmt --check")
            add(f"cargo test{where}", f"{prefix}cargo test", 900)

        if (d / "go.mod").exists():
            stacks.append("go" + where)
            add(f"go vet{where}", f"{prefix}go vet ./...")
            add(f"go test{where}", f"{prefix}go test ./...", 900)

    return stacks, checks, needs_input


# ---------- rtk ----------

def detect_rtk():
    """(absolute path, version) when rtk is on PATH and both `--version` and `gain` exit 0; else None."""
    found = shutil.which("rtk")
    if not found:
        return None
    path = str(Path(found).resolve())
    outputs = []
    for args in (["--version"], ["gain"]):
        try:
            res = subprocess.run([path, *args], capture_output=True, text=True, timeout=RTK_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if res.returncode != 0:
            return None
        outputs.append(res.stdout)
    tokens = outputs[0].split()
    return path, tokens[-1] if tokens else None


def is_rtk_hook(command):
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    return any(Path(w).name == "rtk" and words[i + 1:i + 3] == ["hook", "claude"] for i, w in enumerate(words))


def global_rtk_hook():
    """True when ~/.claude/settings{,.local}.json has a PreToolUse hook running `rtk hook claude`."""
    for name in ("settings.json", "settings.local.json"):
        try:
            settings = json.loads((Path.home() / ".claude" / name).read_text())
            entries = settings.get("hooks", {}).get("PreToolUse", [])
            commands = [h.get("command", "") for e in entries for h in e.get("hooks", [])]
        except (OSError, ValueError, AttributeError, TypeError):
            continue
        if any(isinstance(c, str) and is_rtk_hook(c) for c in commands):
            return True
    return False


# ---------- detect ----------

def cmd_detect(args):
    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        die(f"{repo} is not a directory")
    git = is_git(repo)
    origin = run(["git", "remote", "get-url", "origin"], repo).stdout.strip() if git else ""
    gh_ok = run(["gh", "auth", "status"], repo).returncode == 0
    stacks, checks, needs_input = stack_checks(repo) if git else ([], [], [])
    warnings = []
    if not git:
        warnings.append("not a git repository: run `git init` first (the factory uses git worktrees)")
    if not origin:
        warnings.append("no `origin` remote: PRs and labels need a GitHub remote")
    if not gh_ok:
        warnings.append("`gh` is not authenticated: run `gh auth login`")
    if not stacks:
        warnings.append("no known stack detected: the checks must be written by hand")
    if (repo / "factory").exists():
        warnings.append(f"factory/ already exists: {UPDATE_POINTER}; install needs --force")
    orca_running = False
    if shutil.which("orca"):
        status = run(["orca", "status", "--json"], repo)
        try:
            orca_running = json.loads(status.stdout)["result"]["app"]["running"] is True
        except (json.JSONDecodeError, KeyError, TypeError):
            orca_running = False
        if not orca_running:
            warnings.append("Orca is installed but not running: factory agents run as Orca workers; open Orca")
    else:
        warnings.append("`orca` CLI not found: factory agents run as Orca workers, so install Orca first")
    rtk = detect_rtk()
    print(json.dumps({
        "repo": str(repo),
        "is_git": git,
        "origin": origin or None,
        "gh_authenticated": gh_ok,
        "orca": {"installed": bool(shutil.which("orca")), "running": orca_running},
        "rtk": {"installed": rtk is not None, "path": rtk and rtk[0], "version": rtk and rtk[1],
                "global_hook": global_rtk_hook()},
        "base_branch": default_branch(repo) if git else "main",
        "existing_factory": (repo / "factory").exists(),
        "agents_md": (repo / "AGENTS.md").exists(),
        "claude_md": (repo / "CLAUDE.md").exists(),
        "stacks": stacks,
        "proposed_checks": checks,
        "needs_input": needs_input,
        "warnings": warnings,
    }, indent=2))


# ---------- install ----------

def validate_answers(answers):
    if not isinstance(answers.get("checks"), list) or not answers["checks"]:
        die("answers.checks must be a non-empty list")
    for c in answers["checks"]:
        for key in ("label", "cmd", "limit"):
            if key not in c:
                die(f"check {c!r} is missing {key!r}")
        if PLACEHOLDER.search(c["cmd"]):
            die(f"check {c['label']!r} still has a placeholder: {c['cmd']}")
        if "lock" in c and not LOCK_NAME.match(str(c["lock"])):
            die(f"check {c['label']!r} has a bad lock name {c['lock']!r} (lowercase letters, digits, dashes)")
    if not str(answers.get("project_line", "")).strip():
        die("answers.project_line is required (one sentence on what the project is)")
    if answers.get("max_risk", "low") not in ("low", "medium", "high"):
        die("answers.max_risk must be low, medium or high")
    if not isinstance(answers.get("rtk", False), bool):
        die("answers.rtk must be true or false")
    if not isinstance(answers.get("local_only", False), bool):
        die("answers.local_only must be true or false")


def checks_sh(checks, base_branch):
    steps = []
    for c in checks:
        label = shlex.quote(c["label"])
        cmd = shlex.quote(c["cmd"])
        if c.get("lock"):
            # Shared resource: bin/locked waits for it, then guards the run (exit 75 = busy → gate BUSY).
            steps.append(f'step {label}\n"$LOCKED" --max {int(c["limit"])} {c["lock"]} bash -c {cmd}')
        else:
            steps.append(f'step {label}\nrun_guarded {int(c["limit"])} {label} bash -c {cmd}')
    body = "\n\n".join(steps)
    return f"""#!/usr/bin/env bash
# The repo's checks. Exit 0 only when the branch is fit to review.
#
# Generated by install-factory from the repo's stack and answers. Edit freely: this is
# the repo's own check suite. The gate runs it from the main checkout with the job's
# worktree as the working directory. Keep it fast, deterministic and non-interactive.
# Every step runs under a hard kill guard (macOS has no `timeout`).
set -euo pipefail

LOGDIR="$(mktemp -d "${{TMPDIR:-/tmp}}/factory-checks.XXXXXX")"
# Steps that use a shared test resource run through bin/locked (see AGENTS.md); a lock that
# stays busy exits 75, which this script passes on and the gate reports as BUSY, not FAIL.
LOCKED="$(cd "$(dirname "$0")" && pwd)/bin/locked"

step() {{ echo; echo "== $*"; }}

# run_guarded <seconds> <label> <cmd...>: run cmd, kill its whole tree after <seconds>.
kill_tree() {{
  local pid=$1 child
  for child in $(pgrep -P "$pid" 2>/dev/null); do kill_tree "$child"; done
  kill -9 "$pid" 2>/dev/null || true
}}
run_guarded() {{
  local limit=$1 label=$2; shift 2
  "$@" &
  local pid=$! waited=0
  while kill -0 "$pid" 2>/dev/null; do
    if (( waited >= limit )); then
      echo "!! $label exceeded ${{limit}}s; killing it" >&2
      kill_tree "$pid"
      wait "$pid" 2>/dev/null || true
      return 124
    fi
    sleep 5; waited=$((waited + 5))
  done
  wait "$pid"
}}

step "factory: policy tests"
python3 -B -m unittest discover -q -s "$(dirname "$0")/tests"

{body}

echo; echo "factory/checks.sh: all checks passed"
"""


def default_config(answers, base_branch):
    return {
        "concurrency": int(answers.get("concurrency", 1)),
        "max_rounds": int(answers.get("max_rounds", 3)),
        "base_branch": answers.get("base_branch") or base_branch,
        "merge_method": "merge",
        "labels": {"queue": "factory", "needs_info": "factory:needs-info", "needs_human": "factory:needs-human",
                   "failed": "factory:failed", "locked": "locked"},
        "routing": {"low": {"code": "opus"}, "medium": {"code": "opus"}, "high": {"code": "opus"}},
        "surface_reviewers": {"ui": {"ux": "sonnet", "ui": "opus"}, "security": {"security": "opus"}},
        "protected_paths": ["factory/checks.sh", "factory/config.json", "factory/bin/*", "factory/tests/*",
                            "factory/install.json", ".rtk/**"],
        "ports": {"base": 5100, "step": 10},
        "prices_usd_per_mtok": PRICES,
        "auto_merge": {
            "max_risk": answers.get("max_risk", "low"),
            "deny_surfaces": ["security"],
            "escalate_paths": list(answers.get("escalate_paths", [])),
        },
        "autonomy": {"poll_minutes": 10, "retries": 1},
    }


def write_config(answers, base_branch):
    return json.dumps(default_config(answers, base_branch), indent=2) + "\n"


def write_shipped(repo, shipped, record):
    for path, file in shipped.items():
        if file.record == record:
            dst = repo / path
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(file.data)
            dst.chmod(file.mode)


def copy_factory_files(repo, shipped):
    write_shipped(repo, shipped, "committed")


def copy_agents(repo, shipped):
    write_shipped(repo, shipped, "local")


def ensure_agents_section(repo):
    section = (TEMPLATE / "AGENTS-factory-section.md").read_text()
    path = repo / "AGENTS.md"
    if path.exists():
        text = path.read_text()
        if AGENTS_HEADING in text:
            return "kept (section already present)"
        path.write_text(text.rstrip() + "\n\n" + section)
        return "appended section"
    path.write_text(f"# {repo.name} — rules for every agent\n\n{section}")
    return "created"


def missing_deny_rules(settings, rules):
    deny = settings.get("permissions", {}).get("deny", [])
    return [r for r in rules if r not in deny]


def ensure_deny_rules(repo, rules=DENY_RULES):
    """Merge deny rules into .claude/settings.local.json; returns those added."""
    path = repo / ".claude" / "settings.local.json"
    settings = json.loads(path.read_text()) if path.exists() else {}
    added = missing_deny_rules(settings, rules)
    settings.setdefault("permissions", {}).setdefault("deny", []).extend(added)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings, indent=2) + "\n")
    return added


def ensure_rtk_hook(repo):
    """Merge the PreToolUse entry running factory/bin/rtk-hook; never adds it twice, never removes one."""
    path = repo / ".claude" / "settings.local.json"
    settings = json.loads(path.read_text()) if path.exists() else {}
    command = shlex.quote(str(repo / "factory" / "bin" / "rtk-hook"))
    entries = settings.setdefault("hooks", {}).setdefault("PreToolUse", [])
    if not any(h.get("command") == command for e in entries for h in e.get("hooks", [])):
        entries.append({"matcher": "Bash", "hooks": [{"type": "command", "command": command}]})
    path.write_text(json.dumps(settings, indent=2) + "\n")


def wire_rtk(repo, answer):
    """Returns (status, rtk path and version or None, rtk deny rules added)."""
    rtk = detect_rtk()
    if rtk is None:
        return "absent", None, []
    if not answer:
        return "declined", None, []
    added = ensure_deny_rules(repo, RTK_DENY_RULES)
    if global_rtk_hook():
        return "already-global", None, added
    ensure_rtk_hook(repo)
    return "wired", rtk, added


def missing_gitignore(text, lines=GITIGNORE_LINES):
    present = {line.strip() for line in text.splitlines()}
    return [line for line in lines if line not in present]


def ensure_ignore_lines(path, lines):
    """Append the lines missing from an ignore file, creating it and its directory; returns those added."""
    text = path.read_text() if path.exists() else ""
    missing = missing_gitignore(text, lines)
    if missing:
        path.parent.mkdir(parents=True, exist_ok=True)
        sep = "" if not text or text.endswith("\n") else "\n"
        path.write_text(text + sep + "\n".join(missing) + "\n")
    return missing


def is_tracked(repo, path):
    return run(["git", "ls-files", "--error-unmatch", "--", path], repo).returncode == 0


def ensure_agent_log(repo, stamp, version, commit, summary):
    path = repo / ".claude" / "agent-usage.md"
    entry = (f"\n## {stamp} — Software factory installed\n\n"
             f"**Task:** install the software factory via install-factory {version} "
             f"({f'commit {commit}' if commit else 'commit unknown'}).\n\n"
             f"**Tools/skills:** install-factory skill, `install_factory.py`.\n\n"
             f"**Outcome:** {summary}\n")
    if path.exists():
        path.write_text(path.read_text().rstrip() + "\n" + entry)
    else:
        path.write_text("# Agent Usage Log\n\nComprehensive log of main-agent, subagent, and tool/skill use.\n" + entry)


def record_hashes(repo, shipped, agents_md, known):
    """(committed files, committed edited, local files): path -> SHA-256 as installed, and the edited paths."""
    hashes = {record: {path: sha256(file.data) for path, file in shipped.items() if file.record == record}
              for record in ("committed", "local")}
    committed, edited = hashes["committed"], []
    section = factory_section((repo / "AGENTS.md").read_bytes())
    if section is not None:
        committed[AGENTS_SECTION] = sha256(section)
        if agents_md.startswith("kept") and not is_shipped(AGENTS_SECTION, section, known["repo_files"]):
            edited.append(AGENTS_SECTION)
    return dict(sorted(committed.items())), edited, dict(sorted(hashes["local"].items()))


def create_labels(repo):
    results = {}
    for name, (color, desc) in LABELS.items():
        res = run(["gh", "label", "create", name, "--color", color, "--description", desc, "--force"], repo)
        results[name] = "ok" if res.returncode == 0 else res.stderr.strip() or "failed"
    return results


def verify(repo, timeout=None):
    """Each check's result: "ok" or why not. With a timeout in seconds for all of them, the check that
    exceeds it is killed and fails, and the ones after it don't run."""
    deadline = None if timeout is None else time.monotonic() + timeout
    checks = [
        ("policy tests", ["python3", "-B", "-m", "unittest", "discover", "-q", "-s", "factory/tests"]),
        ("checks.sh syntax", ["bash", "-n", "factory/checks.sh"]),
        ("job summary", ["factory/bin/job", "summary"]),
    ]
    out = {}
    for label, cmd in checks:
        # Files, not pipes: a process a check leaves behind can't keep verify() waiting for EOF.
        left = None if deadline is None else deadline - time.monotonic()
        if left is not None and left <= 0:
            out[label] = f"not run: the {timeout}s limit was reached"
            continue
        with tempfile.TemporaryFile("w+") as stdout, tempfile.TemporaryFile("w+") as stderr:
            try:
                code = subprocess.run(cmd, cwd=repo, stdout=stdout, stderr=stderr, timeout=left).returncode
            except subprocess.TimeoutExpired:
                out[label] = f"killed: exceeded the {timeout}s limit"
                continue
            stdout.seek(0)
            stderr.seek(0)
            err, text = stderr.read(), stdout.read()
        out[label] = "ok" if code == 0 else f"exit {code}: {(err or text).strip()[-300:]}"
    return out


def cmd_install(args):
    repo = Path(args.repo).resolve()
    if not is_git(repo):
        die(f"{repo} is not a git repository root (run `git init` there first)")
    answers = json.loads(Path(args.answers).read_text())
    validate_answers(answers)
    local_only = answers.get("local_only", False)
    if local_only and (os.path.islink(repo / ".git") or not os.path.isdir(repo / ".git")):
        die(f"{repo}/.git is not a directory: a local-only install writes {EXCLUDE}, so run it on a main "
            "checkout, not a submodule or a linked worktree")
    if (repo / "factory").exists():
        if not args.force:
            die(f"factory/ already exists: {UPDATE_POINTER} (factory/jobs/ is kept)")
        print(f"install-factory: warning: factory/ already exists: {UPDATE_POINTER}", file=sys.stderr)

    version = installer_version()
    known = load_shipped_hashes()
    shipped = shipped_files(answers["project_line"])
    commit = source_commit()
    base = answers.get("base_branch") or default_branch(repo)
    keep_jobs = (repo / "factory" / "jobs").exists()
    copy_factory_files(repo, shipped)
    (repo / "factory" / "config.json").write_text(write_config(answers, base))
    checks_path = repo / "factory" / "checks.sh"
    checks_path.write_text(checks_sh(answers["checks"], base))
    checks_path.chmod(0o755)
    copy_agents(repo, shipped)
    deny_added = ensure_deny_rules(repo)
    rtk_status, rtk, rtk_deny_added = wire_rtk(repo, answers.get("rtk", False))
    deny_added += rtk_deny_added
    agents_md = ensure_agents_section(repo)
    if local_only:
        added_ignores = ensure_ignore_lines(repo / EXCLUDE, EXCLUDE_LINES)
    else:
        added_ignores = ensure_ignore_lines(repo / ".gitignore", GITIGNORE_LINES)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    committed, edited, local = record_hashes(repo, shipped, agents_md, known)
    meta = {"format": RECORD_FORMAT, "version": version, "commit": commit, "installed_at": stamp}
    install_meta = {**meta, "rtk": rtk_status}
    if rtk_status == "wired":
        install_meta.update(rtk_path=rtk[0], rtk_version=rtk[1])
    install_meta["mode"] = "local-only" if local_only else "committed"
    write_json(repo / "factory" / "install.json", {**install_meta, "files": committed, "edited": edited})
    write_json(repo / ".claude" / "factory-install.json",
               {**meta, "project_line": answers["project_line"].strip(), "files": local, "edited": []})

    labels = "skipped (--no-labels)" if args.no_labels else create_labels(repo)
    checks_result = verify(repo)
    summary = f"checks: {len(answers['checks'])} steps; AGENTS.md {agents_md}; " \
              f"jobs kept: {keep_jobs}; verify: {checks_result}"
    ensure_agent_log(repo, stamp, version, commit, summary)

    written = ["factory/bin/{job,gate,route,locked,job-watch,job-diff,rtk-hook}", "factory/dashboard.html",
               "factory/tests/", "factory/config.json", "factory/checks.sh", "factory/install.json",
               ".claude/agents/ (8 factory agents)", ".claude/skills/factory/SKILL.md",
               ".claude/skills/catchup/SKILL.md", ".claude/factory-install.json", ".claude/agent-usage.md",
               ".claude/settings.local.json (deny rules)"]
    if rtk_status == "wired":
        written.append(".claude/settings.local.json (PreToolUse hook factory/bin/rtk-hook)")
    result = {
        "repo": str(repo),
        "written": written,
        "deny_rules_added": deny_added,
        "AGENTS.md": agents_md,
        "mode": install_meta["mode"],
        "jobs_kept": keep_jobs,
        "labels": labels,
        "verify": checks_result,
        "base_branch": base,
    }
    if local_only:
        result["exclude_added"] = added_ignores
        if is_tracked(repo, "AGENTS.md"):
            result["warnings"] = ["AGENTS.md is tracked by git, so its exclude line does not hide it: "
                                  "the factory section shows in git status."]
    else:
        result["gitignore_added"] = added_ignores
        result["uncommitted_next_step"] = "git add factory AGENTS.md .gitignore && git commit -m 'Add software factory'"
    if rtk_status in ("wired", "already-global"):
        result["rtk"] = rtk_status
    print(json.dumps(result, indent=2))
    if any(v != "ok" for v in checks_result.values()):
        sys.exit(1)


# ---------- update: the plan ----------

class Migration(NamedTuple):
    """A structural change to files of an installed factory, the only kind allowed to config.json or checks.sh.
    apply is pure and idempotent: path -> contents (None when absent) in, the same out."""
    number: int
    description: str
    files: List[str]
    apply: Callable[[Dict[str, Optional[bytes]]], Dict[str, Optional[bytes]]]


MIGRATIONS = []  # in order; the numbers applied are recorded in factory/install.json


class Release(NamedTuple):
    version: str
    commit: Optional[str]
    known: dict    # repo_files of shipped-hashes.json
    files: dict    # shipped_files with the placeholder unfilled
    section: bytes  # the AGENTS.md section
    digest: str    # over everything the release ships


def load_release():
    version = installer_version()
    known = load_shipped_hashes()["repo_files"]
    try:
        files = shipped_files(None)
        template = (TEMPLATE / "AGENTS-factory-section.md").read_bytes()
        section = factory_section(template)
        assert section is not None, f"no {AGENTS_HEADING!r} section in AGENTS-factory-section.md"
        assert any(path.startswith("factory/tests/") for path in files), "no factory/tests in the template"
        sources = [template, SHIPPED_HASHES.read_bytes(), Path(__file__).read_bytes()]
    except (OSError, AssertionError) as e:
        die(f"cannot read the release: {e}")
    digest = canonical_digest([version, {path: [f.mode, sha256(f.data)] for path, f in files.items()},
                               [sha256(data) for data in sources]])
    return Release(version, source_commit(), known, files, section, digest)


def canonical_digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def strict_version(value):
    """A comparable key for a strict X.Y.Z string, else None. Parts have no leading zeros."""
    if not isinstance(value, str) or value.endswith("\n") or not VERSION.fullmatch(value.encode("utf-8", "replace")):
        return None
    return tuple((len(part), part) for part in value.split("."))


def changelog_sections(installed):
    """Sections of CHANGELOG.md newer than the older of the installed versions; all when one is unknown."""
    try:
        text = CHANGELOG.read_bytes().decode("utf-8", "replace")
    except FileNotFoundError:
        return []
    except OSError as e:
        die(f"cannot read {CHANGELOG}: {e}")
    versions = [strict_version(side["version"]) for side in installed.values()]
    oldest = None if None in versions else min(versions)
    sections, body = [], None
    for line in text.split("\n"):
        if line.startswith("## "):
            body = None
            key = strict_version(line[3:])
            if key and (oldest is None or key > oldest):
                body = []
                sections.append((line[3:], body))
        elif body is not None:
            body.append(line)
    return [{"version": version, "text": "\n".join(body).strip()} for version, body in sections]


class Refused(Exception):
    """A path of the target repo can't be used; the reason is in RepoFiles.blocked."""


class FileState(NamedTuple):
    mode: int
    digest: str
    data: Optional[bytes]  # None above MAX_FILE, unless read whole


class RepoFiles:
    """Reads files of the target repo without following a symlink, and collects what blocks the update."""

    def __init__(self, repo):
        self.repo = repo
        self.blocked = []
        self.refused = set()

    def block(self, code, path, message):
        self.blocked.append({"code": code, "path": path, "message": message})

    def refuse(self, code, path, message):
        if path not in self.refused:
            self.refused.add(path)
            self.block(code, path, message)
        raise Refused

    def exists(self, path, directory=False):
        """Whether path exists; refused unless every component is a directory and the last one, unless
        directory is true, a regular file."""
        parts = path.split("/")
        for i in range(1, len(parts) + 1):
            part = "/".join(parts[:i])
            if part in self.refused:
                raise Refused
            try:
                mode = os.lstat(self.repo / part).st_mode
            except FileNotFoundError:
                return False
            except OSError as e:
                self.refuse("bad-path", "/".join(parts[:i - 1]) or ".", f"cannot be read: {e.strerror}")
            if stat.S_ISLNK(mode):
                self.refuse("bad-path", part, "is a symlink")
            if (directory or i < len(parts)) and not stat.S_ISDIR(mode):
                self.refuse("bad-path", part, "is not a directory")
            if not directory and i == len(parts) and not stat.S_ISREG(mode):
                self.refuse("bad-path", part, "is not a regular file")
        return True

    def read(self, path, whole=False, unreadable="bad-path"):
        """The FileState of path, or None when it is absent."""
        if not self.exists(path):
            return None
        digest, chunks, size = hashlib.sha256(), [], 0
        try:
            fd = os.open(self.repo / path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as f:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    self.refuse("bad-path", path, "is not a regular file")
                for chunk in iter(lambda: f.read(1 << 16), b""):
                    digest.update(chunk)
                    size += len(chunk)
                    if whole or size <= MAX_FILE:
                        chunks.append(chunk)
        except OSError as e:
            self.refuse(unreadable, path, f"cannot be read: {e.strerror}")
        return FileState(stat.S_IMODE(info.st_mode), digest.hexdigest(),
                         b"".join(chunks) if whole or size <= MAX_FILE else None)

    def check_access(self, path, directory=False):
        """For a path the update uses but the plan doesn't open."""
        try:
            if self.exists(path, directory) and not os.access(self.repo / path, os.R_OK):
                self.refuse("bad-path", path, "cannot be read")
        except Refused:
            pass

    def json_object(self, path, state, check):
        """The JSON object in a file that was read whole, or None after reporting why it is not usable."""
        try:
            value = json.loads(state.data.decode("utf-8"))
            if not isinstance(value, dict):
                raise ValueError("not an object")
            check(value)
            return value
        except (ValueError, RecursionError) as e:
            detail = "nested too deeply" if isinstance(e, RecursionError) else e
            self.block("bad-json", path, f"not usable: {detail}")
            return None


def require_type(key, ok):
    if not ok:
        raise ValueError(f"{key} has the wrong type")


def is_string_list(value):
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def check_config(config):
    require_type("prices_usd_per_mtok", isinstance(config.get("prices_usd_per_mtok", {}), dict))
    require_type("protected_paths", is_string_list(config.get("protected_paths", [])))


def check_settings(settings):
    permissions = settings.get("permissions", {})
    require_type("permissions", isinstance(permissions, dict))
    require_type("permissions.deny", is_string_list(permissions.get("deny", [])))


def is_legacy(record):
    return "format" not in record and "version" not in record


def check_record(record):
    if not is_legacy(record) and (type(record.get("format")) is not int or record["format"] != RECORD_FORMAT):
        raise ValueError(f"format is not {RECORD_FORMAT}")
    files, commit, migrations = record.get("files", {}), record.get("commit"), record.get("migrations", [])
    require_type("files", isinstance(files, dict) and is_string_list(list(files.values())))
    require_type("edited", is_string_list(record.get("edited", [])))
    declined = record.get("declined", {})
    require_type("declined", isinstance(declined, dict) and all(
        isinstance(h, str) and re.fullmatch(r"[0-9a-f]{64}", h) for h in declined.values()))
    require_type("project_line", isinstance(record.get("project_line", ""), str))
    require_type("commit", commit is None or isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit))
    require_type("migrations", isinstance(migrations, list) and all(type(n) is int for n in migrations))
    require_type("mode", record.get("mode", "committed") in MODES)


def installed_release(files, path, record, release):
    """The {"version", "commit"} a record claims; reports a version the release can't update."""
    if record is None or is_legacy(record):
        return {"version": None, "commit": None}
    version = record.get("version")
    key = strict_version(version)
    if key is None:
        files.block("bad-version", path, "the recorded version is not X.Y.Z")
        version = None
    elif key > strict_version(release.version):
        files.block("newer-version", path, f"installed by a newer release than {release.version}")
    return {"version": version, "commit": record.get("commit")}


def check_jobs(files):
    """Report every job that is running or whose stage is unknown. Opens job.json files only."""
    try:
        if not files.exists(JOBS, directory=True):
            return
        try:
            entries = sorted(os.scandir(files.repo / JOBS), key=lambda e: e.name)
        except OSError as e:
            files.refuse("bad-path", JOBS, f"cannot be read: {e.strerror}")
    except Refused:
        return
    for entry in entries:
        folder = f"{JOBS}/{entry.name}"
        if not entry.is_symlink() and not entry.is_dir(follow_symlinks=False):
            continue
        path = f"{folder}/job.json"
        try:
            state = files.read(path, whole=True, unreadable="bad-job")
        except Refused:
            continue
        if state is None:
            continue
        try:
            job = json.loads(state.data.decode("utf-8"))
            stage = job.get("stage") if isinstance(job, dict) else None
        except (ValueError, RecursionError):
            stage = None
        if not isinstance(stage, str) or stage not in RUNNING_STAGES | WAITING_STAGES | TERMINAL_STAGES:
            files.block("bad-job", path, "not a job with a known stage")
        elif stage in RUNNING_STAGES:
            files.block("job-running", path, f"the job is in stage {stage}")


def valid_project_line(line):
    return bool(line.strip()) and len(line) <= MAX_PROJECT_LINE and "{{" not in line and \
        not any(unicodedata.category(char) in HIDDEN_CATEGORIES for char in line)


def line_count(data):
    return data.count(b"\n") + (not data.endswith(b"\n"))


def match_intake(state, release):
    """is_shipped of the installed intake.md, not called above the limits that keep its search cheap."""
    if state is None or state.data is None or len(state.data) > MAX_INTAKE or \
            line_count(state.data) > line_count(release.files[INTAKE].data) + MAX_INTAKE_EXTRA_LINES:
        return ShippedMatch(False)
    return is_shipped(INTAKE, state.data, release.known)


def find_project_line(match, record):
    """(line, source). An invalid line in the installed file means none: the record isn't asked."""
    if match.project_line is not None:
        return (match.project_line, "installed") if valid_project_line(match.project_line) else (None, None)
    line = (record or {}).get("project_line", "")
    return (line, "record") if valid_project_line(line) else (None, None)


def split_lines(data):
    lines = data.decode("utf-8", "replace").split("\n")
    return [line + "\n" for line in lines[:-1]] + ([lines[-1]] if lines[-1] else [])


def unified_diff(path, old, new):
    """Unified diff of two contents. Very long ones are one hunk: difflib's search is quadratic."""
    old, new = split_lines(old), split_lines(new)
    names = f"installed/{path}", f"release/{path}"
    if len(old) * len(new) > MAX_DIFF_PAIRS:
        lines = [f"--- {names[0]}\n", f"+++ {names[1]}\n", f"@@ -1,{len(old)} +1,{len(new)} @@\n",
                 *("-" + line for line in old), *("+" + line for line in new)]
    else:
        lines = difflib.unified_diff(old, new, *names)
    return "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in lines)


def edited_reason(path, digest, records):
    recorded = [record["files"][path] for record in records if path in record.get("files", {})]
    return "edited since install" if any(h != digest for h in recorded) else "not shipped content"


def still_kept(path, digest, release_digest, records):
    """True when the last update kept this path's edit over the release content it still ships, and the
    file is unchanged since: a record lists it in `edited`, with this digest and this declined release."""
    return any(path in record.get("edited", []) and record.get("files", {}).get(path) == digest
               and record.get("declined", {}).get(path) == release_digest for record in records)


KEPT_REASON = "kept at the last update; neither it nor the release changed since"


def plan_file(path, state, file, shipped, records):
    """(class, reason) of a shipped path. file is None when no release content can be installed yet."""
    if state is None:
        if any(path in record.get("files", {}) for record in records):
            return "edited", "deleted locally"
        return "new", "not installed"
    if file is not None and state.digest == sha256(file.data) and state.mode == file.mode:
        return "same", "release content and mode"
    if file is not None and still_kept(path, state.digest, sha256(file.data), records):
        return "kept", KEPT_REASON
    if shipped:
        return "replace", "shipped content, not edited"
    return "edited", edited_reason(path, state.digest, records)


def plan_files(states, release, match, line, records):
    """(files, retained) of the plan: every candidate path that was not refused."""
    shipped_now = release.files if line is None else shipped_files(line)
    entries, retained = [], []
    for path in sorted(set(shipped_now) | set(release.known) - {AGENTS_SECTION}):
        if path not in states:
            continue
        state, file = states[path], shipped_now.get(path)
        if path == INTAKE:
            shipped = match.shipped and (match.project_line is None or line is not None)
        else:
            shipped = state is not None and state.data is not None and bool(is_shipped(path, state.data, release.known))
        if file is None:
            if shipped:
                entries.append({"path": path, "class": "removed", "reason": "no longer shipped"})
            elif state is not None:
                retained.append(path)
            continue
        # With no project line the release's intake.md can't be installed, so nothing is the same as it.
        unfilled = path == INTAKE and line is None
        cls, reason = plan_file(path, state, None if unfilled else file, shipped, records)
        entry = {"path": path, "class": cls, "reason": reason}
        if cls == "edited":
            old = b"" if state is None else state.data
            entry["diff"] = None if old is None else unified_diff(path, old, file.data)
        entries.append(entry)
    return entries, retained


def plan_agents_section(files, state, release, records):
    """The plan's entry for the AGENTS.md section; None when there is more than one."""
    data = b"" if state is None else state.data
    if sum(line.rstrip() == AGENTS_HEADING.encode() for line in data.split(b"\n")) > 1:
        files.block("agents-section", "AGENTS.md", f"more than one {AGENTS_HEADING!r} heading")
        return None
    section = factory_section(data)
    if section is None:
        return {"class": "new", "reason": "no section"}
    large = len(data) > MAX_FILE
    if section == release.section and not large:
        return {"class": "same", "reason": "release content"}
    if not large and still_kept(AGENTS_SECTION, sha256(section), sha256(release.section), records):
        return {"class": "kept", "reason": KEPT_REASON}
    if not large and is_shipped(AGENTS_SECTION, section, release.known):
        return {"class": "replace", "reason": "shipped content, not edited"}
    return {"class": "edited", "reason": edited_reason(AGENTS_SECTION, sha256(section), records),
            "diff": None if large else unified_diff("AGENTS.md", section, release.section)}


def missing_config(config, default):
    prices, protected = config.get("prices_usd_per_mtok"), config.get("protected_paths")
    return {
        "add": {key: value for key, value in default.items() if key not in config},
        "add_prices": {} if prices is None else
        {model: price for model, price in PRICES.items() if model not in prices},
        "add_protected_paths": [] if protected is None else
        [path for path in default["protected_paths"] if path not in protected],
    }


def update_paths(release):
    """Every path an update may write or delete. None comes from a record, the answers or a manifest."""
    return {*release.files, *release.known, "AGENTS.md", ".gitignore", EXCLUDE, CONFIG, SETTINGS, COMMITTED_RECORD,
            LOCAL_RECORD, *(path for migration in MIGRATIONS for path in migration.files)} - {AGENTS_SECTION}


def check_manifest(manifest):
    require_type("format", type(manifest.get("format")) is int and manifest["format"] == 1)
    require_type("state", manifest.get("state") in ("applying", "done", "rolled-back"))
    require_type("created_dirs", is_string_list(manifest.get("created_dirs")))
    paths = manifest.get("paths")
    require_type("paths", isinstance(paths, dict) and all(isinstance(item, dict) for item in paths.values()))


def find_backups(files, backups=BACKUPS):
    """{backup directory: manifest} of the backups under backups that have a manifest; reports every entry
    it can't use. A directory without manifest.json is skipped: apply writes the manifest before it changes
    anything."""
    found = {}
    try:
        if not files.exists(backups, directory=True):
            return found
        try:
            names = sorted(os.listdir(files.repo / backups))
        except OSError as e:
            files.refuse("bad-path", backups, f"cannot be read: {e.strerror}")
    except Refused:
        return found
    for name in names:
        folder = f"{backups}/{name}"
        try:
            files.exists(folder, directory=True)
            state = files.read(f"{folder}/manifest.json", whole=True, unreadable="bad-json")
        except Refused:
            continue
        if state is not None:
            manifest = files.json_object(f"{folder}/manifest.json", state, check_manifest)
            if manifest is not None:
                found[folder] = manifest
    return found


def repo_refusal(repo):
    """The (code, path, message) that stops the plan before anything in the repo is read, else None."""
    try:
        root = os.path.isdir(repo) and is_git(repo)
    except OSError:
        root = False
    if not root:
        return "not-git-root", None, "not the root of a git repository"
    dirs = [(repo / run(["git", "rev-parse", arg], repo).stdout.rstrip("\n")).resolve()
            for arg in ("--git-dir", "--git-common-dir")]
    if dirs[0] != dirs[1]:
        return "linked-worktree", None, "a linked worktree: run it on the main checkout"
    if not os.path.lexists(repo / "factory"):
        return "no-factory", "factory", "no factory is installed"
    return None


def git_dir_problem(repo):
    """Why <repo>/.git can't hold the exclude file (a symlink, or a gitdir file), else None."""
    try:
        mode = os.lstat(repo / ".git").st_mode
    except OSError as e:
        return f"cannot be read: {e.strerror}"
    if stat.S_ISLNK(mode):
        return "is a symlink"
    return None if stat.S_ISDIR(mode) else "is not a directory"


def resolve_mode(repo, committed, exclude):
    """(mode, source): the recorded mode, else local-only when nothing under factory/ is tracked and the
    exclude file ignores factory/, else committed."""
    if committed is not None and "mode" in committed:
        return committed["mode"], "record"
    tracked = run(["git", "-c", "core.fsmonitor=", "ls-files", "--", "factory"], repo)
    lines = {line.strip() for line in exclude.data.decode("utf-8", "replace").splitlines()} if exclude else set()
    if tracked.returncode == 0 and not tracked.stdout and lines & FACTORY_EXCLUDES:
        return "local-only", "detected"
    return "committed", "detected"


def is_up_to_date(plan):
    """True when both records are at the release's version and an apply would change nothing."""
    version = plan["release"]["version"]
    config = plan["config"] or {}
    section = plan["agents_section"]
    return not plan["blocked_by"] \
        and all(side["version"] == version for side in plan["installed"].values()) \
        and all(item["class"] in ("same", "kept") for item in plan["files"]) \
        and (section is None or section["class"] in ("same", "kept")) \
        and not any(config.values()) \
        and not (plan["deny_rules"] or plan["gitignore"] or plan["exclude"] or plan["migrations"])


def update_plan(repo, release, found=None):
    """The plan JSON. found, when given, receives what apply needs: the states and JSON values read."""
    files = RepoFiles(repo)
    nothing = {"version": None, "commit": None}
    plan = {"plan_id": None, "installed": {"committed": nothing, "local": nothing},
            "release": {"version": release.version, "commit": release.commit}, "mode": None, "mode_source": None,
            "changelog": [], "files": [], "config": None, "deny_rules": [], "gitignore": [], "exclude": [],
            "agents_section": None, "migrations": [],
            "project_line": {"line": None, "source": None}, "needs_project_line": True, "retained": [],
            "up_to_date": False, "blocked_by": files.blocked}
    refusal = repo_refusal(repo)
    if refusal:
        files.block(*refusal)
        plan["changelog"] = changelog_sections(plan["installed"])
        return plan

    # Everything an update could touch. Refused paths are left out of states. Without a .git directory the
    # exclude file is not read: only a local-only install needs it, and that is blocked below.
    git_dir = git_dir_problem(repo)
    json_checks = {CONFIG: check_config, SETTINGS: check_settings,
                   COMMITTED_RECORD: check_record, LOCAL_RECORD: check_record}
    states = {}
    for path in sorted(update_paths(release) - ({EXCLUDE} if git_dir else set())):
        try:
            states[path] = files.read(path, whole=path in json_checks or path in ("AGENTS.md", ".gitignore", EXCLUDE),
                                      unreadable="bad-json" if path in json_checks else "bad-path")
        except Refused:
            pass
    files.check_access(AGENT_LOG)
    for folder, manifest in find_backups(files).items():
        if manifest["state"] == "applying":
            files.block("interrupted-apply", folder, "an update was interrupted: run update --rollback")
    check_jobs(files)

    if CONFIG in states and states[CONFIG] is None:
        files.block("bad-json", CONFIG, "missing")
    values = {path: files.json_object(path, states[path], check)
              for path, check in json_checks.items() if states.get(path) is not None}
    committed, local = values.get(COMMITTED_RECORD), values.get(LOCAL_RECORD)
    records = [record for record in (committed, local) if record is not None]
    plan["installed"] = {"committed": installed_release(files, COMMITTED_RECORD, committed, release),
                         "local": installed_release(files, LOCAL_RECORD, local, release)}
    plan["changelog"] = changelog_sections(plan["installed"])
    mode, plan["mode_source"] = resolve_mode(repo, committed, states.get(EXCLUDE))
    plan["mode"] = mode
    if mode == "local-only" and git_dir:
        files.block("bad-path", ".git", f"{git_dir}: a local-only install needs a .git directory")

    match = match_intake(states.get(INTAKE), release)
    line, source = find_project_line(match, local)
    plan["project_line"] = {"line": line, "source": source}
    plan["needs_project_line"] = line is None
    plan["files"], plan["retained"] = plan_files(states, release, match, line, records)
    if "AGENTS.md" in states:
        plan["agents_section"] = plan_agents_section(files, states["AGENTS.md"], release, records)

    if values.get(CONFIG) is not None:
        plan["config"] = missing_config(values[CONFIG], default_config({}, default_branch(repo)))
    if SETTINGS in states:
        settings = values[SETTINGS] if states[SETTINGS] else {}
        if settings is not None:
            rtk = (committed or {}).get("rtk") in ("wired", "already-global")
            plan["deny_rules"] = missing_deny_rules(settings, DENY_RULES + (RTK_DENY_RULES if rtk else []))
    if mode == "local-only":
        path, key, lines = EXCLUDE, "exclude", EXCLUDE_LINES
    else:
        path, key, lines = ".gitignore", "gitignore", GITIGNORE_LINES
    if path in states:
        ignore = states[path]
        plan[key] = missing_gitignore(ignore.data.decode("utf-8", "replace") if ignore else "", lines)
    applied = (committed or {}).get("migrations", [])
    plan["migrations"] = [{"number": m.number, "description": m.description, "files": list(m.files)}
                          for m in MIGRATIONS if m.number not in applied]

    plan["up_to_date"] = is_up_to_date(plan)
    if not files.blocked:
        plan["plan_id"] = canonical_digest([release.digest, mode, {path: state and [state.mode, state.digest]
                                                                   for path, state in states.items()}])
    if found is not None:
        found.update(states=states, values=values)
    return plan


# ---------- update: apply and rollback ----------

VERIFY_TIMEOUT = 600
ANSWER_KEYS = {"plan_id", "files", "project_line"}
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


class Refusal(Exception):
    """Apply or rollback stops before it writes: (code, path, message) for each reason."""

    def __init__(self, reasons):
        super().__init__("; ".join(f"{code} {path}: {message}" for code, path, message in reasons))
        self.reasons = reasons


class Failed(Exception):
    """Apply stops before it changes the repo, for a reason that is not a refusal."""


class Interrupted(BaseException):
    pass


class Change(NamedTuple):
    data: bytes
    mode: int


class Target(NamedTuple):
    """Where an apply writes: the paths it may change under root, its backups under backup_root/backups."""
    root: Path
    allowed: set           # every path it may write or delete; none comes from a manifest
    backup_root: Path
    backups: str           # relative to backup_root
    command: str           # "update" or "update-skills", for messages
    key: str               # names root in the results: "repo" or "skills"
    absolute_backups: bool  # results name a backup by its absolute path, not relative to root

    def shown(self, folder):
        return str(self.backup_root / folder) if self.absolute_backups else folder


def repo_target(repo, release):
    return Target(repo, update_paths(release), repo, BACKUPS, "update", "repo", False)


class Work(NamedTuple):
    changes: dict       # path -> Change, or None to delete; records last
    priors: dict        # path -> FileState read whole, or None when absent
    created_dirs: list  # directories the writes create, shallowest first
    actions: dict       # path -> "written", "deleted" or "kept"
    agents_section: str
    migrations: list    # numbers run
    base: str


def shown(text):
    """Untrusted text for stderr: control and non-ASCII characters escaped."""
    return json.dumps(text)[1:-1] if isinstance(text, str) else str(text)


def blocked_reasons(files):
    return [(item["code"], item["path"], item["message"]) for item in files.blocked]


def check_path(repo, path, directory=False):
    """RepoFiles.exists for a path about to be used; a Refusal names it."""
    files = RepoFiles(repo)
    try:
        return files.exists(path, directory)
    except Refused:
        raise Refusal(blocked_reasons(files)) from None


def read_whole(repo, path):
    files = RepoFiles(repo)
    try:
        return files.read(path, whole=True)
    except Refused:
        raise Refusal(blocked_reasons(files)) from None


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def parent_dirs(path):
    parts = path.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


def make_parents(repo, path):
    """Create the missing parent directories of path one level at a time, never through a symlink."""
    for folder in parent_dirs(path):
        if not check_path(repo, folder, directory=True):
            os.mkdir(repo / folder)


def temp_name(path, tag):
    folder, _, name = path.rpartition("/")
    return f"{folder}/.{name}.{tag}" if folder else f".{name}.{tag}"


def write_path(repo, path, data, mode, tag):
    """Write a file of the repo through a temp file in its directory: fsync, chmod, os.replace."""
    make_parents(repo, path)
    check_path(repo, path)
    remove_path(repo, temp_name(path, tag))  # left by a killed run
    tmp = repo / temp_name(path, tag)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            os.fchmod(f.fileno(), mode)
        os.replace(tmp, repo / path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    fsync_dir((repo / path).parent)


def remove_path(repo, path):
    if check_path(repo, path):
        os.unlink(repo / path)
        fsync_dir((repo / path).parent)


def change_path(repo, path, change, tag):
    """One write of an apply or a rollback: change is a Change, or None to delete."""
    if change is None:
        remove_path(repo, path)
    else:
        write_path(repo, path, change.data, change.mode, tag)


@contextlib.contextmanager
def signal_handlers(handler):
    old = {signum: signal.signal(signum, handler) for signum in SIGNALS}
    try:
        yield
    finally:
        for signum, previous in old.items():
            signal.signal(signum, previous)


def raise_interrupted(signum, frame):
    raise Interrupted(f"interrupted by {signal.Signals(signum).name}")


def read_answers(path, keys=ANSWER_KEYS):
    try:
        data = Path(path).read_bytes()
    except OSError as e:
        raise Refusal([("bad-answers", shown(str(path)), f"cannot be read: {e.strerror}")]) from None
    try:
        answers = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        raise Refusal([("bad-answers", shown(str(path)), "not JSON")]) from None
    if not isinstance(answers, dict):
        raise Refusal([("bad-answers", shown(str(path)), "not a JSON object")])
    reasons = [("bad-answers", shown(key), "not an answers key") for key in sorted(set(answers) - keys)]
    if not isinstance(answers.get("plan_id"), str):
        reasons.append(("bad-answers", "plan_id", "missing or not a string"))
    if not isinstance(answers.get("files"), dict):
        reasons.append(("bad-answers", "files", "missing or not an object"))
    if "project_line" in keys and not isinstance(answers.get("project_line", ""), str):
        reasons.append(("bad-answers", "project_line", "not a string"))
    if reasons:
        raise Refusal(reasons)
    return answers


def check_answers(answers, plan, edited, kept=frozenset()):
    """edited paths need an answer; kept paths may have one (replace takes the release after all)."""
    reasons = []
    if answers["plan_id"] != plan["plan_id"]:
        reasons.append(("stale-plan", "plan_id", "differs from the plan now: make the plan again"))
    for path in sorted(edited - set(answers["files"])):
        reasons.append(("missing-answer", path, "edited: answer keep or replace"))
    for path, value in sorted(answers["files"].items()):
        if path not in edited and path not in kept:
            reasons.append(("unknown-path", shown(path), "not an edited or kept path of the plan"))
        elif value not in ("keep", "replace"):
            reasons.append(("bad-answer", path, "the answer must be keep or replace"))
    if "project_line" in answers and not valid_project_line(answers["project_line"]):
        reasons.append(("bad-project-line", "project_line",
                        f"must be one line of at most {MAX_PROJECT_LINE} characters, without control characters"))
    if reasons:
        raise Refusal(reasons)


def new_agents_md(repo, data, release):
    """AGENTS.md with the release's section: created, appended, or in place of the lines of the old one."""
    template = (TEMPLATE / "AGENTS-factory-section.md").read_bytes()
    if data is None:
        return f"# {repo.name} — rules for every agent\n\n".encode() + template
    lines = data.split(b"\n")
    start = next((i for i, line in enumerate(lines) if line.rstrip() == AGENTS_HEADING.encode()), None)
    if start is None:
        return data.rstrip() + b"\n\n" + template
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith((b"# ", b"## "))), len(lines))
    after = b"\n".join(lines[end:])
    return b"".join(line + b"\n" for line in lines[:start]) + release.section + (b"\n" + after if after else b"")


def run_migrations(repo, plan, target, states):
    """Run the pending migrations into target; the numbers run."""
    pending = {item["number"] for item in plan["migrations"]}
    numbers = []
    for migration in MIGRATIONS:
        if migration.number not in pending:
            continue
        before = {}
        for path in migration.files:
            if path in target:
                before[path] = None if target[path] is None else target[path].data
            else:
                state = read_whole(repo, path)
                before[path] = state and state.data
        try:
            after = migration.apply(dict(before))
            if not isinstance(after, dict) or set(after) - set(migration.files) or \
                    not all(data is None or isinstance(data, bytes) for data in after.values()):
                raise ValueError("it changed a path it doesn't declare, or returned something else than contents")
        except Exception as e:
            raise Failed(f"migration {migration.number} failed: {e}; nothing was written") from None
        for path, data in after.items():
            if data != before[path]:
                state = states.get(path)
                target[path] = None if data is None else Change(data, state.mode if state else 0o644)
        numbers.append(migration.number)
    return numbers


def plan_changes(repo, release, plan, found, answers, updated_at):
    """Everything apply would write, computed before anything is. Refuses what the answers don't allow."""
    states, values = found["states"], found["values"]
    section = plan["agents_section"]
    edited = {item["path"] for item in plan["files"] if item["class"] == "edited"}
    kept_now = {item["path"] for item in plan["files"] if item["class"] == "kept"}
    if section["class"] == "edited":
        edited.add(AGENTS_SECTION)
    elif section["class"] == "kept":
        kept_now.add(AGENTS_SECTION)
    check_answers(answers, plan, edited, kept_now)

    def replaced(path):
        return answers["files"].get(path) == "replace"

    intake = next((item["class"] for item in plan["files"] if item["path"] == INTAKE), None)
    writes_intake = intake in ("new", "replace") or intake in ("edited", "kept") and replaced(INTAKE)
    if writes_intake and "project_line" not in answers:
        raise Refusal([("needs-project-line", INTAKE, "intake.md is written: the answers need a project_line")])
    line = answers["project_line"] if writes_intake else plan["project_line"]["line"]
    line = line and line.strip()
    shipped = release.files if line is None else shipped_files(line)

    target, actions = {}, {}
    for item in plan["files"]:
        path, cls = item["path"], item["class"]
        if cls == "removed":
            target[path], actions[path] = None, "deleted"
        elif cls in ("new", "replace") or cls in ("edited", "kept") and replaced(path):
            target[path], actions[path] = Change(shipped[path].data, shipped[path].mode), "written"
        elif cls in ("edited", "kept"):
            actions[path] = "kept"
    agents = states["AGENTS.md"]
    if section["class"] in ("new", "replace") or section["class"] in ("edited", "kept") and replaced(AGENTS_SECTION):
        target["AGENTS.md"] = Change(new_agents_md(repo, agents and agents.data, release),
                                     agents.mode if agents else 0o644)
        agents_action = "written"
    else:
        agents_action = "kept" if section["class"] in ("edited", "kept") else "same"

    config = values[CONFIG]
    added = plan["config"]
    if any(added.values()):
        config.update(added["add"])
        if added["add_prices"]:
            config["prices_usd_per_mtok"].update(added["add_prices"])
        if added["add_protected_paths"]:
            config["protected_paths"].extend(added["add_protected_paths"])
        target[CONFIG] = Change(json_text(config).encode(), states[CONFIG].mode)
    if plan["deny_rules"]:
        settings, state = values.get(SETTINGS) or {}, states[SETTINGS]
        settings.setdefault("permissions", {}).setdefault("deny", []).extend(plan["deny_rules"])
        target[SETTINGS] = Change(json_text(settings).encode(), state.mode if state else 0o644)
    for path, lines in ((".gitignore", plan["gitignore"]), (EXCLUDE, plan["exclude"])):
        if lines:
            state = states[path]
            data = state.data if state else b""
            sep = b"" if not data or data.endswith(b"\n") else b"\n"
            target[path] = Change(data + sep + "\n".join(lines).encode() + b"\n", state.mode if state else 0o644)
    migrations = run_migrations(repo, plan, target, states)

    changes = {}
    for path, change in sorted(target.items()):
        state = states.get(path)
        if change is None and state is None or change is not None and state is not None and \
                state.digest == sha256(change.data) and state.mode == change.mode:
            continue
        changes[path] = change
    actions = {path: action for path, action in actions.items() if action == "kept" or path in changes}
    if agents_action == "written" and "AGENTS.md" not in changes:
        agents_action = "same"

    def final(path):
        if path in target:
            return target[path] and sha256(target[path].data)
        return states[path] and states[path].digest

    agents_now = target["AGENTS.md"].data if "AGENTS.md" in target else agents and agents.data
    agents_now = agents_now and factory_section(agents_now)
    kept = {path for path, action in actions.items() if action == "kept"}
    if agents_action == "kept":
        kept.add(AGENTS_SECTION)

    def record(scope, old, updated):
        """A record after the update. A kept file that is missing gets the release's hash: still edited."""
        value = {"format": RECORD_FORMAT, "version": release.version, "commit": release.commit}
        carried = ("installed_at", "rtk", "rtk_path", "rtk_version") if scope == "committed" else ("installed_at",)
        value.update((key, old[key]) for key in carried if key in old)
        if scope == "committed":
            value["mode"] = plan["mode"]
        if updated is not None:
            value["updated_at"] = updated
        if scope == "local" and line is not None:
            value["project_line"] = line
        hashes = {path: final(path) or sha256(file.data) for path, file in shipped.items() if file.record == scope}
        if scope == "committed" and agents_now is not None:
            hashes[AGENTS_SECTION] = sha256(agents_now)
        value["files"] = dict(sorted(hashes.items()))
        value["edited"] = sorted(path for path in kept if path in hashes)
        declined = {path: sha256(shipped[path].data) for path in value["edited"] if path in shipped}
        if AGENTS_SECTION in value["edited"]:
            declined[AGENTS_SECTION] = sha256(release.section)
        if declined:
            value["declined"] = dict(sorted(declined.items()))
        if scope == "committed":
            value["migrations"] = old.get("migrations", []) + migrations
        return value

    # A record is written only when more than its timestamp would change.
    for path, scope in ((COMMITTED_RECORD, "committed"), (LOCAL_RECORD, "local")):
        old, state = values.get(path) or {}, states[path]
        held = record(scope, old, old.get("updated_at"))
        if "migrations" in held and not held["migrations"] and "migrations" not in old:
            del held["migrations"]
        if state is None or json_text(held).encode() != state.data:
            changes[path] = Change(json_text(record(scope, old, updated_at)).encode(), state.mode if state else 0o644)

    priors, created_dirs = read_priors(repo, changes, states)
    base = config.get("base_branch")
    return Work(changes, priors, created_dirs, actions, agents_action, migrations,
                base if isinstance(base, str) and base else default_branch(repo))


def read_priors(repo, changes, states):
    """(priors, created_dirs) of the changes: each path read whole, refused when it changed since the plan."""
    priors, created_dirs = {}, []
    for path, change in changes.items():
        prior, state = read_whole(repo, path), states.get(path)
        if (prior and (prior.digest, prior.mode)) != (state and (state.digest, state.mode)):
            raise Refusal([("changed", path, "changed since the plan was made: make the plan again")])
        priors[path] = prior
        if change is not None:
            for folder in parent_dirs(path):
                if folder not in created_dirs and not check_path(repo, folder, directory=True):
                    created_dirs.append(folder)
    return priors, created_dirs


def make_backup(target, version, stamp, work):
    """The backup directory and its manifest, fsynced: the prior content of every path apply changes."""
    root, backups = target.backup_root, target.backups
    for folder in [*parent_dirs(backups), backups]:
        if not check_path(root, folder, directory=True):
            os.mkdir(root / folder, 0o700 if folder == backups else 0o777)
    name, n = stamp, 1
    while True:
        folder = f"{backups}/{name}"
        check_path(root, backups, directory=True)
        try:
            os.mkdir(root / folder, 0o700)
            break
        except FileExistsError:
            n += 1
            name = f"{stamp}-{n}"
    fsync_dir(root / backups)
    write_path(root, f"{folder}/.gitignore", b"*\n", 0o600, "tmp")
    paths = {}
    for number, (path, change) in enumerate(work.changes.items(), 1):
        prior = work.priors[path]
        file = None
        if prior is not None:
            file = f"{number:04d}"
            write_path(root, f"{folder}/{file}", prior.data, 0o600, "tmp")
        paths[path] = {"existed": prior is not None, "mode": prior and prior.mode, "file": file,
                       "sha256": prior and prior.digest, "new_sha256": change and sha256(change.data),
                       "new_mode": change and change.mode}
    manifest = {"format": 1, "state": "applying", "release": version,
                "created_dirs": work.created_dirs, "paths": paths}
    write_path(root, f"{folder}/manifest.json", json_text(manifest).encode(), 0o600, "tmp")
    return folder, manifest


def set_state(repo, folder, manifest, state):
    manifest["state"] = state
    write_path(repo, f"{folder}/manifest.json", json_text(manifest).encode(), 0o600, "tmp")


def is_hash(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def is_mode(value):
    return type(value) is int and 0 <= value <= 0o777


def checked_backup(target, folder, manifest):
    """The prior contents of a backup by path, after checking that the manifest names only paths the target
    allows and that each numbered file still has its recorded hash. Refuses anything else."""
    allowed = target.allowed
    dirs = {folder for path in allowed for folder in parent_dirs(path)}
    reasons = [("bad-manifest", shown(d), "not a directory an update creates")
               for d in manifest["created_dirs"] if d not in dirs]
    priors = {}
    for path, item in manifest["paths"].items():
        if path not in allowed:
            reasons.append(("bad-manifest", shown(path), "not a path an update writes"))
            continue
        existed, file = item.get("existed"), item.get("file")
        new = item.get("new_sha256")
        shape = isinstance(existed, bool) and (new is None and item.get("new_mode") is None or
                                               is_hash(new) and is_mode(item.get("new_mode")))
        if existed:
            shape = shape and isinstance(file, str) and re.fullmatch(r"[0-9]{4,}", file) is not None and \
                is_hash(item.get("sha256")) and is_mode(item.get("mode"))
        else:
            shape = shape and file is None and item.get("sha256") is None and item.get("mode") is None
        if not shape:
            reasons.append(("bad-manifest", path, "not a backup entry"))
            continue
        try:
            check_path(target.root, path)
            if existed:
                state = read_whole(target.backup_root, f"{folder}/{file}")
                if state is None or state.digest != item["sha256"]:
                    reasons.append(("bad-backup", target.shown(f"{folder}/{file}"),
                                    f"missing or not the backup of {path}"))
                    continue
                priors[path] = state.data
        except Refusal as e:
            reasons.extend(e.reasons)
    if reasons:
        raise Refusal(reasons)
    return priors


def roll_back(target, folder, manifest):
    """Restore every path of the manifest that holds what apply wrote; the paths left alone because
    something else changed them. Removes the directories apply created when empty."""
    repo = target.root
    priors = checked_backup(target, folder, manifest)
    name = folder.rsplit("/", 1)[1]
    left = []
    with signal_handlers(signal.SIG_IGN):
        for path, item in reversed(manifest["paths"].items()):
            for tag in (f"factory-update-{name}", f"factory-rollback-{name}"):
                with contextlib.suppress(Refusal):
                    remove_path(repo, temp_name(path, tag))
            try:
                state = RepoFiles(repo).read(path)
            except Refused:
                left.append(path)
                continue
            now = state and (state.digest, state.mode)
            written = item["new_sha256"] and (item["new_sha256"], item["new_mode"])
            if now == written or now is None and written is not None:
                change = Change(priors[path], item["mode"]) if item["existed"] else None
                try:
                    change_path(repo, path, change, f"factory-rollback-{name}")
                except Refusal:
                    left.append(path)
            elif (now and now[0]) != item["sha256"]:
                left.append(path)
        for created in sorted(manifest["created_dirs"], key=lambda d: d.count("/"), reverse=True):
            with contextlib.suppress(Refusal, OSError):
                if check_path(repo, created, directory=True):
                    os.rmdir(repo / created)
        set_state(target.backup_root, folder, manifest, "rolled-back")
    return sorted(left)


def report_rollback(target, folder, left, error=None):
    result = {target.key: str(target.root), "backup": target.shown(folder), "rolled_back": True, "left": left}
    if error is not None:
        result["error"] = error
    print(json.dumps(result, indent=2))
    for path in left:
        print(f"install-factory: left alone, changed by something else since the apply: {path}", file=sys.stderr)
    return 3 if left else 1 if error is not None else 0


def fail(target, folder, manifest, error):
    print(f"install-factory: apply failed, rolling back: {error}", file=sys.stderr)
    try:
        left = roll_back(target, folder, manifest)
    except Exception as e:
        print(f"install-factory: the rollback failed: {e}; fix it, then run {target.command} --rollback",
              file=sys.stderr)
        return 3
    return report_rollback(target, folder, left, error)


def lock_jobs(repo):
    """Lock every job folder as factory/bin/job does, without waiting: the open lock files."""
    fds = []
    try:
        if not check_path(repo, JOBS, directory=True):
            return fds
        for name in sorted(os.listdir(repo / JOBS)):
            mode = os.lstat(repo / JOBS / name).st_mode
            if not stat.S_ISDIR(mode) and not stat.S_ISLNK(mode):
                continue
            path = f"{JOBS}/{name}/.lock"
            check_path(repo, path)
            fds.append(os.open(repo / path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o644))
            try:
                fcntl.flock(fds[-1], fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Refusal([("job-locked", path, "a factory/bin/job process holds this job")]) from None
        jobs = RepoFiles(repo)
        check_jobs(jobs)
        if jobs.blocked:
            raise Refusal(blocked_reasons(jobs))
    except BaseException:
        unlock_jobs(fds)
        raise
    return fds


def unlock_jobs(fds):
    for fd in fds:
        os.close(fd)


def append_log(repo, release, day, summary):
    entry = (f"\n## {day} — Software factory updated\n\n"
             f"**Task:** update the software factory to install-factory {release.version} "
             f"({f'commit {release.commit}' if release.commit else 'commit unknown'}).\n\n"
             f"**Tools/skills:** install-factory skill, `install_factory.py update --apply`.\n\n"
             f"**Outcome:** {summary}\n").encode()
    state = read_whole(repo, AGENT_LOG)
    data = state.data.rstrip() + b"\n" if state else \
        b"# Agent Usage Log\n\nComprehensive log of main-agent, subagent, and tool/skill use.\n"
    write_path(repo, AGENT_LOG, data + entry, state.mode if state else 0o644, "tmp")


def apply_update(repo, release, answers_path):
    now = dt.datetime.now(dt.timezone.utc)
    found = {}
    plan = update_plan(repo, release, found)
    if plan["blocked_by"]:
        raise Refusal([(item["code"], item["path"], item["message"]) for item in plan["blocked_by"]])
    answers = read_answers(answers_path)
    work = plan_changes(repo, release, plan, found, answers, now.strftime("%Y-%m-%dT%H:%M:%SZ"))
    local_only = plan["mode"] == "local-only"
    committed = [path for path in work.changes if not path.startswith((".claude/", ".git/"))]
    result = {
        "repo": str(repo), "backup": None, "mode": plan["mode"], "files": work.actions,
        "agents_section": work.agents_section, "config": plan["config"], "deny_rules": plan["deny_rules"],
        "gitignore": plan["gitignore"], "exclude": plan["exclude"], "migrations": work.migrations, "verify": None,
        "uncommitted": "Nothing was committed: review the changes with git status and git diff.",
        "git_add": "git add -- " + " ".join(shlex.quote(path) for path in committed)
        if committed and not local_only else None,
        "push_note": None if local_only else f"New job worktrees come from origin/{work.base}: commit and push "
                                             "this update before the next job starts.",
    }
    if not work.changes:
        print(json.dumps(result, indent=2))
        return 0

    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    target = repo_target(repo, release)
    locks = lock_jobs(repo)
    try:
        with signal_handlers(raise_interrupted):
            try:
                folder, manifest = make_backup(target, release.version, stamp, work)
            except BaseException as e:
                raise Failed(f"cannot write the backup: {e}; nothing in the repo was changed") from None
            tag = f"factory-update-{folder.rsplit('/', 1)[1]}"
            try:
                for path, change in work.changes.items():
                    change_path(repo, path, change, tag)
            except BaseException as e:
                return fail(target, folder, manifest, str(e) or type(e).__name__)
    finally:
        unlock_jobs(locks)

    with signal_handlers(raise_interrupted):
        try:
            result["verify"] = verify(repo, timeout=VERIFY_TIMEOUT)
            failed = {label: value for label, value in result["verify"].items() if value != "ok"}
            if failed:
                raise Failed("verify failed: " + "; ".join(f"{label}: {value}" for label, value in failed.items()))
        except BaseException as e:
            return fail(target, folder, manifest, str(e) or type(e).__name__)
    set_state(repo, folder, manifest, "done")
    result["backup"] = folder
    try:
        append_log(repo, release, now.strftime("%Y-%m-%d"),
                   f"{len(work.changes)} files changed, backup {folder}; verify: {result['verify']}")
    except (OSError, Refusal) as e:
        print(f"install-factory: warning: {AGENT_LOG} not updated: {e}", file=sys.stderr)
    print(json.dumps(result, indent=2))
    return 0


def rollback_update(repo, release):
    refusal = repo_refusal(repo)
    if refusal:
        raise Refusal([refusal])
    return rollback_interrupted(repo_target(repo, release), lock_jobs)


def rollback_interrupted(target, lock):
    """Restore the one backup of the target whose apply was interrupted; lock(root) gives the fds to hold."""
    files = RepoFiles(target.backup_root)
    backups = find_backups(files, target.backups)
    if files.blocked:
        raise Refusal([(code, target.shown(path), message) for code, path, message in blocked_reasons(files)])
    applying = [folder for folder, manifest in backups.items() if manifest["state"] == "applying"]
    if not applying:
        print("nothing to roll back")
        return 0
    if len(applying) > 1:
        raise Refusal([("interrupted-apply", target.shown(folder),
                        "one of several interrupted updates: restore them by hand") for folder in applying])
    folder = applying[0]
    checked_backup(target, folder, backups[folder])
    locks = lock(target.root)
    try:
        left = roll_back(target, folder, backups[folder])
    finally:
        unlock_jobs(locks)
    return report_rollback(target, folder, left)


def cmd_update(args):
    release = load_release()
    repo = Path(os.path.realpath(args.repo))
    if args.apply is None and not args.rollback:
        print(json.dumps(update_plan(repo, release), indent=2))
        return
    exit_with(lambda: rollback_update(repo, release) if args.rollback else apply_update(repo, release, args.apply))


def exit_with(action):
    """Run an apply or a rollback; exit with its code, 2 when it refused or 1 when it failed."""
    try:
        code = action()
    except Refusal as e:
        for code, path, message in e.reasons:
            print(f"{code} {path}: {message}" if path is not None else f"{code}: {message}", file=sys.stderr)
        code = 2
    except Failed as e:
        print(f"install-factory: {e}", file=sys.stderr)
        code = 1
    if code:
        sys.exit(code)


# ---------- update-skills ----------

SKILL_NAMES = ["install-factory", "update-factory"]
# Data files at a skill's root: they change with every release, so they are never edited, only replaced.
SKILL_DATA_FILES = {"VERSION", "COMMIT", "CHANGELOG.md", "shipped-hashes.json"}
SKILLS_BACKUPS = "factory-backups"
SKILLS_ANSWER_KEYS = {"plan_id", "files"}
SKILLS_CHECK_TIMEOUT = 60
SYMLINK_REASON = "a link usually points at a source checkout, which update-skills must not overwrite"


class SkillsRelease(NamedTuple):
    version: str
    commit: Optional[str]
    known: dict    # skill_files of shipped-hashes.json, for the two skills
    files: dict    # path under a skills directory -> Change
    missing: list  # skills the release lacks
    digest: str    # over everything the release ships


def is_ignored(path):
    """Bytecode and Finder files: never classed, backed up, written or removed."""
    parts = path.split("/")
    return "__pycache__" in parts or parts[-1].endswith(".pyc") or parts[-1] == ".DS_Store"


def load_skills_release():
    version = installer_version()
    known = {path: hashes for path, hashes in load_shipped_hashes()["skill_files"].items()
             if path.split("/", 1)[0] in SKILL_NAMES and not is_ignored(path)}
    files, missing = {}, []
    try:
        for name in SKILL_NAMES:
            top = SKILL.parent / name
            if not top.is_dir():
                missing.append(name)
                continue
            for folder, dirs, names in os.walk(top):
                dirs[:] = [d for d in dirs if d != "__pycache__"]
                for file in names:
                    source = Path(folder) / file
                    path = f"{name}/{source.relative_to(top).as_posix()}"
                    if is_ignored(path):
                        continue
                    if not stat.S_ISREG(os.lstat(source).st_mode):
                        raise OSError(f"{source} is not a regular file")
                    files[path] = Change(source.read_bytes(), 0o755 if os.access(source, os.X_OK) else 0o644)
    except OSError as e:
        die(f"cannot read the release: {e}")
    files = dict(sorted(files.items()))
    digest = canonical_digest([version, {path: [f.mode, sha256(f.data)] for path, f in files.items()}, missing])
    return SkillsRelease(version, source_commit(), known, files, missing, digest)


def skills_target(skills_dir, release):
    """The managed paths live in the resolved directory; backups go beside it as given, never inside it."""
    given = Path(os.path.abspath(skills_dir))
    allowed = {path for path in {*release.files, *release.known} if path.split("/", 1)[0] in SKILL_NAMES}
    return Target(Path(os.path.realpath(given)), allowed, given.parent, SKILLS_BACKUPS, "update-skills", "skills",
                  True)


def scan_skills(files):
    """Refuse every symlink and special file in the installed skill directories, ignored entries included.
    Uses lstat only: no link is followed."""
    def refuse(path, message):
        with contextlib.suppress(Refused):
            files.refuse("bad-path", path, message)

    def scan(path, mode):
        if stat.S_ISLNK(mode):
            refuse(path, f"{path} is a symlink, refused: {SYMLINK_REASON}")
        elif stat.S_ISDIR(mode):
            try:
                with os.scandir(files.repo / path) as entries:
                    found = sorted((entry.name, entry.stat(follow_symlinks=False).st_mode) for entry in entries)
            except OSError as e:
                refuse(path, f"cannot be read: {e.strerror}")
                return
            for name, child in found:
                scan(f"{path}/{name}", child)
        elif "/" not in path:
            refuse(path, "is not a directory")
        elif not stat.S_ISREG(mode):
            refuse(path, "is not a regular file or directory")

    for name in SKILL_NAMES:
        try:
            mode = os.lstat(files.repo / name).st_mode
        except FileNotFoundError:
            continue
        except OSError as e:
            refuse(name, f"cannot be read: {e.strerror}")
            continue
        scan(name, mode)


def skills_plan(target, release, found=None):
    """The plan JSON for a skills directory. found, when given, receives the states apply needs."""
    files = RepoFiles(target.root)
    plan = {"plan_id": None, "installed": {"version": None},
            "release": {"version": release.version, "commit": release.commit}, "changelog": [], "files": [],
            "retained": [], "blocked_by": files.blocked}
    if not os.path.isdir(target.root):
        files.block("bad-path", None, f"{target.root} is not a directory")
    for name in release.missing:
        files.block("bad-release", name, f"the release has no {name}/ beside install-factory/")
    if files.blocked:
        plan["changelog"] = changelog_sections({"skills": plan["installed"]})
        return plan

    scan_skills(files)
    states = {}
    for path in sorted(target.allowed):
        try:
            states[path] = files.read(path)
        except Refused:
            pass
    backups = RepoFiles(target.backup_root)
    for folder, manifest in find_backups(backups, target.backups).items():
        if manifest["state"] == "applying":
            backups.block("interrupted-apply", folder, "an update was interrupted: run update-skills --rollback")
    files.blocked.extend({**item, "path": target.shown(item["path"])} for item in backups.blocked)

    version = states.get("install-factory/VERSION")
    match = version and version.data is not None and VERSION.fullmatch(version.data)
    if match:
        plan["installed"]["version"] = match.group(1).decode()
        if strict_version(plan["installed"]["version"]) > strict_version(release.version):
            files.block("newer-installed", "install-factory/VERSION",
                        f"installed {plan['installed']['version']} is newer than the release {release.version}")
    plan["changelog"] = changelog_sections({"skills": plan["installed"]})

    for path, state in states.items():
        file = release.files.get(path)
        data_file = path.split("/", 1)[1] in SKILL_DATA_FILES
        shipped = data_file or state is not None and state.data is not None and \
            bool(is_shipped(path, state.data, release.known))
        if file is None:
            if shipped:
                plan["files"].append({"path": path, "class": "removed", "reason": "no longer shipped"})
            elif state is not None:
                plan["retained"].append(path)
            continue
        cls, reason = plan_file(path, state, file, shipped, [])
        if data_file and cls == "replace":
            reason = "data file of the release"
        entry = {"path": path, "class": cls, "reason": reason}
        if cls == "edited":
            entry["diff"] = None if state.data is None else unified_diff(path, state.data, file.data)
        plan["files"].append(entry)

    if not files.blocked:
        plan["plan_id"] = canonical_digest([release.digest, {path: state and [state.mode, state.digest]
                                                             for path, state in states.items()}])
    if found is not None:
        found.update(states=states)
    return plan


def check_skills(root, timeout=SKILLS_CHECK_TIMEOUT):
    """Run the refreshed installer's --help in isolated mode: "ok" or why not."""
    cmd = [sys.executable, "-I", str(root / "install-factory/scripts/install_factory.py"), "--help"]
    # Files, not pipes, as in verify().
    with tempfile.TemporaryFile("w+") as stdout, tempfile.TemporaryFile("w+") as stderr:
        try:
            code = subprocess.run(cmd, cwd=root, stdout=stdout, stderr=stderr, timeout=timeout).returncode
        except subprocess.TimeoutExpired:
            return f"killed: exceeded the {timeout}s limit"
        stderr.seek(0)
        err = stderr.read()
    return "ok" if code == 0 else f"exit {code}: {err.strip()[-300:]}"


def apply_skills(target, release, answers_path):
    now = dt.datetime.now(dt.timezone.utc)
    found = {}
    plan = skills_plan(target, release, found)
    if plan["blocked_by"]:
        raise Refusal([(item["code"], item["path"], item["message"]) for item in plan["blocked_by"]])
    answers = read_answers(answers_path, SKILLS_ANSWER_KEYS)
    check_answers(answers, plan, {item["path"] for item in plan["files"] if item["class"] == "edited"})

    changes, actions = {}, {}
    for item in plan["files"]:
        path, cls = item["path"], item["class"]
        if cls == "removed":
            changes[path], actions[path] = None, "deleted"
        elif cls in ("new", "replace") or cls == "edited" and answers["files"][path] == "replace":
            changes[path], actions[path] = release.files[path], "written"
        elif cls == "edited":
            actions[path] = "kept"
    priors, created_dirs = read_priors(target.root, changes, found["states"])
    work = Work(changes, priors, created_dirs, actions, None, [], None)
    result = {"skills": str(target.root), "backup": None, "files": actions, "check": None}
    if not changes:
        print(json.dumps(result, indent=2))
        return 0

    with signal_handlers(raise_interrupted):
        try:
            folder, manifest = make_backup(target, release.version, now.strftime("%Y%m%dT%H%M%SZ"), work)
        except BaseException as e:
            raise Failed(f"cannot write the backup: {e}; nothing in the skills directory was changed") from None
        tag = f"factory-update-{folder.rsplit('/', 1)[1]}"
        try:
            for path, change in changes.items():
                change_path(target.root, path, change, tag)
        except BaseException as e:
            return fail(target, folder, manifest, str(e) or type(e).__name__)
        try:
            result["check"] = check_skills(target.root)
            if result["check"] != "ok":
                raise Failed(f"install_factory.py --help failed: {result['check']}")
        except BaseException as e:
            return fail(target, folder, manifest, str(e) or type(e).__name__)
    set_state(target.backup_root, folder, manifest, "done")
    result["backup"] = target.shown(folder)
    print(json.dumps(result, indent=2))
    return 0


def rollback_skills(target):
    if not os.path.isdir(target.root):
        raise Refusal([("bad-path", None, f"{target.root} is not a directory")])
    return rollback_interrupted(target, lambda root: [])


def cmd_update_skills(args):
    release = load_skills_release()
    target = skills_target(args.skills_dir, release)
    if args.apply is None and not args.rollback:
        print(json.dumps(skills_plan(target, release), indent=2))
        return
    exit_with(lambda: rollback_skills(target) if args.rollback else apply_skills(target, release, args.apply))


def main(argv):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("detect")
    d.add_argument("repo")
    d.set_defaults(fn=cmd_detect)
    i = sub.add_parser("install")
    i.add_argument("repo")
    i.add_argument("--answers", required=True)
    i.add_argument("--force", action="store_true")
    i.add_argument("--no-labels", action="store_true")
    i.set_defaults(fn=cmd_install)
    u = sub.add_parser("update")
    u.add_argument("repo")
    action = u.add_mutually_exclusive_group()
    action.add_argument("--apply", metavar="ANSWERS")
    action.add_argument("--rollback", action="store_true")
    u.set_defaults(fn=cmd_update)
    s = sub.add_parser("update-skills")
    s.add_argument("skills_dir", metavar="skills-dir")
    action = s.add_mutually_exclusive_group()
    action.add_argument("--apply", metavar="ANSWERS")
    action.add_argument("--rollback", action="store_true")
    s.set_defaults(fn=cmd_update_skills)
    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main(sys.argv[1:])
