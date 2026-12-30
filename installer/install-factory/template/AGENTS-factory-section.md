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
`factory/bin/job create` locks the issue it takes with the `locked` label, so no other factory on the
same remote starts it; rejecting or cancelling the job removes the `locked` label, and removing it by hand
frees a stale lock. (The `locked` label is unrelated to `factory/bin/locked`, the test-resource lock.)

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
