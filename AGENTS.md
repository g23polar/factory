# factory — rules for every agent

## Software factory

`/factory run` builds every open GitHub issue labeled `factory` through
intake → spec → build → gate → review → approve, one PR per issue. State is in
`factory/jobs/` (gitignored); `factory/bin/job` is its only writer. Checks:
`factory/checks.sh`. Dashboard: `cd factory && python3 -m http.server`, then
open http://localhost:8000/dashboard.html.

Each job works in its own git worktree, a full checkout of the repo at
`.worktrees/<job-id>` (gitignored). A tool run from the repo root that doesn't
read `.gitignore` sees those copies too; exclude `.worktrees/` in its config.

One Claude Code session in the main checkout, run inside Orca, is the factory's only
orchestrator. Each job's worktree is an Orca tab nested under it (stage and verdicts in
its status and comment, a `factory` pane running `factory/bin/job-watch`). Every factory
agent runs there as its own Claude Code session (`claude --agent <name>`), dispatched by
`factory/bin/job spawn` as an Orca orchestration worker: the user may open any agent's
tab and talk to it. An agent that needs the user runs `factory/bin/job notify <job>
"<agent>: <question>"`, then asks in its own tab and waits; it reports to the
orchestrator only with `worker_done`. Orca's own "agent needs input" alert is meant
to be off: `job notify` and the needs-info/needs-human moves are the factory's alerts. Nothing outside the factory builds
code or PRs here, except a quick change the user starts with `/factory hack`, which the
orchestrator commits straight to the base branch after `checks.sh` passes.
`/factory run --auto` runs the same queue unattended: it keeps polling for new issues and creates
autonomous jobs. A job created that way, with `factory/bin/job create <issue> --auto`, stops in
`spec-review` after its spec until the user types `/factory approve <n>` (or runs
`factory/bin/job approve-spec <id>`). Where other agents would ask the user, agents on autonomous jobs
decide and record each assumption in the file they write. A stalled autonomous job gets up to
`autonomy.retries` fresh build rounds with `factory/bin/job retry <id>`, then moves to `failed` (label
`factory:failed`, PR left as a draft) with `factory/bin/job advance <id> failed` and a reason on stdin.
An autonomous job the orchestrator can't move on (for example, its agent died) goes to `paused` with
`factory/bin/job pause <id>` and a reason on stdin, saved in `paused.md`. It holds no concurrency slot
and comes back only when the user types `/factory run <n>`, which runs `factory/bin/job unpause <id>`.

Every checkout of this repo on the machine shares its test resources. Run anything that
uses a shared one through `factory/bin/locked --max <seconds> <resource> <cmd>` (e.g.
`pg` for a test database, `sim` for a simulator; `checks.sh` already does for its
steps). It waits up to 10 minutes, then exits 75 ("busy", naming the holder): try again
later, never bypass it. `--max` is the kill guard: past it the whole run is killed (exit
124). Keep it near twice a normal run.

Local policy (`factory/config.json` `auto_merge`, enforced by `factory/bin/job merge`):
the factory merges a PR by itself only when intake rated it `low` risk, it has no
`security` surface, and its diff touches no `escalate_paths` pattern. Everything
else waits for a human, labeled `factory:needs-human`. Autonomous jobs (`job create
--auto`) skip these risk, surface and `escalate_paths` rules and merge on every
APPROVE; `protected_paths`, syncing with the base and the merge gate still hold, and
an ESCALATE still waits for a human with `factory:needs-human`. `factory/bin/`,
`factory/tests/`, `factory/checks.sh` and `factory/config.json` are protected: no
job may change them.

## Changing the installer

`factory/checks.sh` runs neither the installer tests nor the hash generator, so the gate
doesn't catch a mistake here. After any change under `installer/install-factory` or
`installer/update-factory`, `git add` the change (the generator sees only tracked files),
then run:

    python3 installer/release/shipped_hashes.py
    python3 -m unittest discover -q -s installer/install-factory/tests
    python3 -m unittest discover -q -s installer/release/tests

Commit the updated `installer/install-factory/shipped-hashes.json` with the change. The
installer tests take about 9 minutes (8m42s measured; `test_update.py` is 6 of them). Run the generator
again after merging the base branch. New install tests use the stubbed-verify helpers; the real `verify()`
is limited to two tests in `test_install_factory.py` and `test_manifest.py`, enforced by a test there.

Once `installer/install-factory/VERSION` is released (its tag `vX.Y.Z` exists), a change to
shipped files needs a `VERSION` bump and a section for the new version in
`installer/install-factory/CHANGELOG.md`. Shipped files are the tracked files under
`installer/install-factory` and `installer/update-factory`, except each skill's own `tests/`.
`python3 installer/release/release.py check-bump` checks this, and that the hash list is up to
date. CI runs it and the three test suites on pull requests and on `main`. It reports only: it
doesn't block a direct push.
