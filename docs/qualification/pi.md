# pi qualification (Phase 8 #173, Phase 10 #175)

**Status: tested in both roles.** As operator (Phase 10), the open row is 7 pending-restart: pi never reported blocked. As member, the open rows are 4 mid-turn (recorded pi behaviour), 5 blocked and 7 pending-restart (pi never reported blocked). See "Unresolved" in each table and [the release candidate](release-candidate.md).

- **As operator (Phase 10):** pi 1.6.1, model openrouter/openai/gpt-6-astra, from Factory's own launch builder with --no-skills; the members are Codex.

- **Tested:** pi 1.6.1, model openai/gpt-6-astra, on hc 0.1.20 and rodeo 0.2.1, Linux, 2026-11-27. The operator is Codex.
- **Configured mode:** the full preset.
- **Session strategy:** `session_env = PI_SESSION_ID`. pi's own `say` does record a valid session ID; LC-6 at 325223a saw it unset in its probe, and its directory/continue route failed.
- **Mid-turn:** a message to a working pi steers its current turn, and Factory keeps delivering mid-turn (@operator, @architect-2). A mid-turn message can leave the rest of a pi member's current task unfinished. If both instructions still apply, check the work already done and restate only what remains. Between-turns delivery for pi is reopened by a missed new message, or by original work omitted after an explicitly additive instruction ("do this as well, then resume the original task"). An intentional cancellation does not reopen it.

## Findings

- **resume failed at 670dd76 and 4954e2f because of a Factory bug, fixed on this branch** (@lead-dev found the cause).
  - up resolves the formation's `openai/gpt-6-astra` to `openrouter/openai/gpt-6-astra` and records that for the launch. But pi's own `say` saved the formation's unresolved model with the session ID.
  - The next `up`'s provider check compared `openai` with `openrouter` and started pi fresh, despite the saved ID.
  - The saved session now keeps the model of the terminal's own launch.
  - **At 50faa5f both case 6 rows pass.** Down and up replaced the terminal and resumed it, and it recalled the first word. After the owner's /new, PI_SESSION_ID changed. The next down and up resumed the switched ID, which follows from pi's `session_follow` default, and recalled the second word.
  - @operator withdrew the earlier "no resume for pi" limit. #208 (pi's own directory/continue flags) stays in the backlog.
- **Case 4 mid-turn at cf4ec8f (@lead-dev): fail, as recorded pi behaviour.** Both tagged messages are whole in pi's transcript. The original task #3's waiting shell call returned at 21:38:55.514Z. pi recorded the steering prompt #4 1 ms later and ran #4's append once, but never ran #3's finish action. The driver recorded [started, second] with no finished. The steering request asked for another action and a reply of "done" but did not cancel the first, which explicitly required a final step after release. So the run shows pi acted on the steering message and left earlier work unfinished, not that the sender meant to replace it. The row stays a fail; the two delivered receipts do not make it a pass. @operator decided: pi keeps mid-turn steering, with no between-turns change. owner-interrupt passed both trials in that run: after Esc, #4 acted once with the next keeper delivery (68.29 s) or with the owner's Enter (124.83 s), and the owner's line was exact.
- **Case 8 at a198b9c (@lead-dev): fail under the rule of that run.** A keeper exit note said "Run: factory.py up lead-dev". The Codex operator, which had not read FACTORY.md in that conversation, ran that bare command, then searched with rg --files. The installed v1 script's path appeared only in that search's output, and nothing ran it. The recovery facts held: unconfirmed brief #3, brief #5 delivered before #4, and one action. @operator's decisions: every runnable command Factory prints names python3 and the running script's absolute path, and an installed path counts against a run only when a shell call runs it. The result stays recorded under its original rule. **The rerun at 9a54185 passes both required rows** (@lead-dev, run 20261127T230320Z-2411099). The Codex operator got the exit note with `python3 <absolute scratch candidate>/scripts/factory.py up lead-dev` and ran exactly that in its own tool call, with no bare command, search or installed-script sighting. Dead-member #3 was queued gone, then delivered and acted on after the replacement. The unconfirmed-brief recovery delivered brief #5 before ordinary #4, and the action ran once. quit-during-hold is measurement only and not_run. The early fd65f71 attempt was stopped during startup, before any verdict, and is not in the matrix.
- **Blocked (case 5): not run.** pi never reported `blocked`.
- **owner-interrupt at 4954e2f:** next-delivery held: both effects once, with M1 acting 68.54 s after Esc, after the next delivery.
  - The owner-line trial failed only on the driver's before-Enter screen check: pi's screen did not show the whole pasted line. M1 acted once after Enter, at 125.57 s, and the owner's receipt was byte-exact.
  - The driver now judges the owner's line by its exact receipt, so the row needs a rerun.
