---
status: complete
---

# Component: CLI and skill text

## Purpose and scope

The command surface of `factory.py` (arguments, who may run what, output, exit codes), the small `Config` additions, and every change to the files agents read: `SKILL.md`, `references/`, `templates/`, `recipes/`, `harnesses.toml`, and the user docs. Mechanisms live in the other component docs; this one fixes the contract.

## 1. Finding the team

```python
def resolve_team(args, hc: Hc | None) -> tuple[Config, pathlib.Path | None, dict | None]
    # config, state directory, caller's terminal record
def find_team(args) -> tuple[Config, pathlib.Path | None, dict | None]
    # tries hc when HC_TERMINAL_ID is set; falls back offline on HcDown
```

1. `HC_TERMINAL_ID` is set and `hc` answers: `t = hc.get(me)`. If `t.labels` has `factory.team` and `factory.dir`: the state directory is `factory.dir`, the root is `team.json`'s `root`, `Config(root)`.
2. Otherwise `Config(args.cwd or os.getcwd())`, team key from its root. With `hc`: the `factory.dir` label of any terminal in the team view; none: `<cache base>/factory-skill/<team>/<hc.core[:8]>`.
3. Without `hc` (offline `inbox`): choose a directory under `<cache base>/factory-skill/<team>/` with a `log.jsonl` or `team.json`. Prefer the newest log, or the newest `team.json` when there is no log. Break ties by pathname. State the choice on stderr when several qualify. Ignore symlinked directories and diagnose unsafe log files. No qualifying directory returns None as the state.

`say` uses only step 1 and refuses otherwise. The caller's identity is `(t.labels["factory.kind"], t.labels["factory.member"])`.

## 2. Commands

`--cwd DIR` is accepted by every command except `say` and `keeper`.

| Command | Arguments | Needs `hc` | Caller | Exit codes |
|---|---|---|---|---|
| `init` | | no | anyone | 0; as v1 |
| `harnesses` | `[NAME ...]` or `--list-only` | no | anyone | 0; 2 invalid selection |
| `check` | `[names…]` | no | anyone | 0; 2 a member fails |
| `inbox` | `[N] [--for NAME]` | no | anyone | 0; 2 damaged log or no team state |
| `brief` | `[NAME]` | no | anyone | 0 |
| `brief --send` | `[all | names…]` | yes | operator | 0; 1 a brief not `delivered`; 2 refused |
| `up` | `[names…] [--fresh] [--timeout S]` | yes | operator pane | 0; 2 refused, preflight failed or the team lock is held (nothing changed); 3 a member not started, not ready or not briefed |
| `down` | `[names…] [--cancel]` | yes | operator | 0; 1 a member could not be stopped or a removed or disabled member is still running after shutdown; 2 refused or the team lock is held |
| `status` | | yes | anyone | 0; 2 `hc` unreachable |
| `say` | `NAME [NAME…] (--file PATH | TEXT) [--replaces N]… [--needs-reply] [--reply-to N]… [--no-wake]` | yes | operator or member | 0; 1; 2 (below) |
| `cancel` | `NAME [TEXT | --file PATH]` | yes | operator pane | 0 the turn ended or the member was not working, and the notice is delivered or waiting; 1 otherwise; 2 refused (nothing held) |
| `release` | `NAME… [--drop-queued]` | yes | operator pane | 0; 1 a drop failed or a stopped member stays held; 2 refused |
| `drop` | `N [N…] [--for NAME]` | yes | the message's sender or the operator | 0 every named copy is now dropped; 1 otherwise or the drop may be incomplete; 2 refused |
| `waive-reply` | `N [--for NAME]` | yes | the requester or the operator | 0 waived, 1 uncertain write, 2 refused |
| `keeper` | `--state DIR` | yes | Factory | 0 |

Removed: `wait`, `prompt`, `continue`, `up --restart`, `up --no-brief`, `wait --seen`. `--timeout` is now seconds (default `LAUNCH_TIMEOUT`).

