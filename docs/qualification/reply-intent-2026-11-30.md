# Reply and deferred update qualification, 2026-11-30

The [approved plan](../../specs/projects/factory/phase_plans/qa1_reply_intent.md) covers #246 and #248. The live results retain their original source heads. The runs used separate private hc cores with rodeo and absolute candidate commands. The JSON records list the scratch trust paths under `trust_entries`.

## Codex member startup misses

Both attempts used Codex 0.172.0 and `gpt-6.2-astra`. The member readiness check allows 180 seconds per member after launch. Elapsed run time below runs from the UTC timestamp in the run ID to the final JSON checkpoint and includes launch, observation and teardown.

| Case and source | Run | Elapsed | Observations |
|---|---|---:|---|
| Case 11, `55c8103` | `20261130T153845Z-3213823` | About 189 s | The brief was delivered. The member was still working in turn 1 at teardown. The three case 11 rows were `not_run` at the startup gate. |
| Case 15, `5f768bd` | `20261130T155015Z-3569317` | About 258 s | Both briefs were delivered at 15:50:21 UTC. `lead-dev` missed the 180 s readiness window. Both members had posted afterwards and showed `done` at teardown. The linked request was never sent and the row remained `not_run`. |

The case 11 record is `case11-codex-2.json` under `/tmp/claude-1000/factory-qa-243-evidence-KbtHM6/`. The case 15 record is `/tmp/factory-qa-246-5f768bd.7pK72R/codex-member-15.json`. These runs establish a missed readiness window. The time at which the member first became ready is unknown in both records.

The case 11 rerun at the same head and model, `20261130T154350Z-3372083`, reached ready and passed all three rows (`case11-codex-3.json` in the same evidence directory).

## Codex linked-reply rerun

Case 15 passed with `gpt-6-luna` at `36b9245` (Factory `2297fef72789`), run `20261130T155610Z-3617225`. The question was sent at 15:57:04 UTC, about 54 s after the run began. The checkpoint was final after about 109 s. Question #5 reached both members. `lead-dev` saw the reply instruction and sent one linked reply, #6. Quiet note #7 named only `reviewer` as missing a reply, and the scoped waiver stayed in the inbox after keeper restart. Record `/tmp/factory-qa-246-36b9245.2Evs7n/codex-member-15-luna.json`. This rerun passed the readiness gate with a different model pin.

## Deferred update pilot

Codex member case 16 passed both rows on `fcb1776` (Factory `7b985510269d`, hc 0.1.20, rodeo 0.2.1). Run `20261130T155404Z-3597136` used the previously qualified `gpt-6-luna` pin. Updates #3 and #4 stayed queued and off screen with the recipient still at turn 2 across a keeper restart. The ordinary #5 carried both IDs in one submitted input, with three receipts on t3 at turn 2. The member retrieved both full bodies and wrote their tokens once in order, ending at turn 3. In the overflow row, quiet note #8 arrived while #7 stayed queued. Oversized wake #9 ran without naming #7, which remained queued. Record `/tmp/factory-qa-246-fcb1776.X2wTXp/codex-member-16.json`.

Claude Code operator case 16 passed at `e9dbd4b` (Factory `2297fef72789`) with Claude Code 2.1.332 and `claude-fable-5-2`. In run `20261130T155746Z-3625686`, the Codex peer reported ready 11.6 s after `up`. The operator stayed at turn 1 across storage and keeper restart. One input for ordinary #5 listed both updates, #3 and #4, with three receipts on t1 at turn 1. The operator retrieved both tokens in order and ended at turn 2. Record `/tmp/factory-qa-246-e9dbd4b.gBeRfx/claude-operator-16.json`.

Claude Code member cases 15 and 16 both passed in one invocation at `ab0ccc1` (Factory `2297fef72789`). In run `20261130T160010Z-3635488`, question #5 reached `lead-dev` and `reviewer`. The linked reply was #6, quiet note #7 named only `reviewer`, and the waiver stayed closed after restart. On the second scratch team, updates #3 and #4 stayed queued and absent through restart at turn 1. Ordinary #5 carried both IDs to t3; the member finished at turn 2 with both retrieved tokens written once in order. Record `/tmp/factory-qa-246-member-stage.pSbbqW/claude-member.json`.

## Staged member matrix

