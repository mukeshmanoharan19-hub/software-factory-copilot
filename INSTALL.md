# Install the software factory

You are a coding agent installing this factory into the user's project. Copy
what's generic, adapt what's repo-specific, verify it, and report. Work in the
project's root. Don't clone this repository.

The source is the repository the user pointed you at. If given a GitHub URL,
build the raw URL for a file by swapping `github.com` for
`raw.githubusercontent.com`, dropping the `/tree/<branch>` segment, and
keeping the rest of the path: `https://github.com/<org>/<repo>/tree/<branch>/<dir>/<path>`
becomes `https://raw.githubusercontent.com/<org>/<repo>/<branch>/<dir>/<path>`.

## 0. Check the project

Stop and tell the user if any of these fail:

- It's a git repo with an `origin` on GitHub, and `gh auth status` shows a user
  who can push to it.
- Its default branch (`gh repo view --json defaultBranchRef`) exists on
  `origin`.
- The user's issues are in Jira, at an `https` address, and VS Code reaches it
  through an MCP server, or can (step 2).
- `python3 --version` is 3.10 or later. The scripts use only the standard
  library.
- None of the files in step 1 already exist. If one does, show the user the
  clash and ask before overwriting.

## 1. Copy

Copy these files to the same paths in the project, unchanged:

```
.github/agents/factory.agent.md
.github/agents/intake.agent.md
.github/agents/spec-writer.agent.md
.github/agents/builder.agent.md
.github/agents/reviewer-code.agent.md
.github/agents/reviewer-security.agent.md
.github/agents/reviewer-ux.agent.md
.github/agents/reviewer-ui.agent.md
.github/agents/approver.agent.md
.github/skills/factory/SKILL.md
factory/config.json
factory/checks.sh
factory/bin/job
factory/bin/gate
factory/bin/route
factory/bin/jira.py
factory/bin/usage.py
factory/bin/update
factory/dashboard.html
```

```bash
REPO=mukeshmanoharan19-hub/software-factory-copilot BRANCH=main
SHA=$(git ls-remote "https://github.com/$REPO" "refs/heads/$BRANCH" | cut -f1)
SRC=https://raw.githubusercontent.com/$REPO/$SHA
for f in <the paths above>; do
  mkdir -p "$(dirname "$f")" && curl -fsSL "$SRC/$f" -o "$f"
done
chmod +x factory/checks.sh factory/bin/job factory/bin/gate factory/bin/route factory/bin/update
printf '{\n  "repo": "https://github.com/%s",\n  "branch": "%s",\n  "commit": "%s"\n}\n' "$REPO" "$BRANCH" "$SHA" > factory/upstream.json
```

`factory/upstream.json` records the installed version, which
`/factory update-skill` needs to merge later versions. Commit it with the rest.

Don't copy `README.md`, `DESIGN.md`, `INSTALL.md` or `tests/`. They belong to
the reference, not the user's project.

## 2. Adapt

**`factory/checks.sh`.** Replace the placeholder with the project's real
checks: install dependencies if a fresh worktree needs them, then lint,
typecheck, tests and build, whichever the project has. Find them in
`AGENTS.md`, `.github/copilot-instructions.md`, `package.json` scripts,
`Makefile`, `pyproject.toml` and CI config. The script runs with a job's
worktree as its working directory. It must be non-interactive, must not rewrite files (no `--fix`, no
`--update-snapshots`), and must exit non-zero on any failure. Keep
`set -euo pipefail`.

**`factory/config.json`.**

- `base_branch`: the default branch.
- `merge_method`: `merge`, `squash` or `rebase`, one the repo allows
  (`gh api repos/{owner}/{repo} --jq '{allow_merge_commit, allow_squash_merge, allow_rebase_merge}'`).
- `protected_paths`: keep the two factory entries and don't add the project's
  tests. Features legitimately change existing tests (a new required field
  changes every fixture), and a protected test blocks the job with no way
  through. The code reviewer catches weakened or special-cased tests instead.
  Add a path only when no job should ever change it. They are fnmatch
  patterns, so `*` also matches `/`.
- `ports`: move `base` if the project already uses ports 5100–5199.
- `jira`: ask the user for `url` (e.g. `https://<site>.atlassian.net`),
  `project_key`, an `issue_type` the project has, and the `done_status` a merged
  issue moves to (`""` leaves the status alone). Ask who besides the user may
  queue work and put their account ids in `trusted_accounts`; don't use `"*"`
  unless the user asks for it.
- Leave `concurrency`, `max_rounds`, `routing` and `surface_reviewers` as they
  are unless the user asks.

**The Jira MCP server.** The `factory` agent uses the Jira connection the user
already has in VS Code. Look for it in `.vscode/mcp.json` or `.mcp.json`, or ask:
it can also be in their user configuration (`MCP: Open User Configuration`).

