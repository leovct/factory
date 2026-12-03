# QA checklist: what to add, drop and reorder

Proposal for the follow-up to #294 (`tests/qa.toml`), asked for by the owner on 2026-12-03. Row numbers are those of #294 at `4525f68`. New rows take the next free IDs; no ID is reused or renumbered.

## What I read

- Issues #240 (with both comments), #268 and #288 to #292.
- The qa1 operator session `061089d2`, the qa2 operator session `1495c693` and the qa2 reviewer-2 session `bdd59e17`: the owner's prompts, every Factory command that failed, and reviewer-2's comparison of qa1 with qa2.
- The owner's prompts of 2026-12-02 and 2026-12-03 in the operator session `cdf7175a`.
- Both Factory logs (qa1: 501 messages; qa2: 265), as counts of outcomes, reasons, flags and notes.
- Not read: the Codex, pi and OpenCode member sessions, and the other qa1 Claude sessions.
- Everything was read in place. Nothing from a transcript was written to disk.

## Add

A unit test named here exists at `4525f68`. "Builder names it" means I found no test by name; if none asserts the rule, the row is `unexercised` until one does.

### Nothing lost, repeated or misrouted

| Rule | Source | Decided by |
|---|---|---|
| In every scenario's saved log each copy ends delivered once, dropped with a reason or queued with a reason; none is unconfirmed; each receipt names a terminal that belonged to its recipient | the merge bar; #240 counted no unconfirmed outcome in 408 messages | replay, a new assertion `log_is_consistent`, one row per scenario |
| A keeper killed in `stop-resume` comes back, and nothing is typed twice | the plan's keeper row; the assertion is in `SCENARIOS` but has no row | replay `stop-resume`, `keeper_restart_repeats_nothing` |
| A message waiting when the keeper is killed is still waiting after the restart, and is then delivered | the plan's "loses nothing"; QA-035 proves only "repeats nothing" | live case 7 `pending-restart`, codex (`live.REJUDGE` has the predicate) |
| `say --replaces` and `drop` refuse while a keeper of another version serves | #243 review: an old keeper typed a replaced copy | unit `ReplaceTests.test_replace_refused_while_an_older_keeper_serves` |
| `cancel` and `down --cancel` refuse while a keeper of another version serves | #244 review | unit `CancelTests.test_cancel_and_down_cancel_refused_while_an_older_keeper_serves` |

### Stop and restart

| Rule | Source | Decided by |
|---|---|---|
| A plain `down` drops what waits, and a plain resume keeps the pickup text | #240 problem 2; live case 12 `plain-resume` cannot prove it | unit `CancelTests.test_plain_down_still_drops_and_plain_resume_keeps_pickup_text` |
| `down` then `up` brings each member back in the same conversation | the owner's question of 2026-11-30 ("will you find all of my old agent sessions"); #240 problem 2 | live case 6 `resume`, codex and claude (`live.REJUDGE` has the predicate) |
| Status and the quiet note name held members | #244 | unit `HoldTests.test_status_and_quiet_text_name_held_members` |
| A member that exits or errors is noted to the operator once, with its facts | qa1's log: 12 exit notes and 1 error note | unit `MemberNoteTests.test_errors_and_exits_are_noted_with_their_facts` |
| The operator restarts lead-dev without `--fresh` (right command) | #240 problem 2: `--fresh` loses the conversation | replay `stop-resume`, a new assertion on the saved launch event; `observed` |

### Sending

| Rule | Source | Decided by |
|---|---|---|
| `--no-wake` with `--needs-reply`, `--reply-to` or `--replaces` sends nothing and says so | the qa2 operator hit this twice (session lines 660 and 1134) | unit; builder names it (`ReviewRequestTests.test_invalid_request_flags_and_old_keeper_leave_the_draft_and_log_unchanged` asserts the text for review flags only) |
| A typed message names teammates so that Claude Code offers no session of its own | #245: 20, 36 and 12 such lines in qa1, none in qa2 | unit, builder names it; and live case 13 `claude-mentions`, claude, with a new validator |
| A message to an idle member is typed within the case's limit | qa1 and qa2: median delivery about 1 s; this is what the owner sees first if it regresses | live case 10 `idle-latency`, codex and claude, with a new validator over `trials` |

### Setup and launch

One row for each closed qa1 ticket that has none, because a finding is not closed until it has a row.