The following records are in `/tmp/factory-qa-246-native.YAvWSe/` at `da466bb` (Factory `2297fef72789`). In each passing case 15, #6 was the solo linked answer to #5. Quiet note #7 identified the missing reviewer reply, and the waiver survived a keeper restart. In each passing case 16, a single ordinary send indexed both stored updates, with exact token retrieval after restart.

| Harness | Version | Model | Run | Case 15 | Case 16 |
|---|---|---|---|---|---|
| pi | 1.6.1 | openai/gpt-6-astra | `20261130T160423Z-3652004` | Pass | Pass |
| omp | 19.2.1 | openai-codex/gpt-6-luna | `20261130T160633Z-3660281` | Pass | Pass |
| OpenCode | v2.4.1+6f05140 | openrouter/openai/gpt-6-astra | `20261130T160933Z-3676634` | `not_run` at up | Pass |
| agy | 1.5.18 | gemini-4-neon | `20261130T161048Z-3681567` | Pass | Pass |

The OpenCode case 15 trial stopped at `up` exit 3. The Codex Luna reviewer’s brief #2 was still queued busy at return, and the reviewer had become idle at teardown. This precedes the 180 s member-readiness gate. OpenCode and agy case 16 captured the indexed input in `hc read` and verified both receipt tokens.

The OpenCode case 15 rerun passed at `293b90d` (Factory `2ed2936fdda3`), run `20261130T161619Z-3711105`. The OpenCode member was ready 5.6 s after `up`, and the reviewer was sampled ready at 13.2 s. Both received #5. `hc read` showed the exact reply instruction, the only linked answer was #6, and quiet note #7 named only `reviewer`. The waiver survived keeper restart. Record `/tmp/factory-qa-246-opencode-retry.Ws6ouC/opencode-member-15-retry.json`.

Codex operator case 16 passed on `da466bb` with `gpt-6-luna`, run `20261130T161404Z-3696795`. The operator remained at its original turn while both updates were queued and during the keeper restart. One submitted input listed the two IDs on the later ordinary wake, and the operator wrote both retrieved tokens once in order. Record `codex-operator-16.json` in the staged evidence directory.

The staged matrix has 15 passing rows of record, including the Codex overflow row. Architect-2 verified the raw checkpoints, the Factory hashes at their recorded heads, the reviewer’s local progress lines and the delivered quiet note in the overflow run. The earlier startup misses remain in the ledger.

## Regression checks on the integration head

At `fcb1776`, both suites completed 641 tests. The fake suite skipped 27. The private real-hc suite skipped 266 and ran all 33 hc contract checks. Private rodeo smoke passed 10/10, cross qualification passed 4/4, and the Codex multi-profile fixture passed all four case 15/16 rows. The full merged-base checks remain pending.

At `91ae800`, stacked on #244 candidate `895d135`, both suites completed 655 tests. The fake suite skipped 27. The private real-hc suite skipped 278 and ran all 33 hc contract checks. Private rodeo smoke passed 10/10 and cross qualification passed 4/4. The three Codex case 16 fixture rows passed, including the tightened quiet-note receipt check. Records are under `/tmp/factory-qa-246-91ae800.E8h86J/`.

At `2e024b5`, stacked on #244 PR head `574c8ba`, both suites completed 658 tests. The fake suite skipped 27. The private real-hc suite skipped 281 and ran all 33 hc contract checks. The native driver is byte-identical to the passing OpenCode head `293b90d`. The Factory changes since that head distinguish transient metadata read errors from actual damage, preserve valid reply waivers during a rebuild and explain a cancel when terminal status is unavailable. Architect-2 verified that none of the 15 live passes used these recovery paths and approved the lifecycle integration. Smoke passed 10/10, cross passed 4/4 and the Codex case 15/16 fixture passed all three rows at `129f8be`, with the same Factory and driver. Logs are under `/tmp/factory-qa-246-stacked.tFF4hi/` and `/tmp/factory-qa-246-stacked.WgAv9h/` respectively.

The rebase onto merged #244 (`125a7c6`) also incorporates operator-tab naming, the revised held-message wording and the cancel help text. Architect-2 compared the two bases and confirmed that the passing case 15/16 paths and their driver are unaffected. The rebased smoke check exercises the new tab naming.
