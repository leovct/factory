# Your first factory

## Before you start

Install [herdr-core](https://github.com/herdrdev/herdr-core) (`hc` 0.1.20 or newer), [rodeo](https://github.com/pkieltyka/rodeo), Python 3.11+, Git and a coding harness. Sign in to the harness or configure its provider. [Harness installation sources](../skill/harnesses.toml)

`hc` holds a message while you have an unsent draft in the pane it targets. Set `draft_wait = 600` or more in the `hc` config file named by `factory.py check`. Submit or clear unfinished drafts to let messages arrive. When the hold expires, `hc` can submit the draft together with the message.

The default `full` permissions assume a safe machine such as a sandbox or VM. Choose `guarded` to keep the harness guard for Claude Code and Codex. [Member permissions](../skill/references/cmd_setup.md#permissions)

## Install the skill

Install the skill in the harness that will run the operator. Factory supplies each member's instructions at launch.

### With the skills CLI

With Node.js, one command installs it from GitHub:

```bash
npx skills add pkieltyka/factory -g
```

- **`-g`** installs it for your user, so it works in every project. Without it, the skill goes into the current project only.
- **Harnesses:** it asks which agents to install for, and preselects the ones it detects. It puts the skill in `~/.agents/skills/factory`, which Codex reads, and links `~/.claude/skills/factory` to it for Claude Code. Pick Antigravity CLI to also link `~/.gemini/config/skills/factory`.
- **Updating:** run the same command again. It replaces the installed copy after you confirm.
- **Without prompts:** name the agents, for example `npx skills add pkieltyka/factory -g -a claude-code codex -y`.

### By hand

For pi, omp or OpenCode, or without Node.js, copy the skill yourself. Clone this checkout somewhere separate from your project:

```bash
git clone https://github.com/pkieltyka/factory
cd factory
```

### Operator harnesses

The pane where you run setup becomes the operator when you run `up`. These are the skill paths and invocations for each harness.

| Harness | Install the skill at | Enter in its conversation |
|---|---|---|
| Claude Code | `~/.claude/skills/factory` | `/factory setup` |
| Codex | `~/.agents/skills/factory` | `$factory setup` |
| pi | `~/.pi/agent/skills/factory` | `/skill:factory setup` |
| omp | `~/.omp/agent/skills/factory` | `/skill:factory setup` with skill commands enabled |
| [OpenCode](https://opencode.ai/docs/skills/#loading) | `~/.config/opencode/skills/factory` | `@factory setup` |
| Antigravity CLI (agy) | `.agents/skills/factory` in the project or `~/.gemini/config/skills/factory` | `/factory setup` |

From the factory clone, copy `skill/` to the corresponding path. For example, for a fresh Claude Code install:

```bash
mkdir -p ~/.claude/skills
test ! -e ~/.claude/skills/factory && cp -R skill ~/.claude/skills/factory
```

The copy needs a path that does not exist yet, and the second line does nothing when it does. Copying onto an existing folder would put `skill/` inside it and leave the old skill as the one that runs. If the folder is already there, decide that you want to replace it, move it away, and run the line again. If another tool installed it, change it with that tool.

You can symlink the skill directory instead. After pulling an update, refresh a copied installation from the checkout. To load changed instructions for a running member, finish its current work, stop it with `factory.py down NAME`, and start it with `factory.py up NAME`.

### Codex operator access

If the Codex sandbox blocks access to `hc`, you can approve a single run or save a reusable prefix for a recurring operation. Use `python3`, the absolute path to the installed script, and the subcommand in the prefix. Review it before saving and keep the script outside the sandbox's writable roots. A saved allow runs matching commands outside the sandbox. [Codex rules](https://developers.openai.com/codex/rules)

The prefix `["python3", "/absolute/trusted/install/scripts/factory.py", "inbox"]` covers both examples.

```bash
python3 /absolute/trusted/install/scripts/factory.py inbox 10
python3 /absolute/trusted/install/scripts/factory.py inbox 20 --for operator
```

Approve `status`, `inbox` or `say` separately as needed. Run each command standalone so the prefix matches. Keep team-changing operations such as `up` and `down` under separate approvals. Writable roots and Unix socket access are separate permissions. [Codex permissions](https://developers.openai.com/codex/permissions) · [Member permissions](../skill/references/cmd_setup.md#permissions)

## Back up agy trust settings

Before starting agy in an untrusted workspace, back up `~/.gemini/antigravity-cli/settings.json` if it exists. Do this before starting an agy operator and before launching agy members in untrusted workspaces, including new worktrees. In agy 1.5.13, accepting a new workspace can rewrite `trustedWorkspaces` and remove unrelated entries.

## Form the team

From the project directory, run `rodeo --session first-factory`. Start your signed-in harness in its pane.

If your agy operator shows a trust dialog, accept it yourself only if you trust the workspace. Right after accepting, compare `trustedWorkspaces` with your backup, if you made one. Restore any missing entries and keep the new workspace entry.

Enter `/factory setup` using the spelling for your harness. Give the operator your goal, the available harnesses and the work you want ready. For a first team, Small and the built-in `TODO.md` tracker are enough to start. Setup can use your existing team. For a new one it explains Small, Standard, Elite and Custom, then asks whether the work has a graphical app or a terminal UI, whether a decision needs research and what proves the work is done. Then it checks which harnesses are installed and suggests a model for each role. It writes nothing until you agree to the roster it shows you, asks before it commits, and leaves starting the team to you. [Team starting points](../skill/references/cmd_setup.md#team-starting-points)

To turn off prompt suggestions for your Claude Code operator, set `"promptSuggestionEnabled": false` in your own `.claude/settings.local.json` in this project.

If your operator is omp, run `omp config set paste.largeMenuThreshold 0`. At the default, omp holds a message of 100 lines or more in its input until you choose from its paste menu.

Commit the shared brief `FACTORY.md` and suggested formation `factory.toml.sample`. Setup adds your local `factory.toml` to `.gitignore`.

## Launch

Before `up` starts agy members in untrusted workspaces, [back up agy's trust settings](#back-up-agy-trust-settings).

Enter `/factory up`. It marks your current pane as the operator and adds the members and a narrow keeper pane to the `team` tab. Your pane stays where it is. Check `/factory status` for members, pending messages and keeper state.

If a member's trust prompt remains open, answer it yourself in that pane only if you trust the workspace. For agy, have your operator compare `trustedWorkspaces` with your backup after accepting. Restore any missing entries, keep the new workspace entry and back up the resulting settings. Then have your operator run the printed `brief --send NAME` command.

Factory can trust a Codex member's directory for one launch without adding a saved entry. It skips this override for applicable local distrust, an unreadable or invalid config, a selected profile, a local managed config, or your own project or directory flags. Cloud settings cannot be checked locally. On Codex 0.172.0 the generated entry can supersede cloud distrust for that directory or mask it for a linked worktree's repository root, since Codex checks the directory first. Local managed settings take precedence for the same key.

Follow the recovery instructions printed by `up`.

## Give it one task

Ask the operator for a small change with a visible result. For example, “Add a test for this bug, fix it, and have the reviewer check the change.”

## Ready items and autonomous work

Put work the operator can assign under `## Ready` in `TODO.md`, or mark it ready in your chosen tracker. The team carries that work through the brief's workflow. A quiet note prompts the operator to check for missing reports or ready work. When an owner decision is needed, the operator names it. For ready work added while the team is idle, either tell the operator or set a read-only `ready_check` in your local `factory.toml`. [Setup and ready-check recipes](../skill/references/cmd_setup.md#write-and-validate)

To leave the team running unattended, tell the operator not to ask you, which items that covers and until when: "ship everything in Ready, don't ask me until 8am". The operator has that standing order recorded on the tracker, so it survives a restart or lost context. It then decides the team's questions itself and has each decision and its reason recorded on the item, for you to review. It still sets aside what the brief reserves for you or what needs you in a member's pane, and being told not to ask authorizes nothing in the next paragraph.

Pushing, deploying, destructive actions, spending and sending anything outside the team need your authorization. A project's Pull requests section can separately authorize pushing ticket branches and opening or updating PRs, and merging ready PRs.

## Stop and come back

From the operator's pane, `/factory down` stops configured members and keeps their saved conversations, worktrees and message log. Pass a name to stop one member. To ask a member to stop its task without losing what was sent to it, use `/factory cancel NAME` (or `/factory down NAME --cancel`): its messages are held, it is asked to report and wait, and `/factory release NAME` delivers them after you have read its report. The stop key may not end a running turn (the command says whether it did), so wait for the report before reassigning its work. If it reports a live terminal for a removed member, use the command it gives to stop that terminal.

Detach rodeo with its prefix key then **q** to leave terminals running in `hc`. Reopen the same named session to return. After an `hc` restart, restart your operator harness if needed. Use `/factory up NAME` for the members you want back. Factory tries the saved compatible conversation and reports a fresh start. Use `/factory inbox` to reread messages.

## Limits

An unreachable operator's messages queue until `up` marks an operator again. If `hc` or the keeper stops while everyone is idle, a command is needed to detect it. Quiet detection cannot tell when teammates exchange messages without making progress, or when the operator works alone after a quiet note and stops without messaging anyone.

If a harness quits during a draft hold, `hc` can type into the shell left in its pane. Check the outcome and the recipient before retrying a send.

## Where the rules live

[Setup](../skill/references/cmd_setup.md) · [Leading the team](../skill/references/leading.md) · [Pull requests](../skill/references/pull-requests.md) · [Returning to the team](../skill/references/cmd_continue.md)
