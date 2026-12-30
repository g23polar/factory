# factory

> Install an agent-driven software factory in any GitHub repository: label an issue, get a reviewed pull request.

`factory` installs a pipeline of Claude Code agents into your repository. The pipeline turns
GitHub issues into merged pull requests. Each issue labelled `factory` becomes a job, and the
job moves through fixed stages:

```
issue → intake → spec → build → gate → review → approve → merge (or escalate to a human)
```

Each stage is done by a dedicated agent with a narrow job. Deterministic scripts move a job
between stages and refuse illegal moves. Your own test, lint and security commands decide
whether code is allowed through. The agents never decide that. Anything risky, or anything
your policy says needs a person, stops and waits for a human.

The factory is for individuals and teams who want to hand routine, well-specified work to
agents without giving up control over what reaches their main branch.

## Use cases

**Solo developers: clearing the backlog.**
Write issues the way you normally would, label the ones you're happy to delegate, and run
`/factory run`. Each issue gets its own branch, a spec with testable acceptance criteria, an
implementation, and a draft PR. You review PRs instead of writing them. Vague issues are not
guessed at: intake labels them `factory:needs-info` and asks its question on the issue.

**Small teams: a consistent path from issue to PR.**
Every change goes through the same steps: spec, build, your checks, code review, then an
approval decision with written reasoning. The artifacts (`intake.md`, `spec.md`, `build.md`,
the review files, `decision.md`) give reviewers the "why" behind each PR. You don't have to
reconstruct it from a diff.

**Companies: delegating under a policy you control.**
Auto-merge is opt-in and narrow. By default only `low`-risk jobs without a security surface
can merge without a person, and only when they touch no path you've marked for escalation
(for example `src/payments/*` or `.github/*`). Everything else is labelled
`factory:needs-human`, with the approver's reasoning attached to the PR. To make every PR wait
for a person, add `*` to `escalate_paths`. Autonomous jobs (`job create <issue> --auto`) are
the exception: they skip these rules and merge whenever the approver approves.

**Open-source maintainers: triaging contributions safely.**
Issue text is untrusted input, so it is handled that way. The intake agent, which reads the
issue, runs with an allowlist: it can read, write its own `intake.md` and report back,
nothing else. The factory only picks up issues a maintainer has labelled `factory`. Intake
can reject out-of-scope requests, using a one-line project description you provide during
install.

**Repos with shared test resources.**
If your tests use a local database, a simulator or a fixed port, name that resource during
install. Every check that uses it then runs through a machine-wide lock. Parallel jobs wait
their turn, and a busy resource is reported as BUSY rather than as a false test failure.

## Installing / Getting started

Requirements:

