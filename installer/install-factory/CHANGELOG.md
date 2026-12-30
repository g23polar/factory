# Changelog

Newest first. Each version has one section under a line that is exactly `## X.Y.Z`.

## 3.11.0

### The factory
- `job create` claims the issue before it makes the job: it adds the `locked` label, posts a "Factory: locked" claim comment and reads the issue's timeline. When two factories claim at once, the claim comment with the lowest id since the label was last removed wins; the other deletes its comment, leaves the label and refuses with `claimed it first`. Only claims from the repo's owner, members and collaborators count.
- `job create` refuses an issue that already has the `locked` label. If GitHub fails mid-claim, it makes no job and leaves the label, and says to remove it by hand if no factory is working on the issue.
- `job queue` shows a locked issue with no job here as `skip` ("locked by another factory"). It takes no slot and is never started.
- Rejecting a job (at intake or with `job reject`) and `job cancel` remove the `locked` label, as a best-effort step that never blocks the move. Merged jobs leave it.
- A failed job keeps its lock: its queue note now says to remove the `locked` label to start over.
- The label's name is `config.json` `labels.locked`, `locked` when the key is missing. `job` creates the label on its first claim if the repo doesn't have it.

### The installer
- Creates the `locked` label ("A factory is working on this issue"), and writes `"locked": "locked"` into a new `config.json` `labels`.

## 3.10.0

### The factory
- `job cancel <job>`, with your reason on stdin, ends a job you no longer want from any stage except `merging`, `merged`, `rejected` and `failed`. Before, only `needs-info` and `needs-human` jobs could be ended, with `job reject`, which works as before.
- It discards the job's unmerged work: it closes the job's tabs and PR, and deletes its worktree and its local and remote branch. It posts the reason on the issue, removes the factory labels and moves the job to `rejected`. The issue stays open, and `/factory hack <n>` works on it afterwards.
- If Orca, git or GitHub fails on the way, the job still ends. The command prints a `couldn't …` line for each step you have to do by hand.
- Ask for it with `/factory <anything>`, for example "cancel #12, I'll do it myself". The orchestrator never cancels a job by its own choice.

## 3.9.2

### The installer
- `/install-factory` and `/update-factory` find their own scripts wherever the skill is: in `~/.claude/skills/` or in a project's `.claude/skills/`. Their commands no longer name a fixed path.
- `/update-factory` offers to refresh the skills directory it was loaded from, instead of always `~/.claude/skills`.

## 3.9.1

### The factory
- The `reviewer-ux` agent no longer lists checks written for a different app. They told the UX reviewer to check flows, such as calendar connections and schedule proposals, that don't exist in your repo.

## 3.9.0

### The factory
- An autonomous job that can't go on, for example because its agent exited or was lost, moves to the new stage `paused` instead of staying in its stage. It holds no `concurrency` slot, so `/factory run --auto` starts the next issue. Other jobs behave as before.
- `job pause <job>` writes the reason to `paused.md`, comments on the issue and notifies you once. `job queue` lists the job as `wait`.
- `/factory run <n>` resumes a paused job. It runs `job unpause <job>`, which puts the job back in its stage and refuses when no slot is free. A new or restarted run never resumes one by itself.
- The dashboard shows a paused job in the "Needs human" column with its reason and the resume command, and the drawer lists `paused.md`. `/catchup` lists paused jobs under "Needs you".

## 3.8.0

### The factory
- `/factory run --auto` runs the queue unattended. It creates autonomous jobs, sends each spec to `spec-review`, and keeps running until you stop it. Every `autonomy.poll_minutes` (default 10) it looks for new issues, answered questions and specs approved by hand, taking all state from disk.
- `/factory approve <n>` approves the spec of an autonomous job and starts its build. Feedback on a job in `spec-review` through `/factory <anything>` has the spec-writer revise the spec, and you are notified when it's ready.
- `bin/job` gives the agents of an autonomous job their own footer: never ask, decide, and record each assumption under `## Assumptions`. Other jobs keep the same footer.
- On autonomous jobs the orchestrator answers a worker that stops without finishing from the spec and AGENTS.md, or orders it to finish. A blocked build, or a failed gate or CHANGES in the last round, gets `job retry` with a new builder, then `failed`.

## 3.7.0

### The factory
- `job merge` doesn't apply config.json `auto_merge` (risk, `deny_surfaces`, `escalate_paths`) to an autonomous job: it merges on every APPROVE. Syncing with the base, the merge gate and every `needs-human` on a conflict, failed gate or failed merge still apply. Other jobs keep the policy.
- `bin/job` ends the task header of an autonomous job's agents with `Autonomous: yes.`, in both `job spawn` and `job send`.
- The approver escalates on a `medium` or `high` risk rating or a `security` surface only when its task doesn't say `Autonomous: yes`. Its other ESCALATE rules apply to every job, and an ESCALATE still goes to `needs-human` with the `factory:needs-human` label.
- AGENTS.md's local policy paragraph says what autonomous jobs skip at merge and what still holds.

## 3.6.0

### The factory
- The dashboard knows the `failed` stage: a failed job shows in the "Needs human" column as a card with a dashed red border, the flag `failed` and the reason from `failed.md`, instead of the "unknown stage" banner. The drawer lists `failed.md` with the job files and marks it red.
- A `spec-review` card names the approve command, `factory/bin/job approve-spec <job>`, and the feedback command. A `needs-human` card from an autonomous run is flagged `parked · auto`.
- `/catchup` reads `autonomous`, `retries`, `failed.md` and the spec summary of a job awaiting approval. "Needs you" lists specs awaiting approval, failed jobs with their reason, and PRs parked from autonomous runs; "Failed or rejected" no longer repeats failed jobs.

