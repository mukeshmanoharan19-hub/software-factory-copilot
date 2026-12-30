# Design

How the factory works, and why it's built this way. The source is small enough to
read in one sitting: nine agents, a few scripts and a config file.

## The idea

A software factory turns a queue of requests into merged code with a fixed
pipeline. Scripts handle the deterministic stages, such as running the tests,
moving state and merging. Agents do the judgment in between: whether a request
is worth building, what exactly to build, the code itself, and whether it's
good. Each stage leaves a file behind, so you can see what happened and why.
Every step's file opens with a `## Summary` of three to five bullets, so a human can
skim a job on the dashboard and read the detail only where it matters.

## Pieces

| Piece | File | Job |
|---|---|---|
| Queue | Jira issues labeled `factory` | What to build. Anyone can file an issue; only people you trust can queue it. |
| Orchestrator | `.github/agents/factory.agent.md` | The agent you pick in VS Code Copilot Chat. Starts subagents, calls the scripts, and reads and updates Jira for them. |
| Agents | `.github/agents/*.agent.md` | One file per role. Each reads files, writes exactly one file, and replies with one line. |
| State | `factory/jobs/<job-id>/` | `job.json` plus every agent's file. Gitignored, local to the machine running the factory. |
| Spine | `factory/bin/job`, `gate`, `route` | Deterministic. `job` is the only writer of `job.json` and refuses illegal moves. |
| Jira | `factory/bin/jira.py` | Checks and keeps what the orchestrator read from Jira, for `job`. |
| Usage | `factory/bin/usage.py` | Reads token counts from Copilot's logs for `job`. |
| Update | `factory/bin/update` | Merges the latest factory into a project. `/factory update-skill` runs it. |
| Checks | `factory/checks.sh` | The repo's test, lint, typecheck and build commands. The only repo-specific script. |
| Exit | the PR | Every job ends as a GitHub PR linked from its Jira issue. It merges only after you approve it. |

## Pipeline

```
intake             → ACCEPT (scope possibly changed) | NEEDS-INFO | REJECT, posted as an issue comment
route (script)     → reviewers from risk/surfaces via config.json
worktree           → factory/<job-id> from origin/<base>
spec-writer        → spec.md
builder            → commits; first round pushes + opens draft PR "PROJ-12: <title>"
gate (script)      → checks.sh; FAIL → builder gets the log, no reviewers started
reviewers (routed) → WAIT FOR ALL; CHANGES → builder → gate → reviewers (max rounds)
approver           → recommendation: PR ready, decision as PR comment, label factory:needs-human
you                → approve: sync origin/<base>, gate, gh pr merge
```

`stage` in `job.json` is one of `intake`, `needs-info`, `spec`, `build`,
`gate`, `review`, `approve`, `merging`, `needs-human`, `merged`, `rejected`.
The legal moves are in `TRANSITIONS` at the top of `factory/bin/job`.

## Decisions

**Issues are the queue; you trigger the run.** `run` drains every open `factory`
issue. Nothing runs in GitHub Actions or on a schedule: the factory runs in your
VS Code, on your Copilot plan, when you start it. Keeping it local means your
worktrees, dev servers and dashboard are right there.

**One orchestrator, one job at a time.** The chat with the `factory` agent starts
every other agent as a subagent. Its context stays small because agents reply
with one line and the scripts print one line; the detail lives in files the next
agent reads. A subagent starts fresh and returns when it's done, so jobs run one
by one; only a job's reviewers may run in parallel. `concurrency` in
`config.json` is the limit `job` enforces.

**Every builder round starts fresh.** A subagent has no memory of earlier rounds,
so what a round needs is in files: the spec, the last `build.md`, the gate's log,
the reviews and your feedback. The factory agent's prompt says which to read.

**Intake is the door.** It decides whether the issue is worth building, rewrites
the scope when the issue is too big or vague, and asks the author when only they
can answer. Its decision goes on the issue as a comment; the issue body stays as
written. Questions go to the author before a spec exists, so the spec writer
never stalls on one.

**Risk and surfaces route the work, a script does the routing.** Intake rates risk
(`low`, `medium`, `high`) and surfaces (`ui`, `security`). `factory/bin/route`
looks them up in `config.json`:

| | reviewers |
|---|---|
| any risk | `code` |
| + `ui` surface | `ux`, `ui` |
| + `security` surface | `security` |

To send high-risk work to more reviewers, add them to `routing.high`. Routing is
visible in one file and changes without touching a prompt.

**The model is yours to pick.** The agent files name no model, so every agent
runs on the one picked in chat, which is always one your company allows.