- [Claude Code](https://claude.com/claude-code)
- [Orca](https://github.com/stablyai/orca). The factory dispatches each agent as an Orca worker in its own tab.
- A GitHub repository with an `origin` remote, and [`gh`](https://cli.github.com/) authenticated (`gh auth login`)
- `git`, `bash`, `python3`
- Optional: [rtk](https://github.com/rtk-ai/rtk). If it's installed, the installer asks whether to use it (default no).

The installer is a Claude Code skill. Install it once per machine:

```shell
git clone https://github.com/g23polar/factory.git
mkdir -p ~/.claude/skills
cp -R factory/installer/install-factory ~/.claude/skills/
```

Then open Claude Code at the root of the repository you want to add the factory to, and run:

```
/install-factory
```

If someone gave you the installer as a zip, use [Install from a zip](#install-from-a-zip) instead.

The installer first runs a read-only preflight. It checks for a git repo, an `origin`
remote, `gh` authentication, Orca, and an existing factory, and it proposes checks based on
your stack. It then asks a few questions, one at a time, and writes the factory into the
repo. Finally it runs the factory's own policy tests to verify the install. Nothing is
committed or pushed for you.

The last question picks one of two modes:

- **Committed** (the default). The factory is part of the repo: the installer adds its ignore
  lines to `.gitignore`, and you commit the parts that are meant to be shared:

  ```shell
  git add factory AGENTS.md .gitignore
  git commit -m "Add software factory"
  git push
  ```

- **Local-only.** The factory stays on your machine, for a repo you share with people who don't
  use it. The installer writes its ignore lines, plus `/factory/` and `/AGENTS.md`, to
  `.git/info/exclude` and never touches `.gitignore`. There is nothing to commit. If `AGENTS.md`
  is already tracked, an exclude line can't hide it: the installer still adds its section and
  warns you that the change shows in `git status`. Local-only needs `.git` to be a directory, so
  run it on a main checkout, not a submodule or a linked worktree.

Restart Claude Code in an Orca terminal on the repo's main checkout, label an issue
`factory`, and run:

```
/factory run          # work through every open `factory` issue
/factory run --auto   # the same queue, unattended: you approve each spec, and it keeps polling
/factory run 42       # run one issue now, or resume its paused job
/factory approve 42   # approve the spec of issue 42's autonomous job and start its build
/factory hack 42      # make issue 42's small change straight on the base branch, no PR
/factory hack <text>  # file an issue from the text, then make it directly
/factory <anything>   # ask about jobs, give feedback, or file a feature
```

### Install from a zip

`factory-X.Y.Z.zip` holds the two installer skills, laid out for one project. You get it from whoever
built it: it isn't a download on the releases page. At the root of your project, run:

```shell
unzip <path>/factory-X.Y.Z.zip
```

Use the command line, because a file manager may extract into a new folder instead. It adds only
`.claude/skills/install-factory/` and `.claude/skills/update-factory/`. Then open Claude Code at that
root and run `/install-factory`. No path needs adjusting.

- If the same skill is also in `~/.claude/skills/`, Claude Code runs that copy instead.
- The installer adds `.claude` to the project's ignore lines. Don't commit the unzipped files before
  that.

### Version and install records

The installer has a version (`installer/install-factory/VERSION`) and, when it can tell, the
commit it came from: stamped in a release archive, or HEAD of a clean checkout. A plain copy
records the commit as `null`. Each install writes two records:

- `factory/install.json` is committed (or excluded, in local-only mode). It holds the version,
  commit, install date, rtk status, the install mode (`mode`: `committed` or `local-only`), and a
  SHA-256 hash of each installed file under `factory/` and of the `AGENTS.md` section.
- `.claude/factory-install.json` is local to your machine. It holds the version, commit, install
  date, project line, and a hash of each installed agent and skill under `.claude/`.

There are two because `.claude/` is gitignored: after a pull, `factory/` can be newer than your
machine's `.claude/`. `config.json` and `checks.sh` are yours to edit, so they aren't hashed.
The records describe an install. They authorise nothing: an agent or a commit can change them.

### Update

The `/update-factory` skill does the whole update: it fetches and verifies the newest release, runs
its plan, says the repo is already on that version when nothing would change, and otherwise asks
about each edited file and applies the answers. The steps below are what it runs. For a copy of the
skills in a project, replace `~/.claude/skills` with the project's `.claude/skills` in the commands.

To see what updating an installed factory to this version would change, run:

```shell
python3 ~/.claude/skills/install-factory/scripts/install_factory.py update <repo>
```

To see the plan for the newest release instead, download it with `fetch_release.py` (see
[Releasing](#releasing)) and run the installer it printed as `dir`:

```shell
python3 -I <dir>/installer/install-factory/scripts/install_factory.py update <repo>
```

Either way, it prints a JSON plan and writes nothing. Each shipped file is classed by its content
as `same`, `new`, `replace` (shipped before, not edited), `kept` (an edit kept at an earlier update,
and neither it nor the release changed since), `edited` (with a diff) or `removed`; edited files
that are no longer shipped are listed in `retained`. The plan also lists missing config defaults,
deny rules and ignore lines, and shows the project line it found. `blocked_by` lists what
would stop an update, such as a running job, a symlinked path or an unreadable config.
`up_to_date` is true when the repo is on this release and an apply would change nothing.

The plan shows the install mode in `mode`, and where it came from in `mode_source`: `record` when
`factory/install.json` has a `mode`, else `detected`. An install with no recorded mode is detected
as local-only when nothing under `factory/` is tracked and `.git/info/exclude` has a `/factory/`
line (or `/factory`, `factory/`, `factory`); anything else is committed. The update never asks
about the mode and never switches it. In committed mode, missing ignore lines are listed in
`gitignore`; in local-only mode, they are listed in `exclude` and go to `.git/info/exclude`.

To apply it, answer `keep` or `replace` for every `edited` file (the AGENTS.md section is
`AGENTS.md#software-factory`) and pass the answers with the plan's `plan_id`. A `kept` file needs
no answer (`replace` takes the release's content after all). The records remember the release
content each kept file declined, so a kept edit is asked about again only when it or the release's
content changes:

```shell
python3 ~/.claude/skills/install-factory/scripts/install_factory.py update <repo> --apply answers.json
```

The answers are `{"plan_id": "...", "files": {"factory/bin/job": "keep"}, "project_line": "..."}`;
`project_line` is required when `intake.md` is rewritten. Apply backs up every file it changes to
`.claude/factory-backups/`, and restores them if anything fails, including the verification. It
exits 0 when applied, 2 when it refused and wrote nothing, 1 when it failed and rolled back, and 3
when the rollback left a file that something else had changed. Nothing is committed: commit and push
the update before the next job, because job worktrees start from `origin/<base>`. If an apply is
killed, `update <repo> --rollback` restores its backup.

In local-only mode, apply adds the missing lines to `.git/info/exclude` (backed up and rolled back like
every other file), records the mode, and prints no `git add` line or push note: there is nothing to
commit. Known trade-off: the gate's protected paths only cover files that exist on the job's branch.
With a local-only factory they don't, so a job branch could add a file such as `factory/bin/*` or
`factory/config.json` without the gate noticing.

`install` refuses an existing `factory/` and points to this update. `install --force` still works,
but it rewrites `config.json` and `checks.sh` from your answers.

### Update the skills

`update-skills` refreshes your copies of the two installer skills, `<skills-dir>/install-factory/`
and `<skills-dir>/update-factory/`, to a release. It touches nothing else in the skills directory
and never reads or writes a repository, so it works the same whether your factories are committed or
local-only. Run it from a downloaded release (see [Releasing](#releasing)). For a copy of the skills
in a project, replace `~/.claude/skills` with the project's `.claude/skills` in the commands:

```shell
python3 -I <dir>/installer/install-factory/scripts/install_factory.py update-skills ~/.claude/skills
python3 -I <dir>/installer/install-factory/scripts/install_factory.py update-skills ~/.claude/skills --apply answers.json
python3 -I <dir>/installer/install-factory/scripts/install_factory.py update-skills ~/.claude/skills --rollback
```

The plan, the answers (`{"plan_id": "...", "files": {"install-factory/SKILL.md": "keep"}}`) and
the file classes work as for `update`. `VERSION`, `COMMIT`, `CHANGELOG.md` and `shipped-hashes.json`
are always replaced, `__pycache__`, `*.pyc` and `.DS_Store` are ignored, and files the release
never shipped are left alone. It refuses a symlink in either skill directory, because a link usually
points at a source checkout it must not overwrite. The skills directory itself may be a link. It
also refuses an installed version newer than the release.

Apply backs up every file it changes to `factory-backups/` beside the skills directory
(`~/.claude/factory-backups/`), never inside it. It then runs the refreshed
`install_factory.py --help`, and restores every file if that fails. The exit codes are those of
`update`: 0 applied, 2 refused with nothing written, 1 failed and rolled back, 3 the rollback left
a file that something else had changed.

### Initial configuration

The installer asks for:

1. **Checks.** These are the commands every job must pass, such as tests, lint, format,
   build and secret scanning. They are proposed automatically for Python, Node, Swift/Xcode,
   Rust and Go, and you can edit or add to them. Mark any check that uses a shared resource
   with a lock name, for example `pg`.
2. **Project line.** One sentence on what the project is for. Intake uses it to judge scope.
3. **Escalate paths.** Glob patterns for files that must always wait for a human.
4. **Max risk for auto-merge.** The default is `low`.

The base branch, concurrency (1) and maximum review rounds (3) use defaults. You can change
them later in `factory/config.json`.

## How it works

One Claude Code session in your repo's main checkout is the **orchestrator**. It never
writes code, specs or reviews itself, except for a quick change you start with
`/factory hack`, which it makes and pushes to the base branch directly. Each job gets a
temporary git worktree (`.worktrees/<job-id>`), and every agent runs there as its own Claude
Code session in its own Orca tab. You can open any agent's tab and talk to it.

| Stage | Who | Output |
|---|---|---|
| Intake | `intake` agent | ACCEPT, NEEDS-INFO or REJECT; risk (`low`/`medium`/`high`) and surfaces (`ui`, `security`) |
| Route | `factory/bin/route` (script) | Which reviewers and models this job gets |
| Spec | `spec-writer` agent | `spec.md` with testable acceptance criteria |
| Build | `builder` agent | Commits on `factory/<job-id>` and a draft PR that closes the issue |
| Gate | `factory/bin/gate` (script) | Runs `factory/checks.sh`. On FAIL the builder gets the log and no reviewers run |
| Review | `reviewer-code` always; `reviewer-security` and `reviewer-ux`/`reviewer-ui` by surface | One review file per reviewer. Any CHANGES verdict sends the job back to the builder |
| Approve | `approver` agent, then the merge policy | APPROVE merges; ESCALATE labels the PR `factory:needs-human` |

A job gets at most `max_rounds` build → gate → review rounds before it goes to a human.

## Features

- **Issue-driven.** GitHub issues are the queue and labels are the state.
- **Per-job isolation.** Each job gets its own worktree, branch, PR and agent sessions.
- **Your checks are the gate.** Code that fails `checks.sh` never reaches a reviewer.
- **Risk-routed review.** Reviewers and models are chosen from intake's risk and surface rating.
- **Policy-enforced merging.** A script, not an agent, decides whether a PR may auto-merge.
- **Quick changes.** `/factory hack` skips intake, spec, review and the PR, so the change
  lands on the base branch unreviewed. Only you can start one, it must pass `checks.sh`, and
  branch protection refuses it like any direct push.
- **Protected factory.** No job can change `factory/bin/`, `factory/tests/`, `checks.sh`, `config.json`, `install.json` or `.rtk/**`.
- **Audit trail.** Every decision is written to a file in the job folder and to the issue or PR.
- **Shared-resource locks.** Checks that share a resource are serialized across all worktrees.
- **Baseline guardrails.** Deny rules for `rm`, `rmdir`, `unlink` and `find -delete` are merged into the agents' settings.
- **Dashboard.** Run `cd factory && python3 -m http.server`, then open `http://localhost:8000/dashboard.html`.
- **Optional rtk.** Agent shell output can be compressed through rtk via a filtering wrapper hook
  (`factory/bin/rtk-hook`) that never auto-approves a command. It leaves intake, deletes, full diffs
  and the factory's own commands alone. Run `rtk gain --project` to see the savings. rtk keeps a
  command history and copies of failing command output in its own data directory, and the factory
  never runs `rtk trust`.

## Configuration

All options live in `factory/config.json`. The installer generates it, and you can edit it
afterwards. Re-running the installer with `--force` regenerates `config.json` and
`checks.sh` from your answers and discards hand edits. Job state in `factory/jobs/` is always
kept.

#### `concurrency`
Type: `integer`. Default: `1`

How many jobs run at once.

#### `max_rounds`
Type: `integer`. Default: `3`

How many build → gate → review rounds a job gets before it is escalated to a human.

#### `base_branch`
Type: `string`. Default: the repository's default branch

The branch jobs start from and merge into.

#### `merge_method`
Type: `string`. Default: `"merge"`

How approved PRs are merged with `gh pr merge`.

#### `labels`
Type: `object`. Default: `{"queue": "factory", "needs_info": "factory:needs-info", "needs_human": "factory:needs-human", "failed": "factory:failed", "locked": "locked"}`

The GitHub labels used as job state. The installer creates them, and `job` creates `locked` on first use (a repo
updated from an older version may not have it yet). `locked` marks an issue a factory has claimed, so no other
factory on the same remote starts it.

#### `routing`
Type: `object`. Default: `opus` for the code reviewer at every risk level

Which model reviews code for each intake risk level.

#### `surface_reviewers`
Type: `object`. Default: `{"ui": {"ux": "sonnet", "ui": "opus"}, "security": {"security": "opus"}}`

Extra reviewers, and their models, added when intake flags a surface.

#### `protected_paths`
Type: `string[]`. Default: `["factory/checks.sh", "factory/config.json", "factory/bin/*", "factory/tests/*"]`

Files no job may change.

#### `ports`
Type: `object`. Default: `{"base": 5100, "step": 10}`

A port range given to each job, so parallel dev servers don't collide.

#### `auto_merge`
Type: `object`. Default: `{"max_risk": "low", "deny_surfaces": ["security"], "escalate_paths": []}`

When the factory may merge without a human:

- `max_risk`: the highest intake risk that may auto-merge (`low`, `medium` or `high`).
- `deny_surfaces`: surfaces that always need a human.
- `escalate_paths`: glob patterns. A diff that touches any of them needs a human. `"*"` makes every PR wait for a person.

None of these apply to autonomous jobs (`job create <issue> --auto`): they merge on every APPROVE. The approver's ESCALATE, `protected_paths`, syncing with the base and the merge gate still apply to them.

```json
"auto_merge": {
  "max_risk": "low",
  "deny_surfaces": ["security"],
  "escalate_paths": ["src/payments/*", ".github/*"]
}
```

#### `autonomy`
Type: `object`. Default: `{"poll_minutes": 10, "retries": 1}`

Settings for `/factory run --auto` and the autonomous jobs it creates (`job create <issue> --auto`). `retries` is the number of fresh builder retries (`job retry <job>`) a stalled autonomous job gets before `job advance <job> failed`. `poll_minutes` is how often, in minutes, `/factory run --auto` looks for new issues, answered questions and approved specs.

An autonomous job that can't go on, for example because its agent died, moves to the stage `paused` (`job pause <job>`). It holds no `concurrency` slot, so the queue keeps going. You get one notification and a comment on the issue with the reason. `/factory run <n>` resumes it (`job unpause <job>`) when a slot is free; nothing else does.

#### `factory/checks.sh`
The gate's commands, generated from your answers. Each step has a time limit. Steps that
use a shared resource run through `factory/bin/locked`.

## Releasing

Releases are built by `.github/workflows/release.yml`. To release a version:

1. Set `installer/install-factory/VERSION` to the new version.
2. Add its section to `installer/install-factory/CHANGELOG.md`, at the top, under a line that is
   exactly `## X.Y.Z`. It becomes the release notes.
3. Push both to `main`. A push that changes `VERSION` starts the workflow. It runs the tests,
   builds the archive from that commit and publishes tag and release `vX.Y.Z`.

The first release, `3.0.0`, doesn't change `VERSION`, so it is started by hand, after
[#24](https://github.com/g23polar/factory/issues/24) and
[#25](https://github.com/g23polar/factory/issues/25) are merged:

```shell
gh workflow run release.yml --ref main
```

If a run fails, re-run it. If it left a tag `vX.Y.Z` behind, delete the tag first: the workflow
refuses a version whose tag exists.

Once a version is released, changing a shipped file without bumping `VERSION` fails CI's
`check-bump` job. Run the same check locally with `python3 installer/release/release.py check-bump`.

A release has two assets and an attestation:

- `factory-X.Y.Z.tar.gz`: the installer, `LICENSE` and `NOTICE` at the released commit.
- `factory-X.Y.Z.tar.gz.sha256`: the archive's checksum. It only detects damage. Whoever can
  replace the archive can replace this file too.
- The build attestation, which GitHub stores outside the release's assets. It proves that this
  workflow built the archive from a commit on `main`. It says nothing about whether the code is safe.

To build the current version as a zip that people can unzip into a project, run from a checkout:

```shell
git fetch --tags origin
version="$(python3 installer/release/release.py version)"
python3 installer/release/release.py zip "$(git rev-parse "v$version^{commit}")" dist
```

It writes `dist/factory-X.Y.Z.zip` and its `.sha256`. The zip is local only: `dist/` is gitignored, and
the zip is not committed and not attached to a release. Hand it over yourself, with the steps in
[Install from a zip](#install-from-a-zip).

To download and verify the newest release, run from a checkout:

```shell
python3 -I installer/update-factory/scripts/fetch_release.py
```

It needs `gh` logged in to github.com, with the `attestation` command. It takes no options. It
picks the highest `vX.Y.Z` release of `g23polar/factory` that is not a draft or a pre-release,
downloads it into a fresh temp directory, and prints `{"version", "commit", "dir"}` as JSON, where
`dir` is the extracted `factory-X.Y.Z` directory. Any failed check exits non-zero and prints no
directory. It deletes nothing: the temp directory is left for the OS. Each step proves less than it
may seem:

- **Checksum.** The archive must match its `.sha256` file. This only detects damage.
- **Attestation.** `gh attestation verify` proves that `release.yml` built the archive on
  `refs/heads/main` of `g23polar/factory`.
- **`--source-digest`.** The tag is resolved to its commit through the GitHub API, and the
  attestation must name that commit.
- **`VERSION` and `COMMIT`.** After extracting, the archive's `installer/install-factory/VERSION`
  must equal the tag and its `COMMIT` the tag's commit. This stops an older attested archive from
  being served under a new tag.
- Before anything is extracted, every archive member must be a regular file or directory under
  `factory-X.Y.Z/`, with no duplicate names, at most 2,000 members and 50 MB in all.

None of this proves the code is safe. Anyone who can push to `main` can publish an attested release.

## Contributing

Contributions are welcome. This repository runs its own factory, so the easiest way in is
to open an issue that describes the change. A maintainer may label it `factory` and let the
pipeline build it, or you can submit a pull request directly:

1. Fork the repository and create a feature branch.
2. Make your change, and run `bash factory/checks.sh` until it passes.
3. Open a pull request against `main` that explains what changed and why.

## Links

- Repository: https://github.com/g23polar/factory
- Issue tracker: https://github.com/g23polar/factory/issues
- Security issues: please don't open a public issue. Report them privately through the
  repository's **Security → Report a vulnerability** page.
- Based on the software factory from [zazencodes-season-3](https://github.com/zazencodes/zazencodes-season-3/tree/main/src/software-factory-claude-code-v2)

## Licensing

Licensed under the [GNU General Public License v3.0](LICENSE).

This project is a modified derivative of the software factory in
[zazencodes-season-3](https://github.com/zazencodes/zazencodes-season-3/tree/main/src/software-factory-claude-code-v2),
which is also GPL-3.0. See [NOTICE](NOTICE) for attribution and a summary of the changes.

The license covers this project's own code: the installer and the files it copies into
your repository. Using the factory to build your project does not by itself place your
project's code under the GPL. If your organization has a copyleft policy, check with them
before adopting it.
