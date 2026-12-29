---
name: factory
description: Software factory commands. `/factory update-skill` pulls the latest Software Factory Copilot into this project. Use only when the user asks to update the factory itself.
argument-hint: "update-skill"
disable-model-invocation: true
---

# /factory

`update-skill` is the command handled here. For anything else (`run`,
`approve PROJ-12`, a question): if you are the `factory` agent, follow your own
instructions; if not, tell the user to pick `factory` in the agent picker and
send it there. With no command, say what `update-skill` does and ask.

## update-skill

Updates the factory's files in this project from the repository it was installed
from. The project's own changes to them are kept. Work from the project's root,
in the main checkout.

1. Run `factory/bin/update`. If it refuses (a job is running, uncommitted
   changes, no network), tell the user why and stop. Don't stash, commit or
   discard their work to get past it.
2. If it prints `CONFLICT`, nothing was changed. For each file, show the user
   both versions in a line or two and recommend one. Once they have chosen, run
   it again with `--mine <path>` or `--theirs <path>` for each file. Never choose
   for them, and don't edit the files by hand.
3. Check the result: `python3 -m json.tool factory/config.json` and
   `factory/bin/job summary` must both succeed. If one fails, show the error and
   stop.
4. Tell the user, briefly: what changed, from the listed commits and
   `git diff`; every `note` line; and any new setup the `INSTALL.md` diff asks
   for. That diff describes what may be needed: do none of it without asking.
5. Leave the changes uncommitted for the user to review. Commit or push only if
   they ask. Jobs branch from `origin/<base_branch>`, so the update should be
   pushed there before the next run.
6. Tell them to start a new chat before the next `run`: this one still has the
   old agent instructions.