## 3.5.0

### The factory
- Autonomous jobs count retries: `job create` writes `"retries": 0`, and the limit is `config.json` `autonomy.retries` (default 1).
- `job retry <job>` gives a stalled autonomous job (blocked build, or a failed gate or reviews wanting changes in the last round) a fresh build round with a new `max_rounds` allowance. A blocked `build.md` moves to `round-<n>/build-blocked.md`. It refuses once the retries are used up.
- The new `failed` stage: `job advance <job> failed`, with the reason on stdin, ends a stalled autonomous job with no retry left. It writes `failed.md`, comments on the issue and adds the `factory:failed` label to the issue and PR. The PR stays a draft and the worktree stays. A failed job holds no slot, shows as `skip` in `job queue`, and only leaves for `merged`, which removes the label.
- `config.json` `labels` gains `"failed": "factory:failed"`; `bin/job` falls back to that name when the key is missing.

### The installer
- Creates the `factory:failed` label.
- `update` counts a `failed` job as finished, so it doesn't block an update.

## 3.4.0

### The factory
- `config.json` gains an `autonomy` block (`poll_minutes` 10, `retries` 1), reserved for autonomous mode. `bin/job` falls back to these defaults when the block or a key is missing. Nothing uses the values yet.
- `job create <issue> --auto` records the job as autonomous (`"autonomous": true` in `job.json`).
- An autonomous job stops in the new `spec-review` stage after its spec. The stage waits on the user: it holds no concurrency slot, notifies, marks the Orca tab unread, shows as `wait` in `job queue` and as "spec awaiting approval" on the dashboard.
- `job approve-spec <job>` moves a `spec-review` job to `build`, starting round 1. It is the only way out of `spec-review` besides a merged PR.

### The installer
- `update` counts a `spec-review` job as waiting, so it doesn't block an update.

## 3.3.0

### The installer
- `/update-factory` skill (`installer/update-factory/SKILL.md`): fetches and verifies the newest release, runs its update plan, says the repo is already on that version when nothing would change, and otherwise asks about each edited file and applies the answers.
- The update plan has `up_to_date`: true when both records are at the release's version and an apply would change nothing.
- Kept edits are remembered: an update records the release content each kept file declined (`declined` in the records). The next plan classes such a file `kept`, with no question, until it or the release's content changes. A `kept` file may still be answered `replace`.

## 3.2.0

### The installer
- `install_factory.py update-skills <skills-dir>` plans, applies (`--apply`) and rolls back (`--rollback`) a refresh of the `install-factory` and `update-factory` skills to the release. It refuses symlinks in them, backs up to `factory-backups/` beside the skills directory and checks the refreshed installer's `--help`.

## 3.1.0

### The installer
- Local-only mode: the `local_only` answer (default `false`) keeps the factory out of git. `install` writes its ignore lines plus `/factory/` and `/AGENTS.md` to `.git/info/exclude`, never touches `.gitignore` and prints no `git add` step. It warns when `AGENTS.md` is already tracked, since an exclude line can't hide it.
- `factory/install.json` records the install mode as `mode`: `committed` or `local-only`.
- The update plan shows `mode`, `mode_source` and the missing `exclude` lines. An install without a recorded mode is detected as local-only when nothing under `factory/` is tracked and `.git/info/exclude` ignores `factory/`. In local-only mode, `update --apply` adds the exclude lines (with backup and rollback), records the mode, and prints no `git add` line or push note.

## 3.0.0

### The factory
- `/factory run` takes open GitHub issues labelled `factory` through intake, spec, build, gate, review and approval, with one worktree, branch and draft PR per issue.
- Every agent runs as its own Claude Code session in an Orca tab that the user can open and talk to. `job notify` alerts the user when an agent waits on them.
- `factory/checks.sh` runs the repository's own checks as the gate. Checks that share a test resource run one at a time through `factory/bin/locked`, and a busy resource is reported as BUSY, not as a failure.
- Reviewers are chosen by risk and surface, and read the diff from `factory/bin/job-diff`.
- A script-enforced policy decides what may merge without a human. Everything else is labelled `factory:needs-human` on the issue and the PR.
- Issues that GitHub lists as blocked by an open issue are held back.
- `/factory hack` makes a small change on the base branch when the user asks for it, and `/catchup` summarises recent factory activity.
- A dashboard shows jobs, stages and cost.

### The installer
- `/install-factory` detects the repository's stack, proposes checks and installs the factory.
- It records the installer version, the source commit and the hash of each installed file in `factory/install.json` and `.claude/factory-install.json`.
- `shipped-hashes.json` lists the hash of every version of every shipped file.
- Optional rtk: agent shell output can be compressed through `factory/bin/rtk-hook`, off by default.
- `install_factory.py update <repo> --apply <answers.json>` applies the update plan with an answer for every edited file. It keeps `config.json`, `checks.sh`, job state, deny rules, hooks and the project line, backs up every file it changes to `.claude/factory-backups/`, and rolls back after a failure, a signal or a failed verification.
- `install_factory.py update <repo> --rollback` restores an apply that was killed, from its backup.
- `install` on an existing factory points to `/update-factory` and the update command. With `--force` it still rewrites the factory and warns that `config.json` and `checks.sh` are rewritten.
- `installer/update-factory/scripts/fetch_release.py` downloads the newest release of `g23polar/factory` with `gh`, checks its checksum, its build attestation against the tag's commit and every archive member, extracts it and checks its `VERSION` and `COMMIT` against the tag.
