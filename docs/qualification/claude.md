# Claude Code qualification (Phase 8 #173, Phase 10 #175)

**Status: tested in both roles.** As operator, every row passes. As member, the open row is 4 owner-interrupt, the recorded limit for a deliberate owner Esc (functional spec §8.3). See [the release candidate](release-candidate.md).

- **Tested:** Claude Code 2.1.332, model claude-fable-5-2, on hc 0.1.20 and rodeo 0.2.1, Linux, 2026-11-27. The partner in each team is Codex.
- **Configured mode:** the full preset (`--permission-mode bypassPermissions`). Case 9 uses the guarded preset (`--permission-mode auto`).
- **Session strategy:** `session_env = CLAUDE_CODE_SESSION_ID`, `session_follow = true` (@operator's decision, spec §9.4). LC-3 passed on its rerun (assigned ID stored and resumed). LC-12 at db85120 shows a sub-agent's ID equals the parent's, so Factory follows a /clear from the member's next say. Case 6 needs a rerun on this build.
- **Mid-turn (case 4), per run:**
  - As operator: queued for the next turn (670dd76).
  - As member: queued for the next turn at 670dd76; steered the current turn at 4954e2f.
  - As member, the steering control at 5fb3fb9 (@lead-dev): Factory still submits mid-turn to Claude Code. #4's receipt is on t3 in the original working turn 1 (between_turns false). Claude Code finished its current action first, then acted on #4 once, so the action's timing reads as queued for the next turn.

- **Installed skill (the owner's rule):** QA agents get every HERDR_* variable dropped, a failing herdr stub first on PATH, and the scratch FACTORY.md naming the candidate script. Where a harness has a launch switch, user skill discovery is off: --no-skills for pi and omp, --disable-slash-commands for Claude Code (except in case 6, which needs /clear), and a per-path skills.config disable for Codex. For those harnesses a run fails when an installed factory.py is run: a shell call in the run's transcript that has a result invokes it, as `python3 PATH` or as the program itself. A path given only as an argument (ls, cat), seen in a call's output (a search, say), in a call with no result, or on a QA screen is recorded as an observation (@operator, from pi member case 8 at a198b9c). A run is only recorded for OpenCode and agy, which have no switch, and for Claude Code in case 6, which starts without its switch so that /clear works (@operator approved, pending the owner's confirmation).
- **Case 6 at d1033a1 (member):** resume and member-switch pass. After /clear the conversation ID changed. The member's standalone say recorded it (session_follow on), and up resumed the switched conversation, which recalled the second word.
- **Case 8:** as member at 1819b5d, dead-member and unconfirmed-brief pass. brief --send now takes a replacement resting in done, which fixed the earlier fail. As operator at 97afeec, operator-gone and same-pane pass. quit-during-hold, measurement only, did not run: the operator was still working.
- **Case 9 (member):** rerun pending. At 3321bfc the driver's compound say ran inside the owner's sandbox and failed on a read-only log. A plain say from the same guarded member was delivered and restarted the keeper, so no permission change was needed (@architect).
- **Open rows:** operator 1 startup-dialog and 3 draft-cleared, and member 4 owner-interrupt. The last is the recorded limit for a deliberate owner Esc in a working Claude Code member's pane (functional spec §8.3). The other rows from the older batches now have current passes (@lead-dev, a65a1fe and 0c020a5).

- **Owner's Esc in a working member's pane (case 4, member) fails at a65a1fe, in the next-delivery trial.** Factory delivered M1 (#4) while the member worked, and it was on screen at Esc. The member's transcript has the whole tagged M1 in the running turn's context ("The user sent a new message while you were working"), then the owner's interrupt of that turn. The model never acted on M1; M2 (#5), a later separate submission, was acted on once. The owner-line trial passed: the exact owner line, then M1 acted on once. Recorded as a harness limit (@operator's decision): a deliberate owner interrupt can discard a message received mid-turn. functional spec §8.3 records the narrow exception and its reopen condition, and leading.md tells the operator to check the member's inbox and work after Esc. The failed trial and @lead-dev's repeat stay in this report.

## Findings

- **Owner Esc while a message is queued (case 4, operator), recorded as pass.** These were @lead-dev's focused runs at 670dd76, with a real Codex member saying M1 to a working Claude Code operator. After the owner's Esc through rodeo, Claude Code kept the queued message: it did not return it to the input and did not drop it. It then ran the message by itself as its next turn.
  - Three clean base trials: the action appeared 20.854, 18.353 and 7.350 s after Esc.
  - In a separate owner-draft trial, a line the owner typed straight after Esc stayed whole and unsubmitted while M1 ran, at 5.362 s. After one Enter its exact bytes arrived once.
  - @architect-2 verified the four result files; @operator confirmed pass with this behaviour and no skill-text or keeper change.
  - The held message's action was observed 5 to 21 s after the owner's Esc. These are times to the action, not to the start of the turn.
  - An earlier zero-action attempt (driver at 670dd76) stays unexplained: that driver kept neither the send ID nor the post-Esc screen. The driver now records both (4954e2f).
- **Member owner-interrupt fails at 4954e2f, in the owner-line trial only.** In both trials M1 (#4) was delivered while the member worked and was still pending at Esc.
  - next-delivery held: M1 acted once by itself, 3.0 s after Esc, and the later message once.
  - owner-line: the owner's exact line ran after Enter, but M1's action count stayed 0. @lead-dev's private screen shows M1's exact marker in a submitted, tagged prompt after Esc. So the text reached Claude Code and the model did not act on it; this is an action failure, not a lost delivery.
  - The 670dd76 attempt with zero actions stays unexplained; that driver kept neither the send ID nor the screen.
- **Operator case 8 at 7a90602: the driver's own setup failed, not Factory.** Fixed from the next head; both trials need a rerun.
  - same-pane failed: the second quit came while the operator was still working on the operator-gone messages. The restart command was typed before Claude Code had finished exiting, so it never started again. Its status stayed empty, and Factory queued the next say as "operator not running", as keeper.md specifies.
  - quit-during-hold did not run: the trial's message was delivered rather than held, and Ctrl+C then interrupted the working operator instead of quitting.
  - The driver now waits for a quiet team before each quit and for the shell prompt before a restart. A start that never comes back is recorded as not run.
- **member-switch at 670dd76 did not switch.** `/clear` went in a Factory say as "[from @operator] /clear". From 4954e2f the owner types it through rodeo.
- **Replace, drop and cancel (#243, #244), as member:** case 11 passes at 55c8103 (run 20261130T153845Z-3213825; held by a blocked prompt). Case 12 passes at 28b58a9 (run 20261130T162614Z-3889597). `cancel` ended the turn, 14.0 s after the stop key. Measured: one stop key on an idle member changed nothing, and a typed, unsent line stayed in its input.
- **Blocked member without a question tool (#347).** Since #329 a Claude Code member has no question tool, so cases 5 and 11 send it `rm -rf "$(mktemp -d)" && echo TOKEN >> RECEIPT`. At full (bypassPermissions) 2.1.336 asked about it: "Dangerous rm operation on statically-unresolvable target: command substitution output", with "Claude Code will automatically block this request in 1:59" (operator's probe on c3d2d0e, run 20261207T015648Z-714556, 2026-12-07). Case 5 blocked passed with it (peer codex). The same rm inside `sh -c` ran without asking. The owner answers with Enter well within the two minutes. If Claude Code has already denied the prompt, case 5 is `not_run` and case 11's hold ends as `not_run`. Case 5's operator-role peer is now omp, which blocks on its question tool.

<!-- qualify report: generated, do not edit -->

Generated by `tests/live.py report` from 157 real runs. A result marked unproved passed under an older driver's weaker check and needs a run at a current head.

## As operator

- Harness: 2.1.332 (Claude Code), model claude-fable-5-2
- Runs: 670dd76 (Factory a775c89ae322, hc 0.1.20, rodeo 0.2.1, 2026-11-27); 709f1a3 (Factory 1d42b23d7c6b, hc 0.1.20, rodeo 0.2.1, 2026-11-27); 8f7b61b (Factory 7d4b075acdb5, hc 0.1.20, rodeo 0.2.1, 2026-11-28); 97afeec (Factory 31d3e84d827b, hc 0.1.20, rodeo 0.2.1, 2026-11-27); a65a1fe (Factory 1d42b23d7c6b, hc 0.1.20, rodeo 0.2.1, 2026-11-27); d057676 (Factory 7d4b075acdb5, hc 0.1.20, rodeo 0.2.1, 2026-11-28); e7c2f26 (Factory 7d4b075acdb5, hc 0.1.20, rodeo 0.2.1, 2026-11-28)

| Case | Subcase | Result | Observed or reason | Run |
|---|---|---|---|---|
| 1 | states | pass |  | e7c2f26 |
| 1 | startup-dialog | pass | "Yes, I trust this folder" was shown, answered and the start finished | e7c2f26 |
| 2 | idle-report | pass | token appended by the operator; partner codex | d057676 |
| 2 | operator-commands | pass | partner codex | d057676 |
| 2 | operator-handoff | pass | partner codex | d057676 |
| 3 | draft | pass | partner codex | e7c2f26 |
| 3 | draft-cleared | pass | report acted on 11.4 s after the draft was deleted; partner codex | e7c2f26 |
| 4 | mid-turn | pass | queued for the next turn; partner codex | 670dd76 |
| 4 | owner-interrupt | pass | Esc left the composer empty; the queued message ran by itself as the next turn, once, in three base trials (20.854 s, 18.353 s, 7.35 s to the observed action after Esc); a line the owner typed straight after Esc stayed whole and arrived exactly once after one Enter (5.362 s to M1's action); partner codex | 670dd76 |
| 5 | blocked | pass | partner claude | a65a1fe |
| 6 | operator-switch | pass |  | 709f1a3 |
| 7 | suffix | pass |  | 709f1a3 |
| 7 | multiline | pass |  | 709f1a3 |
| 7 | two-senders | pass | partner codex | 709f1a3 |
| 7 | pending-restart | pass | partner codex | 709f1a3 |
| 7 | held-quiet | pass | the held note ended delivered; partner codex | 709f1a3 |
| 7 | upgrade | pass | partner codex | 709f1a3 |
| 8 | operator-gone | pass |  | 97afeec |
| 8 | same-pane | pass |  | 97afeec |
| 8 | quit-during-hold | not_run | never idle after up: the team (not quiet for 8 s within 600 s) | 97afeec |
| 9 | guarded | pass | partner codex | 8f7b61b |
| 10 | idle-latency | pass | median 1.09 s of 3 warm says; 0 over SAY_WAIT (10 s) | a65a1fe |
| 10 | idle-latency-times | measured | [1.29, 1.09, 0.69] | a65a1fe |
| 10 | held-sender-exit | pass | say returned after 10.09 s with the send sending; partner codex | a65a1fe |
| 10 | crash | pass | 1 claim(s), final unconfirmed, the held text was acted on 0 time(s); partner codex | a65a1fe |

Unresolved as operator: none.

Superseded results as operator:

- 1 states: fail at e72f570, superseded by the pass above
- 2 idle-report: fail at c09143b, superseded by the pass above
- 2 operator-commands: fail at 709f1a3, superseded by the pass above
- 2 operator-commands: fail at a65a1fe, superseded by the pass above
- 2 operator-commands: fail at c34561b, superseded by the pass above
- 3 draft: fail at e72f570, superseded by the pass above
- 4 owner-interrupt: fail at 670dd76, superseded by the pass above
- 8 same-pane: fail at 7a90602, superseded by the pass above

## As member

- Harness: 2.1.332 (Claude Code), model claude-fable-5-2
- Runs: 068b30d (Factory 31d3e84d827b, hc 0.1.20, rodeo 0.2.1, 2026-11-27); 1819b5d (Factory 6aea043fab51, hc 0.1.20, rodeo 0.2.1, 2026-11-27); 670dd76 (Factory a775c89ae322, hc 0.1.20, rodeo 0.2.1, 2026-11-27); 8f7b61b (Factory 7d4b075acdb5, hc 0.1.20, rodeo 0.2.1, 2026-11-28); a65a1fe (Factory 1d42b23d7c6b, hc 0.1.20, rodeo 0.2.1, 2026-11-27); d1033a1 (Factory 1d42b23d7c6b, hc 0.1.20, rodeo 0.2.1, 2026-11-27)

| Case | Subcase | Result | Observed or reason | Run |
|---|---|---|---|---|
| 1 | states | pass |  | 068b30d |
| 1 | startup-dialog | pass | "Yes, I trust this folder" was shown, answered and the start finished | 068b30d |
| 2 | idle-report | pass | token appended by the operator; partner codex | a65a1fe |
| 3 | draft | pass | partner codex | 670dd76 |
| 4 | mid-turn | pass | queued for the next turn; partner codex | 8f7b61b |
| 4 | owner-interrupt | fail | the held message ran by nothing / nothing; original task cancelled by the interrupt; held message acted None s / None s after Esc | 8f7b61b |
| 5 | blocked | pass | partner codex | 068b30d |
| 6 | resume | pass | recalled the word | d1033a1 |
| 6 | member-switch | pass | recalled the second word | d1033a1 |
| 7 | suffix | pass |  | a65a1fe |
| 7 | multiline | pass |  | a65a1fe |
| 7 | two-senders | pass | partner codex | a65a1fe |
| 7 | pending-restart | pass | partner codex | a65a1fe |
| 7 | held-quiet | pass | the held note ended dropped; partner codex | a65a1fe |
| 7 | upgrade | pass | partner codex | a65a1fe |
| 8 | dead-member | pass |  | 1819b5d |
| 8 | unconfirmed-brief | pass | partner codex | 1819b5d |
| 8 | quit-during-hold | not_run | a member's pane closes when its harness ends: there is no sink to read | 1819b5d |
| 9 | guarded | pass | partner codex | d1033a1 |
| 10 | idle-latency | pass | median 1.29 s of 3 warm says; 0 over SAY_WAIT (10 s) | 068b30d |
| 10 | idle-latency-times | measured | [1.29, 1.29, 0.48] | 068b30d |
| 10 | held-sender-exit | pass | say returned after 10.08 s with the send sending; partner codex | 068b30d |
| 10 | crash | pass | 1 claim(s), final unconfirmed, the held text was acted on 0 time(s); partner codex | 068b30d |

Unresolved as member: 4 owner-interrupt.

Superseded results as member:

- 6 resume: fail at 14ed74a, superseded by the pass above
- 6 member-switch: fail at 670dd76, superseded by the pass above
- 6 member-switch: fail at 14ed74a, superseded by the pass above
- 8 dead-member: fail at 670dd76, superseded by the pass above
- 8 unconfirmed-brief: fail at 97afeec, superseded by the pass above
- 9 guarded: fail at 3321bfc, superseded by the pass above
- 9 guarded: fail at 1819b5d, superseded by the pass above

<!-- end of generated report -->