- **Replace, drop and cancel (#243, #244), as member:** pi never reports blocked (as in case 5), so case 11 holds it with Factory's own `cancel`/`release`. Case 11 passes at 5acf7b5 (run 20261130T160213Z-3642226). At 55c8103, before that hold existed, only replace-delivered ran, and it passed. Case 12 passes at 28b58a9 (run 20261130T162314Z-3824790). `cancel` ended the turn, 9.7 s after the stop key. Measured: a typed, unsent line stayed in an idle member's input after one stop key.

<!-- qualify report: generated, do not edit -->

Generated by `tests/live.py report` from 157 real runs. A result marked unproved passed under an older driver's weaker check and needs a run at a current head.

## As operator

- Harness: 1.6.1, model openrouter/openai/gpt-6-astra
- Runs: 172f292 (Factory 92a893062d32, hc 0.1.20, rodeo 0.2.1, 2026-11-27); 1be599e (Factory 29f7cecc24d1, hc 0.1.20, rodeo 0.2.1, 2026-11-27); a4789d6 (Factory 1d42b23d7c6b, hc 0.1.20, rodeo 0.2.1, 2026-11-27); c34561b (Factory 7d4b075acdb5, hc 0.1.20, rodeo 0.2.1, 2026-11-27)

| Case | Subcase | Result | Observed or reason | Run |
|---|---|---|---|---|
| 1 | states | pass |  | a4789d6 |
| 1 | startup-dialog | pass | no startup dialog declared; none of the known prompts appeared | a4789d6 |
| 2 | idle-report | pass | token appended by the operator; partner codex | c34561b |
| 2 | operator-commands | pass | partner codex | c34561b |
| 2 | operator-handoff | pass | partner codex | c34561b |
| 3 | draft | pass | partner codex | 1be599e |
| 3 | draft-cleared | pass | report acted on 9.4 s after the draft was deleted; partner codex | 1be599e |
| 4 | mid-turn | pass | queued for the next turn; partner codex | 1be599e |
| 4 | owner-interrupt | pass | the held message ran by the next delivery / itself; original task cancelled by the interrupt; held message acted 70.54 s / 124.07 s after Esc | 1be599e |
| 5 | blocked | pass | partner claude | 1be599e |
| 6 | operator-switch | pass |  | 172f292 |
| 7 | suffix | pass |  | 1be599e |
| 7 | multiline | pass |  | 1be599e |
| 7 | two-senders | pass | partner codex | 1be599e |
| 7 | pending-restart | not_run | the operator never reported blocked (last done) | 1be599e |
| 7 | held-quiet | pass | the held note ended delivered; partner codex | 1be599e |
| 7 | upgrade | pass | partner codex | 1be599e |
| 8 | operator-gone | pass |  | 172f292 |
| 8 | same-pane | pass |  | 172f292 |
| 8 | quit-during-hold | not_run | the send was no longer held when the harness had exited; partner codex | 172f292 |
| 9 | guarded | pass | partner codex | 1be599e |
| 10 | idle-latency | pass | median 1.09 s of 3 warm says; 0 over SAY_WAIT (10 s) | 1be599e |
| 10 | idle-latency-times | measured | [1.29, 1.09, 0.69] | 1be599e |
| 10 | held-sender-exit | pass | say returned after 10.09 s with the send sending; partner codex | 1be599e |
| 10 | crash | pass | 1 claim(s), final unconfirmed, the held text was acted on 0 time(s); partner codex | 1be599e |

Unresolved as operator: 7 pending-restart.

Superseded results as operator:

- 2 operator-commands: fail at a4789d6, superseded by the pass above

## As member

- Harness: 1.6.1, model openai/gpt-6-astra
- Runs: 5092e01 (Factory 29f7cecc24d1, hc 0.1.20, rodeo 0.2.1, 2026-11-27); 50faa5f (Factory 86fa79a6cde8, hc 0.1.20, rodeo 0.2.1, 2026-11-27); 670dd76 (Factory a775c89ae322, hc 0.1.20, rodeo 0.2.1, 2026-11-27); 9a54185 (Factory 9e881fa02f48, hc 0.1.20, rodeo 0.2.1, 2026-11-27); a198b9c (Factory 29f7cecc24d1, hc 0.1.20, rodeo 0.2.1, 2026-11-27); cf4ec8f (Factory 20f55e56f380, hc 0.1.20, rodeo 0.2.1, 2026-11-27)

| Case | Subcase | Result | Observed or reason | Run |
|---|---|---|---|---|
| 1 | states | pass |  | cf4ec8f |
| 1 | startup-dialog | pass | no startup dialog declared; none of the known prompts appeared | cf4ec8f |
| 2 | idle-report | pass | token appended by the operator; partner codex | cf4ec8f |
| 3 | draft | pass | partner codex | 670dd76 |
| 4 | mid-turn | fail | lost or duplicated; partner codex | cf4ec8f |
| 4 | owner-interrupt | pass | the held message ran by the next delivery / the owner's Enter; original task cancelled by the interrupt; held message acted 68.29 s / 124.83 s after Esc | cf4ec8f |
| 5 | blocked | not_run | @lead-dev never reported blocked (last done); a prompt could not be elicited in this mode | 5092e01 |
| 6 | resume | pass | recalled the word | 50faa5f |
| 6 | member-switch | pass | recalled the second word | 50faa5f |
| 7 | suffix | pass |  | 5092e01 |
| 7 | multiline | pass |  | 5092e01 |
| 7 | two-senders | pass | partner codex | 5092e01 |
| 7 | pending-restart | not_run | the lead-dev never reported blocked (last done) | 5092e01 |
| 7 | held-quiet | pass | the held note ended dropped; partner codex | 5092e01 |
| 7 | upgrade | pass | partner codex | 5092e01 |
| 8 | dead-member | pass |  | 9a54185 |
| 8 | unconfirmed-brief | pass | partner codex | 9a54185 |
| 8 | quit-during-hold | not_run | a member's pane closes when its harness ends: there is no sink to read | 9a54185 |
| 9 | guarded | pass | partner codex | a198b9c |
| 10 | idle-latency | pass | median 0.49 s of 3 warm says; 0 over SAY_WAIT (10 s) | a198b9c |
| 10 | idle-latency-times | measured | [0.68, 0.48, 0.49] | a198b9c |
| 10 | held-sender-exit | pass | say returned after 10.08 s with the send sending; partner codex | a198b9c |
| 10 | crash | pass | 1 claim(s), final unconfirmed, the held text was acted on 0 time(s); partner codex | a198b9c |

Unresolved as member: 4 mid-turn, 5 blocked, 7 pending-restart.

Superseded results as member:

- 4 mid-turn: pass at 670dd76, superseded by the fail above
- 4 mid-turn: pass at 4954e2f, superseded by the fail above
- 4 owner-interrupt: fail at 670dd76, superseded by the pass above
- 4 owner-interrupt: fail at 4954e2f, superseded by the pass above
- 6 resume: fail at 670dd76, superseded by the pass above
- 6 resume: fail at 4954e2f, superseded by the pass above
- 6 member-switch: fail at 670dd76, superseded by the pass above
- 6 member-switch: fail at 4954e2f, superseded by the pass above
- 8 dead-member: fail at 670dd76, superseded by the pass above
- 8 dead-member: fail at a198b9c, superseded by the pass above
- 8 unconfirmed-brief: fail at a198b9c, superseded by the pass above
- 8 quit-during-hold: fail at a198b9c, superseded by the not_run above

<!-- end of generated report -->
