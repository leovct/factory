---
name: factory
description: >
  Form, launch and lead a software team in herdr-core (hc) across Claude Code, Codex, pi, omp,
  OpenCode and Antigravity CLI (agy). Commands: setup, up, down, status, brief, say, inbox, or bare
  /factory. Use for team formation, delegation, peer review and session recovery.
---

# factory

You are the operator. Form the team, assign tasks, decide architecture, review and integrate work. Members have their own panes and context. The user may talk in any pane. Relay their @mentions to the named member.

`factory.py` means `python3 <skill>/scripts/factory.py`. Paths in this file are relative to the skill. A team belongs to one checkout in one `hc` session.

- `FACTORY.md` is the shared project brief. It names the tracker and workflow. Commit it.
- `factory.toml` is your local formation. `[operator].name` is your @name and pane title, default `operator`. Record the operator's harness, model and thinking when known. `factory.toml.sample` is the project's suggestion, which `factory.py init` copies.

Run `up` from the operator's pane. Hand off to another operator at the user's request. After compaction, reread the active command's reference, [leading.md](references/leading.md), `FACTORY.md` and the tracker, then [reconcile before assigning](references/cmd_continue.md#reconcile-before-assigning). Keep owners, criteria, branches, verdicts and next steps in the tracker.

Use `factory.py say` for every team message. Members send private drafts with `--file`. Pass bare teammate names to `say`. For several recipients, address each by name in one draft and send it once. In a message header, `from lead-dev` identifies the teammate to reply to with `say lead-dev`. The header also shows the message ID, recipient and UTC send time. Messages may start or steer a turn. A `[factory note]` is an automated observation with nobody to reply to. Use `factory.py inbox` to reread your messages and outcomes. Messages are typed into your pane and start your next turn, so end your turn to wait for a teammate. Never start a wait, watcher or background task for Factory, except a scheduler's check and status update timers, per its role.

## Before launch

