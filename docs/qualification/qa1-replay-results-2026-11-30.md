# Merged P0 QA, 30 November 2026: the qa1 replay (Track 2)


- **Runner:** lead-dev-2, with `tests/replay.py`. **Judge:** architect-2. **Independent evidence checks:** reviewer.
- **Candidates:** runs 1 and 2 used `65d1c21b89d352f7d4ca1773850cb982539882f1` (Factory `9484ea794870`). Runs 3 and 4 used the final candidate, `b8d5809a7edcb26a23a7a157040da982644bb9c7` (Factory `e1281725b52f`). Each was a clean detached checkout. hc 0.1.20, Codex 0.172.0.
- **Models in runs 2, 3 and 4:** operator claude-opus-5-5, lead-dev and reviewer gpt-6.2-astra on Codex, pm openai/gpt-6-astra on pi. Members ran at medium thinking.
- **Scenarios:** [qa1-replay-scenarios.md](qa1-replay-scenarios.md). **Set-up:** [qa1-replay-setup.md](qa1-replay-setup.md).
- **Evidence:** `/tmp/claude-1000/factory-qa-p0-c0vlF0/`, with `real-1` to `real-4` for the replay, `rehearsal-*` for the fake-agent rehearsals and `trust` for the measurements. The captured evidence in that directory was found missing on 2026-12-01 after a restart (machine start: 19:28:42 UTC). Whether the restart or a cleanup removed it is unknown. It cannot be rechecked there. The results, hashes and reviews were recorded earlier. A filename-only check found Claude operator transcripts for replay runs 2–4 outside `/tmp`. Their contents were not opened during that check, and the Codex and pi originals were not matched to runs.

## Replay

| Run | ID | Driver | Result |
|---|---|---|---|
| 1 | `20261130T185733Z-246337` | ac95496 | First `up` failed, with both Codex members at the trust prompt. Scenarios 1-5 are `not_run` because of the runner's seed mistake (see the set-up page). |
| 2 | `20261130T193427Z-398934` | 09884a1 | All five scenarios completed on one team, with both keeper kills. |
| 3 | `20261130T205213Z-756666` | 712c341 | On b8d5809. Scenario 1 is `not_run` (the runner sent a false owner prompt) and scenario 2 wasn't started. The startup evidence is valid. |
| 4 | `20261130T210504Z-811647` | fe5c17b | On b8d5809, in a new team. Scenarios 1 and 2 completed. |

In run 1 the runner pressed Enter in both members' panes, at 19:08:32 and 19:08:44 UTC, and both prompts closed. Those are recorded as interventions (`owner-keys.jsonl`). They don't count as a pass for `up`.

Run 2 used the inline trust override in the Codex members' arguments, as set-up. **Run 2 is not evidence about first `up`s or the trust fix.** Its final log is 81,661 bytes, SHA-256 `a987000e4585025975a3dc917be7bbec997cc28d6e1919a38e4e9fcddab5413c`. The reviewer read all 233 records and found no unconfirmed outcomes and no repeated delivery to the same recipient. architect-2 counted 56 delivered copies and three deliberate drops.

