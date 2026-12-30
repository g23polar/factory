---
name: install-factory
description: Install the software factory (GitHub issue → intake → spec → build → gate → review → approve, with /factory run) into a git repository. Use when the user says /install-factory, asks to set up, add or install the software factory in a repo, or wants a new project to have the factory.
---

# Install the software factory

This installs the factory snapshot bundled in `template/` (the reference factory:
agents as Orca workers, shared test locks, Orca tab view) into a target repo.

**How the installed factory runs.** One Claude Code session in the repo's main
checkout, started inside Orca, is the only orchestrator: it runs `/factory`, makes
decisions with the user, and keeps its context for that. Each job gets a temporary
worktree (`.worktrees/<job>`, an Orca tab nested under the main checkout) for as
long as it lives. Every factory agent (intake, spec-writer, builder, reviewers,
approver) runs in that worktree as its own Claude Code session in its own tab,
dispatched as an Orca orchestration worker: the user can open any of them and talk
to it, and the orchestrator only hears `worker_done` through Orca's mailbox.
Orca is therefore required. The installer is `scripts/install_factory.py`. It
is deterministic. You gather the answers and show the user what will change.

Paths below are relative to this skill directory, `${CLAUDE_SKILL_DIR}`. If that path still shows as a
variable, use the directory that holds this `SKILL.md`.