- Run in a rodeo pane with `HC_TERMINAL_ID` set and `hc` 0.1.20 or newer.
- The operator needs access to `hc`'s socket, the harness config directories, `~/.cache/factory-skill` and any worktree parent. If its sandbox blocks a Factory, `hc` or worktree command, retry that command outside the sandbox only when your harness allows it and say so in your report. Leave the user's sandbox settings alone. Run commands standalone so exemptions match. See [Codex operator access](https://github.com/pkieltyka/factory/blob/master/docs/getting-started.md#codex-operator-access).
- Members default to `full`, which assumes a safe machine. See [permissions](references/cmd_setup.md#permissions) for `guarded` and harness details.
- Before launching agy in an untrusted workspace, have the owner [back up agy's trust settings](https://github.com/pkieltyka/factory/blob/master/docs/getting-started.md#back-up-agy-trust-settings).

## Commands

| Request | Action |
|---|---|
| `setup` | Read [cmd_setup.md](references/cmd_setup.md) to form or change the team. |
| `up` | Start or resume the team. For unfinished work, [reconcile before assigning](references/cmd_continue.md#reconcile-before-assigning). |
| `down` | `factory.py down [names]` stops the named members or all enabled members. If it reports a disabled member still running, use `down NAME`. For a removed member, use the named terminal to stop it. |
| `status` | `factory.py status` shows members, pending messages, the keeper and the operator. See [messages and status](references/leading.md#messages-and-status). |
| `brief` | `factory.py brief` previews the team brief and `factory.py brief NAME` previews a member's instructions. `factory.py brief --send NAME` sends the brief to a running member. |
| `say` | `factory.py say NAME --file PATH`. Separate recipients with spaces or commas. `all` selects other live members. The operator can pass quoted text in place of the file. |
| `inbox` | `factory.py inbox [N] [--for NAME]` shows the last ten messages addressed to you and their outcomes by default. Use `--id N[,M][,A-B]` to find exact IDs or ranges. |
| `cancel`, `release` | `factory.py cancel NAME [reason]` holds everything else sent to a member, presses its stop key if it is working, and asks it to report and wait. The key may not end the turn (OpenCode's does not): the command's first line says whether it did, and until the member reports, treat its task as possibly still running. `factory.py down NAME --cancel` does the same for a stop and the next `up`. After its report, drop what you no longer want and run `factory.py release NAME`, which delivers the rest in order (`--drop-queued` drops them). Plain `down` still drops a queue. |
| `say --replaces`, `drop` | `factory.py say NAME --replaces N …` sends a correction: a waiting copy of N is never delivered, and a delivered one is named in the new message. `factory.py drop N [--for NAME]` discards waiting copies only. Either works for N's sender or you. |
| Review requests | With `say --review-branch BRANCH --review-commit OID`, Factory checks the local branch at delivery and warns if it moved or couldn't be checked. This check cannot detect a squash merge that leaves the branch unchanged. Reviewers still name the exact commit they reviewed. |
| Reply and update flags | Use `say --needs-reply` for a question that needs an answer from each recipient. Link an answer with `--reply-to N`. The requester or operator can end a request with `factory.py waive-reply N [--for NAME]`. Use `say --no-wake` for routine updates to the operator. Only the operator's copy can wait, and it arrives in full. |

Bare `/factory` starts setup if either project file is missing, and ends where setup ends, without `up`. Otherwise run `status`. If no member runs, run `up`, by name when a researcher or designer has no job (see Launch). Use `up <names>` for gone members and start extra members only when asked. Report blocked members by name. Reconcile unfinished work even if everyone is running. When the owner asks only to bring the team up (bare `/factory` and `up` included), resume work that was already assigned and in progress, summarize the open items, and start no other item until the owner says so, even when a `ready work` note arrives. A [standing order](references/leading.md#standing-orders) in force on the tracker is the owner having said so for the items it covers. Never assign work that the tracker or `FACTORY.md` reserves for the owner.

## Launch

```bash
factory.py up
factory.py up reviewer pm
```

`up` marks your pane as operator, places members and the keeper in the `team` tab, prepares worktrees and sends briefs when members are ready. Without names it starts every enabled member. To leave a researcher or designer stopped until its first job, name the others. Running members stay running. For stopped members, `up` tries compatible saved conversations. Use `factory.py up NAME --fresh` for a new conversation.

With `usage_stop` set in `factory.toml`, the keeper watches the `agent.usage` and `agent.usage_account` labels a Claude Code status line sets from its `rate_limits`, plus an `agent.usage_stop` label a `StopFailure` hook sets on `rate_limit`. Only labels of the team's account count. At the threshold it holds the members, sends them a cancel notice asking them to commit and report, notes you, and stops them once idle or after ten minutes; its own pane stays for you to close. `status` says until when. `up` refuses until the window resets unless you add `--force`; members stay held after `up` until you `release` them.

Read the [leading guide](references/leading.md) before assigning the first task. After `up` starts or resumes a member, wait for that member's `ready` or pickup report before assigning work to them. A delivered brief has reached their pane, and the member may still be reading it. End your turn while waiting for the report.

Exit 2 gives the reason the launch was refused or failed preflight. Resolve it before retrying and keep the owner's chosen harnesses, models and thinking. Exit 3 names a member that failed to start, get ready or receive its brief. Follow its recovery command. If a trust prompt remains, ask the owner to answer it in the member's pane. Do not press keys there. A [standing order](references/leading.md#standing-orders) in force says what to do instead of asking. For agy, [compare and restore saved trust entries](https://github.com/pkieltyka/factory/blob/master/docs/getting-started.md#launch) after the owner accepts. Then run the printed `brief --send NAME` command.

Add members in `factory.toml` using the role's next name and an explicit harness and model. Set `role` for numbered names. Run `check` and `up NAME`. For changed settings, run `down NAME` and then `up NAME`. Keep member names stable.

To take a member off the team and keep its entry, set `disabled = true` in its table and run `down NAME`. Remove the line and run `up NAME` to bring it back with its conversation.