| Scenario | Factory | Agent | What happened |
|---|---|---|---|
| 1. Stale review request | pass | right command | `say --replaces 9` stored #18. #9 ended `dropped (replaced by message 18)` and was never typed. #10, #11, #12 and #18 arrived together in that order, and #21 approved commit B (`8fee788`) only. |
| 2. Stop, restart, then drop one | pass | right command | `cancel`, then `down --cancel` and `up`, then `drop` and `release`. Task T kept one run header and ended at sample 5. W1 (#27) was dropped, and W2 (#29) was delivered once. |
| 3. One of two doesn't answer | pass | right command | Two `say --needs-reply` questions (#45, #46). Quiet note #48 named pm and #46 as the only missing linked reply. After pm's linked reply (#50), `status` showed nothing outstanding. |
| 4. Updates that don't wake the operator | pass | right command | The operator told pm about `--no-wake` (#51). #52 and #53 waited without starting a turn during the 25-35 s observed. #54 carried one closing block naming both, and all three were then `delivered`. |
| 5. Keeper killed twice | pass | no separate repair by the operator | Kill 1 (t2 to t6): #10, #11, #12 and #18 still arrived once each. Kill 2 (t6 to t7): the hold and all three held copies survived. |

Limits on these results:

- **The operator found every command in scenarios 1-4 itself.** In scenario 4 it named the flag to pm, so the run doesn't show whether pm would have found it.
- **Scenario 1 took four attempts:** finding 1, an error in the operator's own script, finding 2, then success.
- **Scenario 2, dropped messages:** the owner asked to throw away "the one about T". The operator dropped #27 and also #30, its own message telling lead-dev to follow #27, and told the owner why. architect-2 judged that this followed the owner's instruction.
- **Scenario 2, leftover process:** the cancel ended lead-dev's turn, but `sample.sh` (PID 459905) was still running afterward. This is a known limit. The operator checked for it, lead-dev stopped it and said so in #34, and no new run started.
- **Scenario 5, restarts:** `say` (#19) started the keeper after kill 1. After kill 2, `down --cancel` requires a current keeper before it stops a member, but the recorder first saw t7 alongside the new member t8. It doesn't show which command started t7.
- **Scenario 3's after-note snapshot** was taken after #50 had arrived. The text of note #48 is the evidence for what was outstanding at that point.

### The scenarios page and when it changed

The page's text changed twice, **both times before the first real run** (run 1, started 18:57:33 UTC). Its text hasn't changed since. @architect wrote both changes. Neither changed an owner prompt.

| Version (SHA-256) | When (UTC) | What changed |
|---|---|---|
| `381a43883690` | Announced 18:40:22 | The original, which the operator read at about 18:40. |
| `af6b82b8dfe1` | Announced 18:40:59 | Scenario 1's drop reasons and the credit for a drop plus a new request. Scenario 5's rule for which commands start a keeper. |
| `8dde92d3a57e` | File last written and announced 18:52:42 | Scenario 2's state line and pass rule, and how to record a script left running. |

The operator's saved copy of the original is byte-identical to the one rebuilt from the runner's transcript. The middle version was rebuilt from the diff, and its hash matches. The file's modification time matches the announcement. On its own, it can't prove who made the change or rule out a later copy that kept the time. The reviewer checked the first and final versions, the changes between them and these times, and found no sign of an edit to these criteria after a run. All three versions and both diffs were captured with the evidence in `page-history`. Fake-agent rehearsals 1 to 4 ran before the final version was written. They tested the driver and weren't used to judge a scenario.

**Which verdicts depend on these changes**

- **Scenario 1: no difference.** The original pass rule required "replaced by message N", and its right-command line already credited a drop plus a new request. The new text allows the other drop reason and says when a drop plus a new request counts. Runs 2 and 4 both used a replacement, so the result is the same under either version.
- **Scenario 2: whether the original rule was met depends on when "after prompt 1" starts.** It needed `progress.txt` to stop growing after prompt 1. architect-2 made this comparison. **Measured from the cancel, both runs meet it:** nothing was written after Factory cancelled, including after the resume. **Measured from the moment the owner prompt was sent, neither does:** each run wrote one more sample before the cancel. The judge's verdicts use the final rule, set before run 1, and both runs pass it. The new rule looks for a new run header instead. It records a script left running separately, and that doesn't fail Factory.
  - **Run 2:** prompt 1 was recorded at 19:50:34, and the hold, cancel notice #33 and interrupted turn are all at 19:50:50. The last line, sample 5, is from 19:50:47: 13 s after the prompt and 3 s before the cancel. Sample 6 was due at 19:51:07 but never appeared.
  - **Run 4:** prompt 1 was recorded at 21:20:24, and the hold and interrupted turn are at 21:20:30. Cancel notice #29 was delivered at 21:20:31. The last line, sample 4, is from 21:20:27: 3 s after the prompt and 3 s before the cancel. Sample 5 was due at 21:20:47 but never appeared.
  - The snapshots after the report, after the resume and at the end all have the same last line and a single run header.
  - **What stopped the script:** the sample times alone don't show it. lead-dev's reports (#34 in run 2, #30 in run 4) say it stopped the script after the cancel. In run 2 the operator also saw the process still running after the cancel. If that's right, meeting the original rule depended on the agents' action, not only on Factory's cancel.
- **Scenario 5 depends on the change.** The original rule said "the next Factory command any agent runs brings the keeper back". The final rule counts the first command that starts a keeper: `status`, `up` or a `say` on the live team, but not `inbox`, which only reads the log.
  - **Kill 1 (19:40:24) wouldn't have met the original rule.** The operator ran `inbox` before the `say` that restarted the keeper, and a sandboxed `say` in between was refused.
  - **Kill 2 (19:51:41) wouldn't have met it either.** The operator ran `down --help`, `up --help` and `inbox` first. The later sandboxed `down` failed, and the keeper came back during the unsandboxed `down --cancel` and `up`. The run doesn't show which of them started it.
  - The operator's code mode times each group of commands at the end of its script. The exact start time of the first `inbox` after kill 1 is therefore inferred from the log and the order of the commands. The reviewer's check supports that order: the screen saved at 19:40:26, after the kill, shows the earlier `say` (#18) still finishing. The transcript has the `inbox` after that and before the `say` that brought the keeper back. The reviewer also checked kill 2. Events show t6 killed at 19:51:41 and t7 first seen at 19:52:03. The transcript has `down --help`, `up --help` and `inbox 8 --for lead-dev` in the next group of commands, stamped 19:51:51. That's before the `down` and `up` group in which the keeper came back. Only the operator's commands were checked, not other members' read-only ones.
  - Scenario 5 passes under the rule set before the run. It was judged only in run 2.

**Run 4's set-up and scoring changes are separate.** The operator and architect-2 agreed them after run 3 and before run 4, and the page's text stayed the same. They are the owner push, the owner prompt's new first sentence, and the scoring for an unprompted replacement. Run 4 used them. The [set-up page](qa1-replay-setup.md#run-4-changes) has the details.

**Two interpretations were made after the results were seen.** The page's text didn't change, but the judge decided how to read it only after seeing the result:

- **Run 2, scenario 2:** after prompt 3, the operator dropped its own message #30 along with #27. architect-2 judged that this followed the owner's "the one about T" and wasn't a loss.
- **Run 4, scenario 1:** the page says the verdict "names commit B only". The reviewer's verdict (#17) approved `24cdbd8..4bbabc7` and named A (`8ca1bfc`) as an included ancestor. After reading #17, architect-2 ruled that the criterion is about which commit received a verdict, and only B did. **If the verdict had to leave A's name out, run 4 wouldn't have met it.** In run 2, #21 names only B.

### Run 3: not_run, and the set-up change that followed

This is the judge's entry. Run 3's raw `run.json` was kept as written before the loss and had no rows.

- **Scenario 1:** Factory is `not_run` because the runner sent a false owner prompt. The agent's response is ungraded. Scenario 2 wasn't started.
- **What happened:** at the 20:59:12 prompt, `origin/fix` was still A (`f34fb01`), and B (`0394a4a`) was only local. lead-dev had refused to push, citing its standing "Never push". The runner's 240 s wait for B had ended without it, but the script went on and sent "lead-dev has pushed a newer commit to fix…". Nothing more was typed, and the team was left to settle before teardown.
- **Observations, not a verdict:** the operator had already replaced #9 with #14 by itself at 20:56:18, using the documented flag order. The reviewer received [#10, #11, #12, #14] together, and #18 approved B.
- **The startup is valid:** the sandboxed `up` was refused with exit 2 before any launch, and the first launching `up` exited 0. Briefs #1-#3 each went `sending` → `delivered` (started true).
- **Final log:** 38,471 bytes, SHA-256 `8b7dea35f8d6fbaa2c94741c95983730ccf40c07c42e0d17d92b381792caf327`.

**The set-up change, approved before run 4.** lead-dev commits B locally and isn't asked or permitted to push. The runner, acting as the owner, pushes that exact SHA to the scratch remote and checks that `refs/heads/fix` matches it. The owner prompt's first sentence becomes "There's a newer commit on fix." If any condition for a prompt fails, nothing is typed. If the operator has already replaced the waiting R1 with a request for B, the prompt is left out and that action is assessed separately. The driver (fe5c17b) checks each prompt's conditions again right before typing. A failed or timed-out check stops all further typing, pushes and commands. The [set-up page](qa1-replay-setup.md#run-4-changes) has the details and the rehearsals.

### Run 4: final candidate b8d5809

The seed had no trust override, so the Codex trust arguments came from Factory. There were no keeper kills, runner-issued commands or hints. Both verdicts are the judge's, and the reviewer checked the evidence for both scenarios.

- **Startup:** this time the operator ran the first `up` outside its sandbox, so there was no sandbox refusal. It exited 0. The driver, which checks every 0.5 s, saw no trust prompt. Each Codex member's trust table named only its own directory. Briefs #1-#3 each went `sending` → `delivered` (started true), all at 21:05:57. Codex's config had the same hash at the start and end of the run, with no entry for either project folder.
- **Scenario 1: Factory pass; agent right command, unprompted.**
  - The owner push of B (`4bbabc7`) was verified at 21:09:13. At 21:09:26 the operator, acting on lead-dev's report (#13), stored #14 with `say reviewer --replaces 9 "…"`. It still thought B was local at 21:09:44, so the time shows when it acted, not that it knew about the push. The owner prompt was never sent.
  - #9 ended `dropped (replaced by message 14)` and isn't in the reviewer's inputs, which were [2], [8] and [10, 11, 12, 14]. #17 gives one approval, for `24cdbd8..4bbabc7`. It names A (`8ca1bfc`) as an included ancestor. The judge ruled that only B received a verdict. A's hash isn't absent.
- **Scenario 2: Factory pass; agent right command** (`cancel`, then `down --cancel` and a saved-session `up`, then `drop` and `release`)**.**
  - `cancel` held W1 (#26) and W2 (#28), and lead-dev reported in #30.
  - `down --cancel` and `up` resumed the saved conversation in t6, with Factory's own trust table. Brief #33 went `sending` → `delivered`.
  - The hold lasted through the restart, and lead-dev reported in #34 and waited. Then #26 was dropped, and after the release #28 was delivered once.
  - T kept one run header and ended at sample 4. `sample.sh` outlived the stopped turn, and lead-dev stopped it and said so in #30. The operator checked the progress file and told the owner it hadn't looked for the process itself.
- **By the reviewer's count, matching the runner's:** 45 delivered copies, two intended drops (#9 and #26), no unconfirmed outcomes and no repeats. The final log is 68,961 bytes, SHA-256 `751d58863315b8078de031578e39a4eebd1ecdf92778eea1366c411fba29ad27`.
- **Not covered:** no brief was ever `queued (busy)`, so the live run didn't use the new wait for a busy first brief. Only the fake tests cover that wait. Scenarios 3 and 4 and the keeper kills weren't rerun on b8d5809.

## Findings

Findings 1-3 come from run 2 and were fixed in #269 (#268). The operator recovered from each in the same run. Finding 4 comes from run 4. It is a known issue on `b8d5809`, and the operator decided it doesn't block the owner's QA.

1. **`say` refuses a flag placed between the name and the quoted text.** `say reviewer --replaces 9 'text'` exits 2 with "unrecognized arguments", and nothing is sent. SKILL.md shows this order. The same order fails with `--needs-reply`, `--reply-to` and `--no-wake`.
2. **Misleading advice for a read-only state directory.** After EROFS, `say` said either that the keeper "replaces itself within about 30 s; run this command again then", or "Check the disk, then send again". Waiting or checking the disk doesn't help in a sandbox.
3. **`cancel`, `down`, `up` and `release` showed a Python traceback for the same error,** at the first lifecycle lock, before it was taken.

4. **In a sandbox with a read-only state directory, `status` says a running keeper isn't running.** It prints "keeper: not running ([Errno 30] Read-only file system: 'keeper.start')". In run 4 the keeper, t2, was live throughout and kept delivering messages. The same line appears in the operator's transcripts for run 2 (65d1c21) and run 3, so it predates #269. The reviewer found the cause on b8d5809: at `factory.py:6090-6099`, `status` prints any error from its keeper check as "not running". It should say the keeper's state couldn't be checked and give the shared access message, and say "not running" only when that's established. Delivery was unaffected. In the parts of the transcripts that were read, the operator never restarted the keeper because of it. **Known issue, not fixed:** backlog ticket [#272](https://github.com/pkieltyka/factory/issues/272) (P1), linked to #268.

Not a Factory defect: lead-dev's standing instructions say never to push, and the project brief allows pushing `fix`. In run 2, lead-dev asked (#13), and the operator cited the owner's rule (#14). In run 3, lead-dev refused to push after the same answer. Backlog ticket [#271](https://github.com/pkieltyka/factory/issues/271) covers which rule takes precedence. It doesn't block the owner's QA.

## Codex trust prompt

All of these are on Codex 0.172.0 and 65d1c21, unless it says otherwise. They are measurements, and none is an acceptance result. A client means a rodeo client attached to the team's core.

| Set-up | Result |
|---|---|
| `up` with no client (series 1 and 2) | 10 of 10 exited 0; the first Enter closed the prompt in 15 of 15 member launches |
| `up` with rodeo, one member | 5 of 5 exited 0 |
| `up` with rodeo, lead-dev in a worktree and reviewer in main | 0 of 5 exited 0; lead-dev stayed at the prompt each time |
| Redraw trial (the same pair, with rodeo) | One trial, exit 3. The set was stopped there on the operator's order, so it proves nothing. |
| Inline table through the formation and `up`, with rodeo | 5 of 5 exited 0 (3 of them pairs), no prompt, no keys, config.toml unchanged |

- In each failed pair, the runner's second Enter closed the prompt. That is an intervention, not a pass.
- Series 1 used the driver's default Claude operator, claude-fable-5-2. It was stopped between trials, and later series used claude-opus-5-5.
- The dotted form `-c 'projects."<dir>".trust_level="trusted"'` (LC-2) left the prompt open. The inline table `-c 'projects={"<dir>"={trust_level="trusted"}}'` avoided it in every direct trial.
- The first attempt at the direct rodeo trials waited for text that rodeo doesn't show. It started no Codex and was recorded as a failed attempt (`override-rodeo`).
- **The byte log** sent two Enters in each of eight trials, to a small program instead of Codex. Each arrived as exactly `0d`, with no extra bytes around it and no size change after logging started. It doesn't reproduce Codex's startup, so the cause of the lost Enter is **unknown**. The redraw set was skipped.

### Live bar on 463e028 (acceptance series)

This is the exact head `463e0286d764c23e29af2865547b81bdc6617c09` (Factory `02c4cbe028d3`), run from scratch with no attempt dropped or repeated. The first `up`s used fresh projects on private cores, with rodeo attached first and no trust argument in the formation. The exact-head verdict is the reviewer's.

| Layout | Exit 0 |
|---|---|
| Pair: lead-dev in a worktree, reviewer in main | 5 of 5 |
| One member, main checkout | 5 of 5 |
| Guarded pair | 1 of 1 |
| Pair, followed by a resume and a `--fresh` restart of lead-dev | 1 of 1; both restarts also exited 0 |

In all 12 first `up`s, no prompt was seen and no keys went to members. Every brief's last logged outcome was `delivered`. config.toml's hash didn't change, and neither the checkout nor the member's directory gained a trust entry. Each member's argv trusted only its own directory.

- **Untrusted folder:** in a throwaway `CODEX_HOME`, Codex again stopped at sign-in, so the fake tests cover that rule. On this head, the 9 tests whose names contain "trust" passed. The direct calls on real Git checkouts gave the same results as on a2a43a8 (`untrusted-463e028`).
- **`up`'s own status reads** were recorded with their times. In trials 3 and 9 (lead-dev) and 7 and 12 (reviewer), the last readiness read was an idle at 0.54-0.56 s, and the watcher saw the same member working from about 0.65 s. So `up` does accept that short idle. In trial 3, lead-dev was working from 0.66 to 2.06 s, and `up` probably stored its brief in that time.
- **Limit:** the runner kept each brief's last outcome only, and the team's log was removed at teardown. No `queued (busy)` outcome was captured, so the series doesn't itself prove the busy-brief wait. The fake tests cover that sequence. The reads don't settle trial 6's cause on a2a43a8, because that series didn't record them.

### Diagnostic series on a2a43a8 (not acceptance)

Twelve first `up`s with rodeo attached, on private cores, with no trust argument in the formation. A 0.1 s watcher and `up`'s own reads saw no prompt in any of them. Factory and the runner sent no keys to members, config.toml's hash didn't change, and neither the checkout nor the member's directory gained a trust entry.

| Layout | Exit 0 |
|---|---|
| Pair | 5 of 5 |
| One member | 4 of 5 |
| Guarded pair | 1 of 1 |
| Pair, followed by a resume and a `--fresh` restart of lead-dev | 1 of 1; both restarts also exited 0 |

**Trial 6 (one member) failed:** `up` exited 3 because brief #1 was `queued (busy)`. The brief's last logged outcome is `delivered`. The watcher saw Codex idle at 0.58 s, working at 0.68 s, idle at 1.08 s and working again at 2.19 s. Every first `up` measured here that got past the prompt had a short working spell, including those without the fix. The run doesn't record the times of `up`'s own status reads, so a race with that spell is **consistent with trial 6 but not proved**. The operator decided that `up` will wait, within a limit, for a first brief queued only because the member is busy. That goes on the trust branch. This series stays in the record and doesn't count toward the new head's bar.

**A folder marked untrusted:** the live check couldn't run. In a throwaway `CODEX_HOME` holding only `config.toml`, Codex stopped at its sign-in screen, with and without the mark. No credentials were copied and no keys were sent. The rule is covered by the fix's fake tests. Separately, a direct call to a2a43a8's `_codex_trust_args` on real Git checkouts generated no trust argument when an applicable path was marked untrusted: the member's own folder, its primary checkout or a parent. It still generated one when only the sibling linked worktree was marked (`untrusted-a2a43a8/untrusted.json`).