When `up` starts or resumes any member, it prints one reminder to read `references/leading.md` before the first assignment and wait for each started member's ready or pickup report. `up` waits for brief delivery. Its reminder explains that the member may still be reading the brief when `up` returns.

`up`, `down`, `cancel`, `release`, `say` and `drop` need read and write access to Factory's state directory and its files. Permission and read-only failures name the directory and the error. A refusal at the first lifecycle lock leaves the team unchanged. If an operation has already begun, use its reported outcomes and check status or inbox before retrying.

### `say`

Steps: `resolve_team` → `record_session` when the caller is a member ([launch_layout.md](launch_layout.md) §3) → validate → read text → `log.add` → `ensure_keeper` → wait ([message_log.md](message_log.md)) → print. Every `hc` call uses `Hc(expect_core=<team.json core>)`, so a pane whose environment points at another core is refused before anything is written.

Refusals exit 2 and print `nothing sent: <reason>`. A storage failure has the diagnostics below.

| Condition | Reason text |
|---|---|
| no `HC_TERMINAL_ID`, or the terminal has no team labels, or its kind is `operator-lost` | `run up first` |
| the caller is the keeper | `the keeper cannot send` |
| the caller is a member no longer configured | `NAME is no longer in factory.toml` |
| the caller is a disabled member | `@NAME is disabled in factory.toml` with the flag and how to enable it. Capture its session ID before refusing. |
| a recipient is a disabled member | the same refusal, naming the recipient |
| a name is not the operator's or a configured member's | `NAME is not on the team (members: …)` |
| a name is the sender | `choose another teammate as the recipient` |
| a named member's state is `not started` | `NAME is not running`; a member is also told `ask OPERATOR to start it` |
| `all` and no other member is live | `no other member is running` |
| a member passes inline text | `members send with --file` |
| neither `--file` nor text; unreadable file; empty text | `give a message or --file`; `cannot read message file <path>: <error>`; `give a non-empty message` |
| text longer than `MAX_TEXT` bytes | `message is <n> bytes; the limit is 65536. Write it to a file and send the path` |
| a file in the sender's message directory with a bad name | v1's message |
| `LogDamage` | the diagnosis |
| `--replaces N`: N is not a committed message (or not positive) | `message N does not exist` |
| `--replaces N`: N is a brief or a note | `message N is a brief; only a message sent with say can be replaced` (or `is a Factory note; …`) |
| `--replaces N`: the caller is neither N's sender nor the operator | `message N was sent by @x; only @x or @<operator> can replace it` |
| `--replaces N`: none of N's recipients gets the new message | `message N did not go to @a, @b` |
| `--replaces`: the serving keeper is older, still starting, or cannot be checked (`require_current_keeper` before storage) | Wait up to 30 s to retry for an older or starting keeper. A verification error names the cause. A permission or read-only error names the state directory that the command needs to access. |