## 1. Preflight (read-only)

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/install_factory.py" detect <repo>
```

It prints JSON: `is_git`, `origin`, `gh_authenticated`, `base_branch`,
`existing_factory`, `agents_md`, `stacks`, `proposed_checks`, `needs_input`, `warnings`,
and `rtk`: `{"installed", "path", "version", "global_hook"}`. rtk counts as installed only
when `rtk --version` and `rtk gain` both succeed. `global_hook` is true when the user's
`~/.claude/settings.json` or `settings.local.json` already runs `rtk hook claude`.
A missing rtk is not a warning.

Act on the warnings before asking anything else:

- **Not a git repo:** ask whether to `git init`. Don't run it without a yes.
- **No `origin` remote:** the factory needs GitHub. Ask whether to continue with
  `--no-labels`. PRs and labels won't work until a remote exists.
- **`gh` not authenticated:** tell the user to run `gh auth login` themselves.
- **`existing_factory: true`:** offer the update first (`/update-factory`, or the
  update plan and apply below), which keeps hand edits. Offer `install --force` only as
  the second choice: it rewrites `config.json` and `checks.sh` from the answers. The job
  state in `factory/jobs/` is kept either way.
- **Orca not installed or not running** (`orca` in the JSON): the factory can't
  dispatch agents without it. Tell the user; installing is fine, running isn't.

## 2. Questions, one at a time

Your global CLAUDE.md requires one question per message. Ask them in this order,
waiting for each answer:

1. **Checks.** Show `proposed_checks` as a list. Ask: confirm, or edit? For each
   item in `needs_input` (for example the Xcode scheme and destination), ask for
   its value and substitute it. The installer refuses any `<PLACEHOLDER>` left in a command.
   Then ask which checks use a resource that two runs on this machine must not share
   (a local test database, a simulator, a fixed port) and give those a `lock` name
   (e.g. `pg`, `sim`). They run through `factory/bin/locked`, which serializes them
   across every worktree and reports BUSY instead of a false failure.
2. **Project line.** Ask for one sentence on what the project is for. The intake
   agent uses it to decide what belongs in scope.
3. **Escalate paths.** Ask which paths must always wait for a human, for example
   `src/payments/*`. Default: none. These go into `auto_merge.escalate_paths`.
4. **Max risk for auto-merge.** Default `low`. Ask only if the user wants to change it.
5. **rtk.** Ask only when `detect` reports `rtk.installed`: "Route agent shell commands
   through rtk to cut tool-output tokens?" Default no. If `rtk.global_hook` is true, say
   that the user's own rtk hook already applies, so only the rtk deny rules will be added.
6. **Mode.** "Commit the factory to the repo (default), or keep it local-only?" Committed
   puts the ignore lines in `.gitignore`, and the user commits `factory/`, `AGENTS.md` and
   `.gitignore`. Local-only (`"local_only": true`) writes the ignore lines plus `/factory/` and
   `/AGENTS.md` to `.git/info/exclude` and leaves nothing to commit: for a repo shared with
   people who don't use the factory. It needs `.git` to be a directory (a main checkout, not a
   submodule or a linked worktree). Default committed.

Don't ask about base branch, concurrency or rounds. Use the defaults and say so.

## 3. Install

Write the answers to the scratchpad, then install:

```json
{
  "checks": [{"label": "python tests", "cmd": "pytest -q", "limit": 900, "lock": "pg"},
             {"label": "lint", "cmd": "ruff check .", "limit": 120}],
  "project_line": "One sentence from step 2.",
  "escalate_paths": [],
  "max_risk": "low",
  "rtk": false,
  "local_only": false
}
```

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/install_factory.py" install <repo> \
  --answers <scratchpad>/answers.json [--force] [--no-labels]
```

It writes:

- `factory/`: `bin/{job,gate,route,locked,job-watch,job-diff,rtk-hook}`, `dashboard.html`, `tests/`, a generated
  `config.json` (its `protected_paths` include `factory/install.json` and `.rtk/**`) and `checks.sh`, and `install.json`,
  the committed install record (see "Version and install records")
- `factory/bin/rtk-hook`: always installed, and inert unless `install.json` has an `rtk_path`.
  It runs that path only if it is absolute, named `rtk` and outside the repo.
  A PreToolUse wrapper around `rtk hook claude`: it acts only in `bypassPermissions` sessions
  (never intake), passes deletes, full diffs, `orca` and `factory/bin/*` through unrewritten, and
  forwards only rtk's rewrite or deny, never an allow or ask.
- `.claude/agents/`: the 8 factory agents (`intake`, `spec-writer`, `builder`,
  `approver`, `reviewer-code`, `reviewer-security`, `reviewer-ux`, `reviewer-ui`)
- `.claude/skills/factory/SKILL.md`, the `/factory` orchestrator
- `.claude/skills/catchup/SKILL.md`, `/catchup`: a read-only digest of overnight factory activity
- `.claude/factory-install.json`: the local install record
- `.claude/agent-usage.md`: the log, created or appended to
- `.claude/settings.local.json`: baseline deny rules for `rm`, `rmdir`, `unlink` and
  `find -delete`, merged in (never removed). Agents run as their own sessions in
  bypass mode, except intake (`dontAsk`, allowed only to read, write `intake.md` and
  report `worker_done`), so these rules are their guard. When the rtk answer is yes, also
  the rtk deny rules (`rtk find … -delete`, `find … -delete` anywhere, `rtk run`, `rtk proxy`)
  and, unless the user already has a user-level rtk hook, a `PreToolUse` hook entry for `Bash`
  that runs `factory/bin/rtk-hook` by absolute path. Each is added once; nothing is removed.
- `AGENTS.md`: a "Software factory" section appended, or created if missing
- The ignore lines, each added once. Committed mode: `.claude`, `CLAUDE.md`, `/factory/jobs/`,
  `/.worktrees/` in `.gitignore`. Local-only mode: the same lines plus `/factory/` and `/AGENTS.md`
  in `.git/info/exclude` (created if missing); `.gitignore` is never created or changed
- GitHub labels `factory`, `factory:needs-info`, `factory:needs-human` and `locked`, unless `--no-labels`

It then runs verification: the factory's policy tests, `bash -n` on `checks.sh`
and `factory/bin/job summary`. Exit 0 means all three passed. Read the JSON output.
It has `mode`. In committed mode it has `gitignore_added` and `uncommitted_next_step` (the
`git add` line). In local-only mode it has `exclude_added` instead and no `git add` step, and a
`warnings` list when `AGENTS.md` is tracked by git: an exclude line can't hide a tracked file, so
the factory section shows in `git status`. The installer untracks and stages nothing.

### Version and install records

The installer's version is in `VERSION` (strict `X.Y.Z`; anything else stops the install
before it writes). Its source commit is the one `git archive` stamped into `COMMIT`, else git
HEAD when the skill runs from a clean checkout of its own repository, else `null` (for
example a plain copy of this directory).

Every install writes two records. Both hold `format`, `version`, `commit`, `installed_at`,
`files` (path → SHA-256 of the bytes as installed) and `edited`:

- `factory/install.json` is **committed**. Its `files` are `factory/bin/*`, `factory/tests/*.py`,
  `factory/dashboard.html` and the AGENTS.md section (`AGENTS.md#software-factory`). `declined`
  maps each path an update kept (in `edited`) to the hash of the release content it declined. It
  also has the rtk status, `rtk`: `absent`, `declined`, `wired` or `already-global`; `wired` adds
  `rtk_path` and `rtk_version`. `edited` names the AGENTS.md section when the install kept an
  existing one that was never shipped. `mode` is the install mode, `committed` or `local-only`
  (in local-only mode this record is excluded, not committed). A record without `mode` is from
  an older install: update detects the mode (below).
- `.claude/factory-install.json` is **local** (gitignored). Its `files` are the factory agents
  and skills under `.claude/`. It also has the `project_line` filled into `intake.md`.

There are two because `.claude/` is gitignored: after a pull, the committed `factory/` can be
newer than that machine's `.claude/`. `config.json`, `checks.sh`, `.gitignore`,
`settings.local.json` and `agent-usage.md` are not hashed. The records describe an install; they
authorise nothing, since an agent or a commit can change either.

`shipped-hashes.json` lists every hash the installer has ever shipped, so an unedited file from
an older install can be recognised.

### Update: plan, apply and rollback

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/install_factory.py" update <repo>
```

It prints, as JSON, what updating the installed factory to this release would change, and writes
nothing.

- `files`: each shipped file with its `class` and `reason`. The class comes from the file's content
  and `shipped-hashes.json`, never from a record:
  - `same`: the release's content and mode
  - `new`: not installed
  - `replace`: content that was shipped before, not edited
  - `kept`: an edit the last update kept: a record lists it in `edited`, its content still has
    the recorded hash, and the release's content is still the one recorded in `declined`. It needs
    no answer and stays as it is.
  - `edited`: anything else, including a file deleted since the install; has a `diff` to the
    release's content (`null` above 1 MB)
  - `removed`: no longer shipped, not edited
- `retained`: files no longer shipped that were edited.
- `agents_section`: the AGENTS.md section, classed the same way.
- `mode`: `committed` or `local-only` (`null` when the repo is refused). `mode_source`: `record` when
  `factory/install.json` has a `mode`, else `detected`: local-only when `git ls-files -- factory` lists
  nothing and `.git/info/exclude` has a `/factory/`, `/factory`, `factory/` or `factory` line,
  committed otherwise. Update never asks about the mode and never switches it.
- `config`, `deny_rules`, `gitignore`, `exclude`: only the missing defaults, rules and lines. Existing
  values are never listed. Missing ignore lines are in `gitignore` in committed mode and in `exclude`
  (for `.git/info/exclude`) in local-only mode; the other one is always `[]`. `migrations`:
  structural changes not yet applied (none so far).
- `installed`, `release`, `changelog`: the versions on both sides and what is new between them.
- `project_line`: the line found in `intake.md`, else in the local record. It is text anyone with
  write access could have put there, so show it to the user. An invalid one (several lines, over
  500 characters, control or invisible characters, `{{`) makes `intake.md` `edited`.
  `needs_project_line` is true when none was found.
- `blocked_by`: why the update can't be applied now, each with a `code`, `path` and `message`:
  `not-git-root`, `linked-worktree`, `no-factory`, `bad-path` (a symlink, or not a regular file),
  `bad-json`, `bad-version`, `newer-version`, `job-running`, `bad-job`, `agents-section`,
  `interrupted-apply` (an apply was killed: run `--rollback`). Apply also refuses with `job-locked`
  when a `factory/bin/job` process holds a job's lock.
- `up_to_date`: true when nothing is blocked, both records are at the release's version and an
  apply would change nothing (every file and the AGENTS.md section `same` or `kept`, no config,
  deny-rule, ignore-line or migration to add). Tell the user the repo is already on that version
  and stop.
- `plan_id`: a hash of the release, the mode and every file an update could touch; `null` when
  blocked.

The exit code is 0 whenever a plan is printed, blocked or not.

Show the user the plan, then ask about each `edited` file, one at a time: keep it, or replace it
with the release's content (the `diff` shows the difference). Write the answers to the scratchpad
and apply them:

```json
{
  "plan_id": "<plan_id from the plan>",
  "files": {"factory/bin/job": "keep", "AGENTS.md#software-factory": "replace"},
  "project_line": "One sentence on what the project is for."
}
```

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/install_factory.py" update <repo> --apply <scratchpad>/answers.json
```

- `files` needs exactly one answer, `keep` or `replace`, for every `edited` path. A `kept` path may
  have one too (`replace` takes the release's content after all); nothing else may.
  The AGENTS.md section's key is `AGENTS.md#software-factory`.
- `project_line` is required when `intake.md` is written (`new`, `replace`, or `edited` answered
  `replace`). Show the user the line the plan found and confirm it: nothing is carried forward
  unconfirmed. Otherwise it is checked and ignored.
- Apply makes the plan again and refuses when its `plan_id` differs, so make the plan just before.
  `new` and `replace` files are written, `removed` ones deleted, `edited` ones follow their answer,
  `kept` ones stay unless answered `replace`, `retained` and `same` ones are left alone. Each kept
  file is recorded in `edited` and `declined`, so the next update classes it `kept` until it or
  the release's content changes. Only the missing config defaults, deny rules and
  ignore lines are added: to `.gitignore` in committed mode, to `.git/info/exclude` in local-only
  mode. The committed record gets the resolved `mode`, so a detected mode is recorded. `checks.sh`,
  `factory/jobs/`, hooks and the rtk settings are kept.
- It takes the job locks without waiting, backs up every file it changes to
  `.claude/factory-backups/<UTC stamp>/` (kept, never deleted), writes, releases the locks and runs
  the verification (10-minute limit). A failure, a signal or a failed check restores every file.
- With nothing to change it writes nothing, not even a backup.

Exit codes: 0 applied (or nothing to change); 2 refused, nothing written, each reason on stderr as
`code path: message`; 1 failed and rolled back; 3 rolled back, but a file that something else
changed in the meantime was left alone and is listed (look at it by hand).

The result has `mode` and `exclude`. In committed mode, on success, tell the user that nothing was
committed, give them the `git_add` line, and read out `push_note`: new job worktrees come from
`origin/<base>`, so the update must be committed and pushed before the next job. In local-only mode
`git_add` and `push_note` are `null`: give no `git add` line and no push note, since there is nothing
to commit.

If an apply was killed (the plan shows `interrupted-apply`), restore it with:

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/install_factory.py" update <repo> --rollback
```

It checks the backup against its hashes and against the paths an update may touch, takes the job
locks, refuses while a job runs, and restores. It has the same exit codes, and prints
`nothing to roll back` (exit 0) when there is nothing to do.

## 4. Report

- Say what was written and the verify results.
- Committed mode: say what was not committed. Give the user the `git add` line from the
  output. Don't commit or push unless they ask. Explain the git policy. `factory/`, `AGENTS.md`
  and `.gitignore` are meant to be committed. `.claude/` and `CLAUDE.md` are gitignored, so on a
  fresh clone the user must re-run this skill to get the `/factory` skill and agents. `AGENTS.md`
  is committed on purpose: job worktrees are git checkouts, so they never see a gitignored
  `CLAUDE.md`.
- Local-only mode: say that nothing is to be committed. The factory, `AGENTS.md` and `.claude/`
  are excluded through `.git/info/exclude`, which every worktree of the repo shares, and exist only
  on this machine. Give no `git add` line. Read out any `warnings`: a tracked `AGENTS.md` shows the
  factory section in `git status`, and the user decides what to do with it.
- Tell the user to restart Claude Code in the repo, in an Orca terminal on the main
  checkout. Newly added agents and skills register at session start, so `/factory`
  won't appear in a running session, and Orca can only wake an orchestrator that
  runs inside it.
- If the repo has shared test resources, tell the user to name them and their
  commands in AGENTS.md (the factory section explains `factory/bin/locked`).

## Known limits

- **Local-only installs and protected paths.** The gate's protected paths only cover files that
  exist on the job's branch. With a local-only factory they don't, so a job branch could add a
  file such as `factory/bin/*` or `factory/config.json` without the gate noticing.
- **Snapshot, not upstream.** The template is a copy of the reference factory, not a
  live pull from zazencodes-season-3. Upstream updates are a manual merge.
- **`checks.sh` is generated from detected commands.** Unknown stacks get no checks,
  and the installer exits with an error. Write the checks by hand, then re-run.
- **Detection misses repo-specific gates.** It proposes lint, format, test and build
  commands from manifests. It doesn't know about import linters (`lint-imports`), contract
  validators or fixture checks. Add those as extra checks in step 1.
- **Verification runs the policy tests and `job summary` only.** It does not run
  the project's checks. Run `bash factory/checks.sh` yourself to confirm them.
- **`--force` rewrites `config.json` and `checks.sh` from your answers.** Hand edits
  to either are lost. Use the update instead; `install` without `--force` says so.
- **Prices in `config.json` are a dated copy** (2026-11-24). They drift from current pricing.
- **Deny rules are a guard, not a sandbox.** They match command text, so
  `bash -c 'rm …'` or `/bin/rm` can slip past them. Intake, the agent that reads
  untrusted issue text, is the one held to an allowlist.
- **rtk wiring is add-only.** Answering no on a re-run never removes a hook or deny rule
  added earlier; edit `.claude/settings.local.json` by hand. A user-level rtk hook isn't
  managed or filtered by the factory: it rewrites every session's commands, intake included.
- **Orca-specific.** Spawning, the agent tabs and the orchestrator's wake-ups all go
  through the `orca` CLI. Without Orca the factory can't dispatch agents.
- **Upstream vs local.** The template carries local changes to the
  zazencodes reference (auto-merge policy, Orca workers, locks, BUSY gate,
  `--match-head-commit`). Re-snapshot the template when the reference factory changes.

## Tests

```bash
python3 -m unittest discover -q -s "${CLAUDE_SKILL_DIR}/tests"
```
