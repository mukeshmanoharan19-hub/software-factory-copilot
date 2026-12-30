# Software Factory for VS Code Copilot and Jira

A software factory that works through your Jira issues. Label an issue
`factory`, pick the `factory` agent in VS Code Copilot Chat, and send `run`.
Agents decide whether it's worth building, write a spec, build it, test it with
your own checks, review it, and open a pull request on GitHub. Nothing merges
until you approve it.

## Install

Open your project in VS Code, switch Copilot Chat to agent mode, and paste:

```text
Install this software factory in this project from the reference repository:

https://github.com/mukeshmanoharan19-hub/software-factory-copilot
```

Copilot reads [`INSTALL.md`](INSTALL.md), copies the agents, scripts and
dashboard, fills `factory/checks.sh` with your project's real test, lint,
typecheck and build commands, connects your Jira project, tailors the reviewers
to your stack, and checks that `checks.sh` passes on your branch.

You need:

- VS Code with GitHub Copilot, agent mode, and custom agents with subagents.
- A Jira project, connected to VS Code through [an MCP server](#jira). If you
  already have one in `mcp.json`, the factory uses it as it is.
- The code on GitHub, and an authenticated [`gh`](https://cli.github.com/) that
  can push to it.
- `python3` 3.10 or later.
- For projects with a UI, the `agent-browser` CLI, so the UX and UI reviewers can
  open pages.

Then set up [Jira](#jira) and [VS Code](#vs-code).

## The loop

```
Jira issues labeled `factory`
        │
        ▼
intake ── NEEDS-INFO → asks the author on the issue, waits for a reply
        │ REJECT     → says why on the issue, removes the label
        ▼ ACCEPT, maybe rescoped; rates risk + surfaces
route (script)    picks reviewers from config.json
        ▼
spec-writer → spec.md
        ▼
builder → commits, pushes, opens a draft PR "PROJ-12: <title>"
        ▼            ▲
gate (script) ─FAIL──┤  factory/checks.sh; no reviewer runs on a failing build
        ▼ PASS       │
reviewers ─CHANGES───┘  code, + ux & ui on UI changes, + security
        ▼ all PASS
approver → recommendation, PR ready for you, issue labeled factory:needs-human
        ▼
you ── approve  → sync with the base branch, gate again, gh pr merge
    ├─ feedback → back to the builder
    └─ reject   → PR closed
```

One chat runs the factory, one job at a time. Each job gets its own git worktree
and branch. All state lives in `factory/jobs/`, so if the chat ends, `run` in a
new one picks the job back up.

## Commands

Pick `factory` in the Copilot Chat agent picker, then send:

```
run               drain the queue: every open `factory` issue, one by one; also resumes
run PROJ-12       one issue now
approve PROJ-12   approve that issue's PR and merge it
update-skill      pull the latest factory into this project
<anything else>   talk to the factory: ask about jobs, give feedback, file a feature
```

Every finished job waits for you. Review its PR, or try the branch in
`.worktrees/<job-id>`, where it is checked out. `approve PROJ-12` syncs it with
the base branch, runs the checks again and merges it. You can also merge the PR
on GitHub, which skips that last sync and check. To change a PR, tell the
factory what you want. To drop a job that waits on you or on its author, tell
the factory to reject it.

## Update

In your project, send this in Copilot Chat, with any agent that can use the
terminal:

```
/factory update-skill
```

It gets the latest version of this repository and merges it into the factory
files in your project. Your changes to the agents stay, your values in
`config.json` win, and `checks.sh` is never touched. If you and this repository
changed the same lines, nothing is written until you choose which to keep. The
result is left uncommitted for you to review, commit and push.

It won't run while a job is in progress, or over uncommitted changes to files it
needs to update. `factory/upstream.json` records which version you have.

If you installed the factory before this command existed, run this once from your
project's root; after that the command is there:

```bash
curl -fsSL https://raw.githubusercontent.com/mukeshmanoharan19-hub/software-factory-copilot/main/factory/bin/update -o factory/bin/update
chmod +x factory/bin/update && factory/bin/update
```

## Jira

The `factory` agent reads and updates Jira through the MCP server you have set up
in VS Code.

**You already have one.** Keep your `mcp.json` and your token as they are; the
factory never reads either. Only the server's name matters: the agent can use
servers named `atlassian`, `jira` or `mcp-atlassian`. If yours has another name,
add `<server name>/*` to the `tools` line at the top of
`.github/agents/factory.agent.md`. For a server named `company-jira`:

```yaml
tools: [read, search, edit, execute, agent, todo, company-jira/*]
```

The server has to be able to search with JQL, read an issue with its comments and
changelog, say which account it is connected as, and create, comment on, label and
move issues. A read-only server isn't enough.

**You have none.** Add Atlassian's to `.vscode/mcp.json`, start it from that file,
and sign in when the browser opens:

```json
{
  "servers": {
    "atlassian": {
      "type": "http",
      "url": "https://mcp.atlassian.com/v2/mcp"
    }
  }
}
```

If your organization limits MCP servers in Copilot, it has to allow the one you use.

Then fill in `factory/config.json`:

```json
"jira": {
  "url": "https://acme.atlassian.net",
  "project_key": "PROJ",
  "issue_type": "Task",
  "done_status": "Done",
  "trusted_accounts": []
}
```

To check the connection, ask the `factory` agent "what needs me?". It searches
your project's issues.

The factory comments on the issue, labels it when it needs someone, links the
PR, and moves the issue to `done_status` once the PR merges. Set `done_status` to
`""` to leave the status alone.

- **Who can queue work.** Anyone who can edit a Jira issue can label it, so the
  label counts only when you, or an account id in `trusted_accounts`, added it.
  The factory tells you the account id of anyone it skips. `["*"]`
  trusts everyone who can edit the project's issues.
- **Edits after labeling.** Someone else can still change an issue's text after
  you label it. Read the issue when you label it, and the PR before you approve.
- **An agent does the copying.** Scripts can't use an MCP server, so the `factory`
  agent hands them what it read, including who added a label, and makes the
  updates they list. They refuse incomplete or old data, but can't tell whether
  the agent copied it correctly.
- **Your access.** The agent acts in Jira as the account your server is connected
  as, and can reach what that account can. With a shared service account, add your
  own account id to `trusted_accounts`, or labels you add won't count. Copilot asks before it uses a tool that changes something, unless you
  allow it for good.

## VS Code

**Terminal approvals.** By default Copilot asks before it runs commands. To let
the factory's own scripts through while still being asked about every merge, add
this to your **User** settings:

```json
"chat.tools.terminal.autoApprove": {
  "factory/bin/job": true,
  "factory/bin/gate": true,
  "factory/bin/route": true,
  "factory/bin/job approve": false,
  "factory/bin/job merge": false
}
```

`gate` runs `factory/checks.sh`, and so the code the builder wrote. The builder's
and reviewers' other commands still ask. Allowing everything makes runs
unattended, but then nothing stops an agent's command before it runs: do that
only in a container or VM.

**Company policy.** Your organization can turn off things the factory needs. Run
`Developer: Policy Diagnostics` from the Command Palette and check:

| Policy | Effect on the factory |
|---|---|
| `ChatAgentMode` | Off: the factory can't run. |
| `ChatStrictPluginOnlyCustomization` | On: agents in `.github/agents/` may not load. |
| `ChatToolsTerminalEnableAutoApprove` | Off: you confirm every command. |

**Token usage.** The factory reads how many tokens each model call used from the
logs Copilot keeps on your computer, in `~/.copilot/session-state`. There is
nothing to turn on, and jobs that ran before you installed this are counted too,
as long as their logs are still there. The factory copies only the counts, model
names and times.

If that folder has no logs of your chats, your VS Code runs them the older way,
which logs only while this **User** setting is on (reload the window after):

```json
"github.copilot.chat.agentDebugLog.fileLogging.enabled": true
```

Copilot then keeps logs of your chats, including their text, in VS Code's storage
folder. The setting is experimental, and work done while it was off can't be
counted later.

**Model.** Every agent uses the model you pick in chat. To give one agent another
model your company allows, add `model:` to its file in `.github/agents/`.

## What's in here

```
.github/agents/
  factory.agent.md            the orchestrator, the one you pick in chat
  intake.agent.md             worth building? at what scope? risk + surfaces
  spec-writer.agent.md        spec.md
  builder.agent.md            code, commits, the PR, build.md
  reviewer-code.agent.md      correctness, simplicity, tests
  reviewer-security.agent.md  only when intake flags `security`
  reviewer-ux.agent.md        only when intake flags `ui`
  reviewer-ui.agent.md        only when intake flags `ui`
  approver.agent.md           checks the PR and recommends; you approve
.github/skills/factory/
  SKILL.md                    the /factory update-skill command
factory/
  config.json                 Jira project, rounds, labels, routing, protected paths
  checks.sh                   your repo's checks (the installer fills it in)
  bin/job                     the only writer of job.json; refuses illegal moves; merges
  bin/gate                    runs checks.sh in a job's worktree → round-N/checks.md
  bin/route                   risk + surfaces → the job's reviewers
  bin/update                  merges the latest factory into your project
  bin/jira.py                 checks what the factory agent read from Jira
  bin/usage.py                reads token counts from Copilot's logs
  dashboard.html              the board
tests/                        tests for the scripts: python3 -m unittest discover tests
INSTALL.md                    instructions for the installing agent
DESIGN.md                     how it works and why
```

[`DESIGN.md`](DESIGN.md) explains each decision.

## Dashboard

```bash
cd factory && python3 -m http.server --bind 127.0.0.1
```

Open <http://localhost:8000/dashboard.html>. Each job is a card with its issue
and PR, a row of gate and review chips per round, its risk, its time and the
tokens it used. Click a card to read every file the job wrote; each one opens
with a short summary of what happened in that step.

**Token usage**, at the top of the list in an open card, breaks a job's tokens
down by agent, round and model. The header shows the total for all jobs. The
numbers come from [Copilot's logs](#vs-code), and are updated whenever the
factory moves a job. `factory/bin/job usage` updates them now and prints the same
breakdown; `factory/bin/job usage PROJ-12` does it for one job. If your Copilot
logs are somewhere unusual, set `COPILOT_HOME` to the folder that holds
`session-state`, or `FACTORY_COPILOT_LOGS` to VS Code's `debug-logs` folder.

## Safety

- It opens real PRs, merges the ones you approve, and uses your Copilot
  allowance. Start with one or two small issues.
- Only issues labeled `factory` by someone you trust run. Issue text reaches the
  agents as quoted data, never as their instructions.
- The factory pushes only `factory/*` branches, merges only what you approve,
  through `gh pr merge`, and never deploys.
- Those rules guard against mistakes, not a hostile agent: agents share your
  terminal and your `gh` login. Protect the base branch on GitHub so that a merge
  needs a review. PRs open under your login, so a colleague has to give it before
  you send `approve`.