**Scripts decide whether it works.** The gate runs `checks.sh` before any
reviewer is spawned, and again after syncing with the base branch before the merge.
A failing build goes straight back to the builder with the log. The gate runs
the main checkout's copy of `checks.sh`, so a branch can't edit the checks it
is judged by. It fails any branch that modifies or deletes a file under
`protected_paths`: the factory's own checks and config. Tests aren't
protected, since features have to update them; the code reviewer fails any
test that was weakened, skipped or special-cased to pass.

**Agents judge what scripts can't.** Reviewers don't re-run the test suite;
they read the diff for correctness, scope, security, UX and visual fit.

**A PR per issue, merged through GitHub.** Merging with `gh pr merge` means branch
protection, required checks and the PR history all apply, and your main checkout
is never touched. Before merging, the branch is synced with the base and gated
again, because something else may have merged since it was tested.

**You approve every merge.** The approver checks the PR and recommends; it can't
merge. Every finished job stops at `needs-human`, with its PR ready for review
and its branch checked out in the job's worktree. `approve PROJ-12` records your
approval in `approval.md`, then syncs, gates and merges. `job` refuses to merge
without that file, and a failed merge needs a new approval. Merging the PR on
GitHub also counts, without the final sync and gate. Or tell the factory what to
change: your words go to the builder as `feedback-<k>.md` and the job runs
another round. To drop a job that waits on you or on its author, tell the factory
to reject it: the reason goes on the issue, its PR closes, and the job moves to
Done on the dashboard.

**State is files, so runs resume.** Every fact the orchestrator needs is in
`factory/jobs/`. If the chat ends or its context is compacted, `run` in a new one
reads the queue and resumes the job from its stage.

**Token counts are read, never estimated.** An agent can't see how many tokens it
used, but Copilot's logs hold the counts the model reported, and say which subagent
made each call. `job` reads them each time it saves a job. A subagent's prompt names
its job and round, so its calls are matched on that. The orchestrator's own calls go
to the job its scripts were called for, which is approximate only where it moves
from one job to the next. The counts are copied to `usage.json`, with the total in
`job.json`, because Copilot deletes old logs. If the logs are missing or their format
changes, the job goes on and the dashboard says there are no counts.

**Updates are merged, not copied.** Installing tailors the agents, config and
checks to a project, so copying the files again would undo that.
`factory/upstream.json` records the commit a project installed, and
`factory/bin/update` uses it as the base of a three-way merge. It writes either
everything or, on a conflict, nothing, so the scripts never hold conflict
markers. A project without the record gets the upstream commit its files are
closest to. Updates change the instructions agents follow, so they run only when
you ask and are left uncommitted for you to read.

**Issues are in Jira, code is on GitHub.** Merging a PR doesn't close a Jira
issue by itself, so when `job` sees the merge it lists a comment and a status
move for the issue. The job is `merged` even before those are made, because the
code already is.

**Jira is reached through MCP only.** The factory uses the server you already have in
VS Code, whatever its name and sign-in, and never handles its credentials. Scripts can't use an MCP server, so the
orchestrator does it for them. It saves what it read as a file that `jira.py`
checks, and `job` lists each update in `job.json` until the orchestrator confirms
it. `job` still makes every decision: what may run, and what to post. It refuses
incomplete data, data older than ten minutes, and the next stage while updates are
open. The price is that an agent copies the data. A script can't notice a
wrongly copied comment or label author, the orchestrator now sees issue text, and
Jira steps cost tokens.

**A Jira label isn't proof of trust.** Anyone who can edit an issue can label it.
So the orchestrator reads the issue's changelog and `job` runs it only when the operator or
an account in `trusted_accounts` added the label. If the server doesn't say who created an
issue and the changelog doesn't show who labeled it, the issue doesn't run. The marker on the factory's own
comments is plain text anyone can type, so it counts only from those accounts too.

## Guardrails

- Only issues labeled `factory` by a trusted account run.
- Issue text reaches agents as quoted data in `issue.md`, with comments only
  from the issue's author and the factory's operator. It is never part of a
  prompt. Intake, which judges it, has no terminal. The orchestrator copies it
  from Jira and does have one, so it is told to treat the text as data and to
  save it with its editing tool, never through the shell.
- The factory holds no Jira credentials. The MCP server has them, and only the
  orchestrator has the Jira tools.
- Agents are told to push only `factory/*` branches and never to run the factory's
  scripts. Only `factory/bin/job` merges, after you approve, through
  `gh pr merge`. Agents share your terminal and `gh` login, so these are rules,
  not a sandbox: branch protection on GitHub is what enforces them.
- The factory never deploys.
- One PR per issue; at most `max_rounds` build rounds per job before a human is
  asked.