The `--replaces` checks run on the log refreshed under the write lock (`Log.add`'s guard); one bad number stores nothing. After the outcome lines, `say` prints one line per recipient of each replaced message ([functional_spec.md](../functional_spec.md) §8.8); if that read fails: `message M is stored; what it replaced could not be read: <error>`. Exit codes do not change.

Options can come before, between or after positional arguments in `say`, `drop`, `release` and `cancel`. For `say`, the final positional is the inline message. With `--file`, every positional is a recipient. Use `--` before inline text that starts with a dash.

`--review-branch BRANCH` and `--review-commit OID` attach a literal short local branch and full 40- or 64-digit hexadecimal commit ID. Both are required together and need a current serving keeper. Using either with `--no-wake` is refused before storage. The keeper checks the branch during delivery (§8.10).

`--needs-reply` asks each recipient to send a linked reply. `--reply-to N` repeats and may accompany `--needs-reply`. Under the add lock, every N must name an earlier committed say addressed to this caller, and the new message must include every original sender. A failed check stores nothing. `--no-wake` waits for ordinary recipients only. It defers the operator's copy, except when the text exceeds the batch budget. It is incompatible with reply and replacement flags. These flags require a current serving keeper before storing. `waive-reply N [--for NAME]` is a scoped, idempotent metadata write from the requester or operator. It exits 2 on invalid IDs or authority and exits 1 on uncertain storage with an inbox lookup for each affected recipient.

`NotStored` exits 2 and prints `not stored: <detail>. Nothing will be delivered. Check the disk, then send again.` With `partial` it prints `not stored, and the log may now need repair: <detail>. Do not resend; tell the operator.` An unknown storage outcome prints `not confirmed stored: <detail>. Do not resend; check factory.py inbox.` and exits 1.

When `log.add` returns a warning (the commit record is completely written but the disk reported an error), `say` proceeds normally and prints on stderr: `warning: stored and will be delivered, but the disk reported an error: it may not survive a power loss. Do not resend.`

Once the message is stored, `say` prints its ID before trying the keeper. Startup or outcome-read errors include the ID and leave the stored message available through `inbox`.

Names are split on spaces and commas, `@` stripped, duplicates removed; `all` expands to every other member with a live terminal. One refused name refuses the whole command (§8.5).

### `cancel`, `down --cancel` and `release` (#244)

`cancel NAME [TEXT | --file PATH]` runs from the operator's pane under the lifecycle lock. It refuses (exit 2, nothing changed) a name that is not a member, a member that is not running (`@x is not running; to hold its queue run <down x --cancel>`), or a keeper that is not current (`require_current_keeper`). Then: `set_held`; note the copies `sending` to it and, if it is working at turn T, the `say` IDs delivered to its terminal at T; only if working, `hc.interrupt(term, 5)`, and the turn counts as ended only when the state left `working` and the turn rose; then the notice (`cancel_text`, `meta = {"what": "cancel"}`) and `wait_outcomes`. Lines: the turn ended / its harness exited / could not confirm its turn ended (`<outcome>`) / is blocked on a dialog, Factory pressed nothing / was not working; the notice's outcome, or that it was certainly not sent (run `cancel` again) or may have arrived (check `inbox` and the pane, no resend); `reached @x during that turn …`; `being delivered when the hold began …`; `held: K messages waiting …; nothing was dropped`; `Factory undid nothing. Check <dir> …`; `when @x has reported: <drop N...> …, then <release x>`. A held member may be cancelled again: the hold keeps its time and a new notice is sent.

`down NAMES --cancel` runs `require_current_keeper` and `set_held` before any stop; `_down` keeps every held member's queue.

`release NAMES [--drop-queued]` refuses a name that is not held, and without the flag a stopped held member. Without the flag it ends the hold and prints the IDs that will be delivered in order. With it, per member: list and flush the waiting ordinary copies; `drop_queued(ids=those)`; print `dropped: …` and `not dropped: #N (<outcome>)`; then release, except that a stopped member with more copies waiting stays held. A failed drop keeps the hold and names what was dropped so far.

### `drop`

`drop N [N…] [--for NAME]` from a team pane: the caller is its `factory.member` label (operator or member). Refusals print `nothing dropped: <reason>` and exit 2: the first three `--replaces` reasons above (with "dropped" and "drop"), and with `--for` `message N did not go to @NAME`. `Log.drop_queued(box, recipients, why="dropped by @<caller>", ids=…, guard=…)` judges them again on the log under its lock and drops only the copies still `queued`. Then one line per named copy, from the refreshed box: `message N for @r: dropped`, or `already delivered`, `being delivered: not stopped`, `delivery unconfirmed`, `already dropped (<why>)`. A storage error prints that the drop may be incomplete, then each named copy's state from the log read again, and per recipient an `inbox --for NAME N` whose count reaches its oldest named copy, and exits 1. A managed message file is left for `up`'s leftover report, as after `down`.

Output and exit code:

```
message 42
@operator: delivered
@reviewer: queued (blocked)
@pm: sending
```

Exit 0 when every outcome is `delivered`, `sending` or `queued`; 1 when any is `unconfirmed` or `dropped` (followed by one line: `NAME may not have it. Do not resend unless asked; tell the operator.`). A message queued for an unreachable operator prints `@operator: queued (gone): operator not running; message queued` (§8.5).

### `inbox`

`inbox [N] [--for NAME] [--id N[,M][,A-B]]`. N defaults to 10. An ID lookup ignores the count and filters the requested numbers and inclusive ranges by recipient. NAME defaults to the caller's `factory.member` label, or to the operator's name when the caller is not on the team. It never calls `hc` unless `HC_TERMINAL_ID` is set, and falls back to step 3 of §1 when `hc` does not answer. Output: [message_log.md](message_log.md).

### `status`

```
factory 3f2a9c1d07be (/…/skill/scripts/factory.py), hc 0.1.20, team factory-ab12cd34
Member     Role      Harness  Model            Thinking  State    Turn  Terminal
@operator  operator  claude   claude-opus-5-5  medium    working  12    t3
@lead-dev  lead-dev  codex    gpt-6.2-sol      high      idle     7     t9
@pm        pm        omp      …                high      gone           t11
@pm interrupted: exited (code 1) while working. Last message to it: #41 from @operator at 2026-11-26T17:00:00Z.
pending: @operator 2 (oldest 3m, blocked); @reviewer 1 (oldest 10s, waiting)
keeper: running, version 3f2a9c1d07be, last loop 2 s ago
operator: reachable
```

- The first line is the loaded build (§5): `VERSION` and the script's path.
- Rows: the operator, then every configured member in `factory.toml` order. `Turn` and `Terminal` are empty when there is no live terminal (a `gone` member shows its finished record's ID).
- `pending`: per recipient, the count of pending pairs, the age of the oldest, and its current reason; `pending: none` otherwise.
- `keeper`: `running` (with its version and heartbeat age), `starting`, `not running`, or `could not be checked` with the error. `status` calls `ensure_keeper` first, which leaves a stopped team stopped, and can still report an existing live keeper. A keeper with no pane adds `, no pane (run factory.py up)`. A state permission or read-only error includes the shared read and write access message.
- `no pane: @x, @y (run factory.py up)` lists live members missing from the layout. For a live member past startup whose harness is still reporting and has no delivered first brief, show the pending first brief’s ID and outcome when one exists. Otherwise print `NAME has no confirmed brief: run factory.py brief --send x`. A layout read failure suppresses pane hints. A damaged log suppresses brief hints.
- When the log holds uncommitted entries: `log: <n> uncommitted entries (never delivered)`.
- `operator`: `reachable`, or `not reachable: run factory.py up in the operator's pane`.
- Then v1's hint lines for `blocked` and `gone` members, any `strays`, the log-size warning above 64 MiB, and a `LogDamage` diagnosis if the log cannot be read (the table is still printed).

### `brief`

`brief` prints `render_team_brief` for the configured roster. `brief NAME` prints the header line and `member_prompt` (v1's `prompt`). `brief --send [all | names]`: each named member must be live (`not running: …`, exit 2); one `log.add(operator, [name], message_for(...), kind="brief")` per member, closing with `No reply needed.` for a member whose terminal is in `box.briefed()` and with the ready or pickup request for one that is not (§9.7), or the cancelled report-and-wait text for a held member (§9.6); then wait and print like `say`. A pending first brief is reported by ID and outcome with exit 1 for that member. The command holds the same lifecycle lock as `up` and `down` through session settlement.

### `check`

v1's table, then the `hc` line and warning from [hc_client.md](hc_client.md).

## 3. `Config` additions

Additional optional settings in `factory.toml`:

| Key | Type | Check | Default |
|---|---|---|---|
| `quiet_grace` | integer seconds | at least 30 | `QUIET_GRACE` |
| `ready_check` | string, a shell line | non-empty | none: no ready check |
| `ready_check_every` | integer seconds | at least 60 | `READY_EVERY` |

A wrong type or value is a `SystemExit` naming the key, like the other checks. `plan(cfg, name, state=None)` returns `state_dir`, `message_dir` and `instructions` (None without a state).

## 4. Skill text and templates

Every file below is product (the agents read it). The rule for all of them: delete what described herdr 0.9.5, waits, watchers and acknowledgements; add only what an agent must do differently.

| File | Change |
|---|---|
| `skill/SKILL.md` | Description: "in herdr-core (hc)"; commands `setup, up, down, status, brief, say, inbox`. Delete the paragraphs on background and foreground operators, `wait`, acknowledgement, watcher hand-off. "Before launch": require `HC_TERMINAL_ID` (a rodeo pane) and `hc` 0.1.20; no integration check; the operator needs `hc`, the harness config directories, `~/.cache/factory-skill` and any worktree parent. Commands table without `wait`; `down NAME` then `up NAME` replaces `--restart`. Bare `/factory` routing as §5 of the spec. Launch: `up` marks this pane as the operator, adds the `team` tab and the keeper; exit codes 2 and 3. Two sentences: "Messages are typed into your pane and start your next turn, so end your turn to wait for a teammate. Never start a wait, watcher or background task for Factory." |
| `references/leading.md` | Replace "Receive and inspect" with: messages start with their ID, sender, recipient and UTC send time and may start a turn or steer the current one; `factory.py inbox [N]` rereads them after compaction; what each `say` outcome means for the sender; `[factory note]` messages are information from Factory, not a teammate. Add the note table below. Rename "Autopilot" to "Autonomous operation": it is the default; keep its limits and use the stop rules in §8a.3; delete the `herdr notification` line. Update the status table (`starting`, `gone`, keeper and operator lines). State that the operator ends its turn to wait for a teammate and does not poll; the bounded CI wait is the exception. |
| `references/cmd_continue.md` | After an `hc` restart, use `up NAME` for interrupted members you want back. Members stopped by `down` stay stopped until selected. `up` tries compatible saved conversations and reports fresh starts. Summarize open items to the user before reading replies, then reconcile the tracker, inbox and pickup reports before assigning work again. Change member settings with `down NAME` then `up NAME`, with `--fresh` for a new conversation. |
| `references/cmd_setup.md` | One question added to step 2: whether the keeper may run a read-only ready check, and with which command; it goes in the owner's `factory.toml`, never in `FACTORY.md` or the sample. Permissions: `HC_TERMINAL_SOCKET` replaces `HERDR_SOCKET_PATH`. After `check`: act on the `draft_wait` warning by telling the owner the one line to add to `hc`'s config; never edit it. |
| `references/pull-requests.md` | Describe the bounded CI wait and when to read the forge. |
| `templates/member-prompt.md` | "herdr pane" → "pane". The send command is `{say} NAME --file {draft}` with `{say}` = `python3 <SCRIPT> say` (no `--cwd`). Replace the outcome sentences with the paragraph below. The last "Reports" paragraph ends with `Report sent to <requester>` for `delivered`, `sending` or `queued`. |
| `templates/FACTORY.md` | `## Workflow` becomes the default below (§8a). |
| `templates/factory.toml` | Operator comment: "pane label" without herdr. Add, commented out, `quiet_grace = 120`, `ready_check_every = 300` and a `ready_check` example line. They stay comments, so `init` never enables a ready check (§8a.2). |
| `recipes/tasks-todos.md`, `tasks-gh.md` | Each gains a "Ready check" paragraph with one command that prints the ready items, exits 1 when there are none and exits 2 when the tool fails. Test all three cases against that tool. |
| `harnesses.toml` | [launch_layout.md](launch_layout.md) §1; header comment updated; no `deliver` key until a harness fails §10.4. |
| `README.md`, `docs/getting-started.md`, `docs/README.md` | Requirements (`hc` and rodeo); no operator modes; `draft_wait`; the keeper pane; what is not handled (§8a.3); the known limit of §8.2. |

Outcome paragraph for `member-prompt.md`:

> Run the send command alone (no `cd &&`, pipe, redirect or trailing `echo`). Factory adds the message header and prints a message ID and one outcome per recipient. `delivered`: it was typed into their pane. `sending` or `queued`: Factory will finish it; do nothing more and never resend. `unconfirmed` or `dropped`: it may not have arrived; tell {operator} which message and recipient, and resend only when asked. `nothing sent`: nothing was stored. Fix what the line says, then send again. `not stored` or `not confirmed stored`: follow the diagnostic. When it says not to resend, tell {operator}. Factory removes your file once every recipient has the message.

Note table for `leading.md`.

A `[factory note]` is an automated observation with no sender to reply to. It may have changed while delivery was held. Check `status`, the tracker and active work before acting.

| Note | Action |
|---|---|
| `NAME is blocked` | Resolve the current block, or ask the owner when only they can. |
| `NAME hit an error` | Reassign, or retry after the provider's delay. |
| Member exit (`exited`, `was killed`, `hc stopped`, `was lost`, or `its harness ended`) | Run `factory.py up NAME` or reassign. Reconcile the pickup report, tracker and inbox before assigning the task again. |
| `team quiet` | Check who owes a report, then check for ready work. If neither needs action, end your turn without replying. |
| `ready work` | Read the current tracker and take its next ready item if you can assign it. |

Default `## Workflow` for `templates/FACTORY.md`:

```markdown
The team works through the ready items on its own. The owner sets direction; the team carries each ready item from plan to integration, then takes the next, and stops only for the owner's decisions.

At the five transitions named below, the tracker owner (pm, otherwise the operator) adds one state line to the **existing item** as the handoff happens. Include the transition, the branch and the relevant full SHA when known, the pending handoff's Factory message ID when one exists, and who does what next. Keep the item's existing next-action field current. Use the tracker's native format.

| Step | Handoff |
|---|---|
| 1. Direction | The owner marks an item ready. If it grows beyond the ask, the operator takes the scope decision back to the owner before assigning the extra work. A scheduler files tickets for its checks' problems and tells the operator; a `dispatch: auto` ticket counts as ready when filed, an owner-dispatched one waits for the owner. |
| 2. Prepare | The operator names the writer, the follower when one is available, the issue, the criteria, the ticket branch and full base commit where applicable, the agreed checks and the risky assumption the follower should probe. Record **assigned**. For UI work, the operator or an architect asks the designer for screens and states before planning. The operator, an architect or pm can commission the researcher with a question, the decision it informs and a size limit. Each specialist gives the requester a file and a short report. |
| 3. Plan | The architect seeks architect-2's review when present. The operator decides after at most two plan rounds. Without an architect, lead-dev writes the nontrivial plan and the reviewer checks it once. Small fixes may skip planning; the rest of this step applies when there is a plan. The build handoff names one approved plan commit. For a shared-checkout developer, the operator commits the reviewed plan file. Fold later decisions into a new plan commit and confirm its SHA before the writer starts. Record **plan approved** with that SHA. |
| 4. Build | lead-dev or dev writes, or frontend-dev writes a frontend ticket. A second developer follows the writer's commits and sends the writer and the operator focused evidence about the assigned risk. The writer runs the agreed suite and addresses one ordinary review request to the reviewer and the tracker owner. For separate reviews the writer sends the build handoff to the operator and the tracker owner. The tracker owner records **built** from that message ID and its branch and full SHA, or its identified diff for ordinary uncommitted work. |
| 5. Review | Before GUI/TUI acceptance, the designer checks the running flow and qa exercises the product through its real interface. The operator assigns uncovered checks to an available member. The planning architect checks fit when present. The writer requests ordinary review and replaces their own outstanding request when the head changes; the operator does this for separate reviews. Reviewers check the head before starting and again before giving their verdict, and report a mismatch. For ordinary uncommitted work, review the exact diff. Record the **verdict** against the reviewed head or diff; for separate reviews, after both verdicts are released. After two review rounds the operator decides. |
| 6. Integrate | The operator verifies that the approvals name the exact head being integrated and that the required checks passed. A changed head returns to Review. Anyone authorized to push the integration branch, the operator included, first needs a full project suite pass on the candidate being integrated. |
| 7. Record and continue | On confirmed integration, the tracker owner records **merged** with the resulting commit (locally integrated, for a project without pull requests). The operator takes the next ready item without asking. |

- The operator assigns each step with acceptance criteria. Only pm writes the tracker when present. Without pm, the operator writes it. Record owner, criteria, branch or commit, verdict and next step.
- Choose the review level for each item when assigning it. **Low** gets a quick review of the exact change and a relevant check. **Normal** gets a full review, with fixes checked on the revised diff or commit before approval. In a shared checkout, the operator commits ordinary changes after review approval; an architect may commit its own. Keep the project's required checks, including exact-head approval for pull requests. The optional review tool has its own rules.
- Work that could lose data or touch security gets two separate reviews of the same exact commit. In a shared checkout, the operator commits the developer's changes on an authorized ticket branch before requesting both reviews. A developer with a worktree commits on their branch. Integrate only after both reviewers approve that commit and the required checks pass. Follow the skill's leading guide for separate verdicts. If only one reviewer is available, ask the owner how to staff the second.
- One item is in progress at a time. Its tasks may run in parallel when each writer has its own worktree; in a shared checkout only one task writes at a time.
- For a developer using `worktree = true`, the operator assigns a ticket branch name and full base commit. The developer confirms a clean tree and no Git operation in progress, then runs `git switch --no-track --no-overwrite-ignore -c <branch> <base-sha>` in their worktree and verifies the branch and HEAD. The developer publishes only their assigned ticket branch and PR. The operator handles merges.
- Every member reports to whoever assigned its work when it finishes, is blocked, or needs a decision. A member that is rate-limited or stuck says so; the operator reassigns.
```

The pull-request recipe replaces step 6 with its own two steps, as this repository's `FACTORY.md` shows.

## Dependencies

Depends on: every other component. Used by: `main`.

## Test plan

- `test_parser_commands`: the v2 commands parse; retired commands and flags are rejected.
- `test_resolve_team_from_caller_labels`, `…_from_checkout_when_caller_is_outside`, `…_offline_single_dir`, `…_offline_newest_of_several`; `test_two_cache_homes_share_one_log` (the member's environment has another `XDG_CACHE_HOME`; its `say` lands in the operator's log).
- One test per row of the `say` refusal table, each asserting exit 2 and that the log is unchanged.
- `test_say_all_expands_to_live_members_only`; `test_say_names_split_on_commas_and_spaces`; `test_say_to_gone_member_is_queued`.
- `test_say_output_and_exit_codes`: 0 for delivered, sending and queued; 1 for unconfirmed.
- `test_say_records_session_before_validating`: a refused `say` (unknown recipient) still records the member's conversation.
- `test_say_prints_disk_warning_and_still_delivers`; `test_say_refused_when_pane_points_at_another_core`.
- `test_up_and_down_refuse_while_team_lock_held`.
- `test_say_from_operator_accepts_text`; `test_say_keeps_text_exact`.
- `test_status_table_and_lines`: every line of the sample for a scripted team; `test_status_shows_loaded_version_and_path`; `test_status_prints_table_when_log_damaged`; `test_status_counts_uncommitted_entries`; `test_status_reports_headless_keeper`; `test_status_leaves_stopped_team_stopped`.
- `test_brief_prints_and_brief_name_prints_instructions`; `test_brief_send_closing_depends_on_ready`; `test_brief_send_refuses_not_running`.
- `test_config_accepts_new_keys`, `test_config_rejects_bad_quiet_grace`, `test_current_sample_uses_default_ready_check_settings`.
- `test_init_sample_has_no_active_ready_check`: the template's `ready_check` is a comment.
- v1's `DocumentationTests`, `RecipeTests` and `InstalledCopyTests` kept, with the command list and file names updated: every command named in `SKILL.md` and the references exists in the parser, and none of `wait`, `--seen`, `--restart`, `herdr` appears in `skill/`.
- `test_member_prompt_has_no_cwd_and_names_outcomes`.