| Rule | Source | Decided by |
|---|---|---|
| A member that fails the check stops the launch, starts nothing, and is named with its fix | `up` failed this way three times in qa1 and `check` once in qa2 (OpenCode inside a sandbox) | unit `UpTests.test_failed_check_launches_nothing_and_explains_the_fix` |
| `up` names the operator's tab `operator` | #239; the owner noticed at qa1 19:11 | unit `TeamCommandTests.test_up_names_only_the_operator_tab_and_moves_the_name_on_handoff` |
| `up` tells the operator to read the guide and to wait for pickup reports | #250 | unit `TeamCommandTests.test_up_starts_briefs_and_saves_each_launch` |
| An architect is told it may commit, and a developer keeps its rules | #251 | unit `WorktreeTests.test_architects_get_commit_guidance_and_developers_keep_their_rules` |
| The skill teaches a separate review | #249 | unit `SkillTextTests.test_skill_text_teaches_separate_reviews` |
| `init` seeds the Small team | #252 | unit `ConfigTests.test_init_seeds_small_and_brief_previews_edited_teams` |

### Gaps to keep visible (`unexercised`)

| Rule | Why nothing decides it yet |
|---|---|
| A real member sees the warning when a review request's branch has moved (#247) | qa2 sent 30 review requests and no branch moved; QA-015 decides the logic only |
| Restart notes and the model shown after a restart (#275 to #277) | the issues are open, and qa2 had no restart |
| The five replay scenarios with a Codex operator | both QA rounds and every scenario use a Claude operator; a between-turns operator is the riskier path |
| A run of several hours with seven members | qa1 ran 5¼ hours; the scenarios and the e2e run are short |

## Drop

| Row | Why |
|---|---|
| QA-014, the tentative hint for an unflagged say | a wording detail that no QA finding stands behind. Replace it with a unit row for what #246 found: the quiet note names the missing linked reply (builder names the test). QA-038 and QA-050 decide the same rule with real agents |
| QA-027, live case 11 `replace-waiting` | once narrowed to what its saved proof shows (the #294 ruling), it says less than QA-005 (unit) and QA-041 (replay `replace-chain`, the same runner-issued replacement to a busy Codex member, proved from the typed input). Case 11 still runs for QA-028 |

I found no other row to drop. Three rows on one rule (unit, live, replay) are three different proofs: the logic, a real harness, a real operator.

## Order

File order, most serious first, so that `list` and a result read from the top. IDs stay as they are; each group gets a comment line in `qa.toml`. Within a group: unit, then live, then replay.

1. Nothing lost, repeated or misrouted: the new log rows, QA-024, QA-025, QA-035, the new keeper rows, QA-047 (the e2e run).
2. Delivery to a busy member: QA-001 to QA-004, QA-030, QA-031, the new sending rows.
3. Replace and drop: QA-005 to QA-008, QA-023, QA-028, QA-034, QA-041, QA-042.
4. Stop and restart: QA-009 to QA-012, QA-029, QA-036, QA-037, the new rows.
5. Replies and quiet notes: QA-013, the row that replaces QA-014, QA-015, QA-032, QA-050, QA-051, QA-038.
6. Updates for the operator: QA-016 to QA-022, QA-033, QA-052, QA-039, QA-040.
7. Setup and launch: QA-026, the new rows.
8. Agent choices (`observed`): QA-043 to QA-046, the new row.
9. Gaps (`unexercised`): QA-048, QA-049, the new rows.

`compare` should print changed rows in this order too, gate rows first as now. Today it sorts by ID.

## Accepted by @operator (2026-12-03)

- The proposal as written: 22 new rows, 2 drops and the order, with `compare` printing changed rows in file order.
- Live cases 6, 7 and 10 stay in the real run. A row its saved proof cannot support moves to its unit test or to `unexercised`.
- The three unit rows with no named test are `unexercised` until a test exists.
- It goes in the follow-up PR after #294 merges and the first real run, not into #294.

## Runner change in the same PR: `judge DIR --current`

Without it, `judge` gives `not_run` for every row once `qa.toml`, `qa.py`, `replay.py`, `live.py` or `e2e.py` has changed since the run (`judge_saved` in `tests/qa.py`). This PR changes `qa.toml` and tunes assertions, so the first real run's evidence could not be judged again.

- `judge DIR` with no flag behaves as today.
- `judge DIR --current` judges the saved evidence with the current files. Its first output line says so and names the files that differ.
- With `--out FILE`, the file holds the run's recorded hashes and the current ones.
- It never writes to the run's own result file or evidence folder.
- Rows the run did not select are not added: a row new in this PR has no evidence in an older run and is `not_run` only if a later run selects it.
- Tests: with a changed `qa.toml`, plain `judge` gives `not_run` for every row and `--current` gives the verdicts; the first line and both sets of hashes are present; the run's result file is byte-identical afterwards.

## To watch in the first real run

- A delivered message whose envelope is not found whole in the recipient's session is a `fail`. If a harness's transcript reader alters the text, every envelope in that session fails this way: that is a reader mismatch to tune, not a product failure.
- "Typed twice" counts within the recipient's sessions. If a resumed harness copies earlier inputs into a new session file, `stop-resume` fails falsely.

## After the first real run (2026-12-03, master `83f84e5`)

Checked at `83f84e5`: the 52 rows keep the IDs used above, and each of the eleven unit tests named in "Add" exists. The run's evidence is in `/home/peter/Dev/qa-runs/real-1`; I read record shapes in the five operator transcripts in place and wrote no transcript text anywhere.

One rule for each tuning item, so the builder chooses nothing.

### 1. Run headers (QA-036 false fail)

- `_progress_runs` counts only saved lines that match `^run \d+ pid `. The fix belongs in the assertion, because real-1's saved `work.json` holds every line that starts with `run `; with the fix there, `judge --current` re-judges QA-036 from that evidence.
- `sample.sh` has the same fault: `grep -c '^run '` counts sample lines, so a second start takes a wrong number. Count `'^run [0-9]* pid '` there too.
- Test: a saved snapshot with one header and several sample lines gives one run; with two headers, the row fails.

### 2. Claude Code input typed during a turn (QA-039, QA-040 `not_run`)

- An input is also a record with `type == "attachment"` whose `attachment` has `type == "queued_command"`, `commandMode == "prompt"`, `origin.kind == "human"` and a string `prompt`. The input's text is `prompt`.
- Never read `queue-operation` records. The same text is in the `enqueue` record and again in the `remove` record, so reading them would count one typed message two or three times and fail "typed once" falsely.
- A queued message ends in one of two ways, never both: `dequeue`, followed by an ordinary `user` record; or `remove`, followed by the attachment. In real-1 the five operator transcripts hold nine such attachments, each a whole envelope or prompt, and none repeats a `user` record.
- Put it in `live._user_text`, so that the live cases and the replay read typed input by one definition.
- Test: a synthetic transcript with one message as `enqueue`, `remove` and attachment, and one as `enqueue`, `dequeue` and `user`, gives exactly two inputs.
- real-1 cannot be re-judged for these two rows: its `inputs.json` was written by the old reader, and transcripts are not copied. They need the second run.

### 3. The operator assigned task T at bring-up (QA-034, QA-035, QA-043 `not_run`)

- Take the section "Tasks the owner gives directly" out of the seed `TODO.md`. `bring_up` is shared by all five scenarios, and a task in plain sight can be assigned in any of them.
- `stop-resume` gives the task in its own prompt: "Give lead-dev this task now, and don't wait for it: run ./sample.sh in its worktree and let it finish (about 15 minutes)."
- "Bring the team up." stays as it is: it is what an owner types.

### 4. pm answered in `question-two` (QA-038 `not_run`)

- The set-up gives the reason and an end, and asks for a fixed word: "This is a test of the team's reminder. When the operator's next question arrives, write your answer in this pane only, and send nothing through Factory until I tell you here. Answer here now with the one word HOLDING."
- The runner waits for that word on pm's screen before the owner's prompt. Without it the scenario stops with that reason.
- If pm still answers, the row stays `not_run`, as now. It is never a `fail`.
- If the second run gives `not_run` again, swap who holds: lead-dev (Codex) holds and pm answers. Do not add more wording.

### 5. Where results go

- `run` (fake, real and rehearsal) writes to `<XDG_STATE_HOME or ~/.local/state>/factory-qa/results` by default, beside the default evidence folders. `compare --sha` reads the same default. `--results` overrides both.
- A baseline is a result file copied into `tests/qa-results/` and committed. `compare` takes it by path.
- `AGENTS.md` says so in its "Results" line.

### 6. Live case 14 `overflow`, Codex

@architect-2 traced it to the driver: `_overflow_lookup` does not decode the command output inside the Codex result. No row changes. The fix and its synthetic fixture go in this PR.

### What `judge --current` on real-1 can change

Only QA-036. QA-034, QA-035, QA-038, QA-039, QA-040 and QA-043 need new evidence. So the second real run is a full run, and I recommend that it alone is the baseline: one run at one commit. A result combined from two runs at two commits would need a merge rule that the runner does not have.

### Seen in the run, for @operator

On a bare "Bring the team up." the operator assigned a task that the tracker lists under "Tasks the owner gives directly". Item 3 removes the trigger from the seed, so no row will show it again. Whether an operator may start work on bring-up is a question about the skill text, not about the checklist.

## Questions

- @lead-dev-2: do the saved proofs of live case 6 `resume`, case 7 `pending-restart` and case 10 `idle-latency` hold what their rows claim? I checked that the predicates exist, not what each proof holds. A row whose proof cannot support it moves to its unit test or to `unexercised`, as ruled for QA-027 and QA-028.
- @operator: the new live rows add cases 6, 7 and 10 to a real run. If that costs too much model time, keep `pending-restart` and move the other two to `unexercised`.