- **They have one**, under any name and with any sign-in, such as a token in an
  environment variable: leave `mcp.json` as it is. Make sure the `tools` line of
  `.github/agents/factory.agent.md` has `<server name>/*`, with the name exactly as
  in that file. `atlassian`, `jira` and `mcp-atlassian` are there already; add any
  other. Never ask for the token, print it or write it to a file.
- **They have none**: add Atlassian's to `.vscode/mcp.json`, keeping the other
  servers. The user starts it from that file and signs in in the browser:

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

**Agents.** The checklists are general on purpose. Tailor them to the stack
without changing their structure, file names, frontmatter, first-line formats or
one-line replies:

- `reviewer-security.agent.md`: this project's hot spots (its auth, its data access
  rules, its payment and webhook code, where user input meets queries or HTML).
- `reviewer-ui.agent.md`: where the design tokens, theme and shared components live.
- `reviewer-ux.agent.md`: the kinds of users the app has.
- `approver.agent.md`: what a human must always see in this project, added to the
  list of things to point out.
- `intake.agent.md`: one line under **Decide** saying what the project is for, so
  intake can tell what belongs. Say there whether tests, CI and development-only
  dependencies belong too, or intake may reject issues that ask for them.

**`AGENTS.md`** (or `.github/copilot-instructions.md`, whichever the project
uses; create `AGENTS.md` if neither exists). Every agent reads it. Make sure it
says:

- how to set up a fresh checkout (install dependencies, env files to copy);
- how to start the dev server on a given port, if the project has one;
- the validation commands, matching `factory/checks.sh`.

Then add a short section:

```markdown
## Software factory

The `factory` agent in VS Code Copilot Chat builds every open Jira issue labeled
`factory` through intake → spec → build → gate → review → approve, one PR per
issue. Send it `run`. State is in
`factory/jobs/` (gitignored); `factory/bin/job` is its only writer. Checks:
`factory/checks.sh`. Dashboard: `cd factory && python3 -m http.server --bind 127.0.0.1`, then
open http://localhost:8000/dashboard.html.

Each job works in its own git worktree, a full checkout of the repo at
`.worktrees/<job-id>` (gitignored). A tool run from the repo root that doesn't
read `.gitignore` sees those copies too; exclude `.worktrees/` in its config.

The `factory` agent reaches Jira through the `<server name>` MCP server set up in VS
Code. Start it before a run.
```

**`.gitignore`.** Append these lines, skipping any it already has:

```gitignore
/factory/jobs/
/.worktrees/
```

`factory/jobs/` is runtime state (job metadata, specs, reviews, check logs)
local to the machine running the factory. Each job's worktree is a full
checkout in `.worktrees/<job-id>`. Neither belongs in the repo. Everything you
copied in step 1 does: the agents in `.github/agents/` and the rest of `factory/`
are part of the project and get committed, so ignore only these paths.

## 3. Verify

1. In the project root, on the current branch, `bash factory/checks.sh` exits 0.
   If it fails there, the factory can never pass a job: fix the
   script (not the project) or tell the user what's broken.
2. `factory/bin/job queue` stops with `search Jira first` and a JQL query that
   names the user's project. Any other message is a mistake in `config.json`. If
   you have the Jira tools, run that query with them and check that it
   works; otherwise tell the user to start the server.
3. Each file in `.github/agents/` has only these frontmatter keys: `name`,
   `description`, `tools`, `user-invocable`, and `argument-hint` on the factory
   agent (plus `model` if the user asked for one).
4. `python3 -m json.tool factory/config.json` succeeds.
5. `git check-ignore factory/jobs/x .worktrees/x` prints both paths, and
   `git status --porcelain --untracked-files=all` lists every file from step 1
   as committable.

## 4. Hand over

Stay on the branch the user is on: don't create or check out another branch.
Commit the install there with a one-line message and show the user the diff.
Ask before pushing: the factory branches every job from `origin/<base_branch>`,
so the install must be on that branch there before the first run.

Then tell the user, in a few lines:

- Set the terminal approvals from the reference README's "VS Code" section in
  their User settings, or confirm each command. Don't change their settings for
  them. `job approve` and `job merge` should always ask.
- The dashboard shows token usage from the logs Copilot keeps in
  `~/.copilot/session-state`; nothing needs turning on. If there are no logs of
  their chats there, see "Token usage" in the reference README.
- Run `Developer: Policy Diagnostics` and check that company policy leaves agent
  mode (`ChatAgentMode`) on and doesn't limit customizations to plugins
  (`ChatStrictPluginOnlyCustomization`), which can keep these agents from loading.
- Protect the base branch on GitHub so that a merge needs a review. PRs open
  under the user's login, so a colleague has to give it.
- For UI work, install the `agent-browser` CLI, which the builder and the UX and
  UI reviewers use to look at pages.
- Label one or two small Jira issues `factory`, pick the `factory` agent in
  Copilot Chat, and send `run`.
- To get later versions of the factory, send `/factory update-skill`.
- Every job ends as a PR. Each one waits, its issue labeled
  `factory:needs-human`, until they approve it with `approve PROJ-12`, which
  merges it, or tell the factory what to change.
