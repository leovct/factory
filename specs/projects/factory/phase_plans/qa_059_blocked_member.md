---
status: draft
---

# QA-059 never gets a verdict in a real run (#327)

Base `cb1faf8` (v2.0.2). Changes `tests/qa.toml`, `tests/test_factory.py` and one sentence in `docs/qualification/codex.md`. Factory itself (`skill/`) and the QA runner's code are not touched.

Approved by the operator with architect-2's correction (messages 260 and 262). This file holds the approved form.

## Decision

1. **QA-059 names omp instead of Codex.** The row stays a gating `live` row about a real member that really reports `blocked`. Only `harnesses` changes, from `["codex"]` to `["omp"]`.
2. **A unit regression pins that choice.** The new unit row QA-092 loads the real QA-059 row, requires it to be a gating live row on the omp member, and judges saved proofs with the existing judge. This is the growth rule's row and unit test.

In this profile (the full preset) the Codex member did not report `blocked`, and no prompt can make it, so the case itself is not changed.

## What I found

**Why the Codex member did not report blocked in this profile.** The case asks the member: "ask me one multiple-choice question with your question tool, and wait for my answer". I read the Codex member's own session for this trial in both runs of 2026-12-05, in place (`~/.codex/sessions/2026/12/05/`, the two sessions whose working directories are `/tmp/factory-qa-bbsyt3hl/work` and `/tmp/factory-qa-t5nzwkf8/work`; nothing was copied). Both show the same thing, on codex-cli 0.174.0:

| Run | What Codex did | Row's reason |
|---|---|---|
| `20261205T193520Z` (9e5792c) | Called `request_user_input_async`, then `clock.sleep` for 60 s four times, then ended its turn. | "never reported blocked (last done)" |
| `20261205T224227Z` (22f92db, the committed baseline) | Called `request_user_input_async`, which answered `{"accepted":true}` at once, then `clock.sleep` for 60 s five times. Still sleeping when the case's 300 s wait ended. | "never reported blocked (last working)" |

- `request_user_input_async` posts the question as an ordinary reply and returns at once. The turn never stops for the owner, so Codex has nothing to report as `blocked`.
- The blocking tool, `request_user_input`, is refused outside Plan mode. The binary carries the message "request_user_input is unavailable in" a mode, and the session's settings show `collaboration_mode: default`.
- The full preset (`--dangerously-bypass-approvals-and-sandbox`) gives `approval_policy: never`, so no approval prompt can block it either.

So in this profile the Codex member has no way to block, whatever the prompt says. This matches every earlier record: `docs/qualification/codex.md` has the same `not_run` for case 5 and for case 7 in both roles.

**omp already passes this exact subcase in real gate runs.** The omp member runs all of case 7 in every real run, because QA-089 (`multiline`) needs it. Its `pending-restart` row:

| Run | omp model | `pending-restart` |
|---|---|---|
| `20261205T211212Z` (9e5792c) | openai-codex/gpt-6-luna | pass |
| `20261205T224227Z` (22f92db, the baseline) | openai-codex/gpt-6-luna | pass |
| `20261205T193520Z` (9e5792c) | openai/gpt-6-astra | not_run. That model could not answer at all on this login: `suffix` and `multiline` failed in the same run. This was #322. |

Both passes hold the full proof: queued `blocked` before the kill, queued after the restart, a new keeper, nothing typed while blocked, counts `[1, 1]`, both copies delivered, one note before and after.

Judged in memory with the changed row, `qa.judge_live` gives **pass** for QA-059 on both of those evidence folders. On the baseline run the gate would have had no gating `not_run`.

omp also takes messages between turns (`deliver = "idle"`), as Codex does. So the row still checks, on a between-turns member, that a blocked recipient's copy is queued as `blocked`.

## Rejected

- **Another prompt for Codex.** Nothing to reword: there is no blocking tool and no approval in that mode.
- **Launch the QA Codex member so it can block** (Plan mode, the `default_mode_request_user_input` feature named in the binary, or approvals turned back on). Factory never launches a member that way, so the row would test a team nobody runs. I could not check that Codex then reports `blocked`, since that needs a real run, and a feature name read out of a binary can change with any Codex update.
- **Claude Code as the row's member.** It blocks too (`pending-restart` passed at 709f1a3 and a65a1fe). But it adds six case 7 trials to every real run, where omp's already run. It has no pass on the current gate code and harness build, where omp has two. And Claude Code takes messages mid-turn, so the between-turns path would drop out of the row.
- **Both omp and Claude Code.** A row with two harnesses is `not_run` when either is.
- **Reclassify the row as observed or unexercised.** Not needed: a real blocked member is available.
- **A general guard in `qa.problems`**, with a list of harnesses that never block (my first proposal). architect-2 advised against it and the operator dropped it: it would write a lasting claim about Codex and pi into the checklist check, across other rows, roles and future harness versions, on the strength of one profile.
- **Skip Codex's blocked trials in `live.py`.** Qualification should keep trying, so a Codex that learns to block is noticed. Out of scope here.

## Changes

### 1. `tests/qa.toml`

QA-059: change two lines.

```toml
source = "the plan: loses nothing; #327"
harnesses = ["omp"]
```

Add directly after it:

```toml
[[check]]
id = "QA-092"
rule = "QA-059 is judged from the omp member's saved row: its pass with the full proof is the verdict, and a member that did not report blocked leaves the row not_run."
source = "#327"
by = "unit"
test = "QaGateTests.test_the_blocked_restart_row_is_judged_from_the_omp_member"
```

QA-092 is the next unused ID on `cb1faf8`. If another ticket merges first and takes it, use the next one.

### 2. `docs/qualification/codex.md`

In the "Open rows" bullet, after "which all three need.", add:

> The cause, read from the member's own session on codex-cli 0.174.0 (#327): in this profile its Default mode offers only `request_user_input_async`, which returns at once, and the full preset asks for no approval. The QA gate's blocked-member row (QA-059) therefore uses omp.

The line is above the "generated, do not edit" marker, in the hand-written part.

## Tests

In `QaGateTests` (`tests/test_factory.py`), directly above `test_new_live_rows_are_judged_from_their_saved_proofs`:

**New: `test_the_blocked_restart_row_is_judged_from_the_omp_member`** (QA-092).

- Load the real row: `next(check for check in qa.load() if check["id"] == "QA-059")`.
- It is a gating live row on a real omp member: `(by, case, subcase, role, harnesses) == ("live", 7, "pending-restart", "member", ["omp"])`, and it has no `observed` key.
- Judge it with `qa.judge_live(row, folder)` against a temporary folder whose `live/member-<harness>.json` files hold one saved row each (`{"rows": [{case, subcase, role, harness, status, proof, reason}]}`):

| Saved rows | Verdict |
|---|---|
| omp: pass with the full proof. Codex: `not_run`, "never reported blocked" | `pass`, no reason |
| omp: `not_run`, "the lead-dev never reported blocked (last idle)". Codex: a pass | `not_run`, reason "omp: the lead-dev never reported blocked (last idle)" |
| No omp file. Codex: a pass | `not_run`, reason "omp: no saved row" |
| omp: fail, with the proof's `counts` `[2, 1]` (an action done twice) | `fail` |

- Lift the `restart` proof dict out of `test_new_live_rows_are_judged_from_their_saved_proofs` into a class constant `PENDING_RESTART` and use it in both tests.

Red first: with the row as it is on master the test fails at its first assertion, since the row names `["codex"]`.

I applied this to a scratch export of `cb1faf8`. The new test fails before the row change and passes after it. `QaGateTests` runs 51 tests, and the only failure is `test_result_names_candidate_checks_and_runner`, which needs a Git checkout and fails on any export. `qa.py list` prints both rows.

## Steps

1. Add the test. Run `python3 tests/test_factory.py QaGateTests.test_the_blocked_restart_row_is_judged_from_the_omp_member`: it must fail.
2. Change 1. Run `python3 tests/test_factory.py QaGateTests`, then `python3 tests/qa.py run --fake`: QA-092 passes and QA-059 is `not_run` ("real mode only").
3. Change 2.
4. The full unit suite, fake and `FACTORY_TEST_HC=real`.

## What changes in a real run

- The member-codex profile no longer runs case 7: no other gating row needs it. That is six trials less, and with them the 300 s wait for a blocked state that never came.
- The member-omp profile is unchanged. It already runs case 7.
- QA-059's result file line reads `member-omp.json: case 7 pending-restart omp`.

## Risks and gaps

- **QA-059 now depends on omp's model.** It needs a model that answers and uses its question tool: two of two with `openai-codex/gpt-6-luna`. `AGENTS.md` already tells the owner to set `FACTORY_QA_MODEL_OMP`, and QA-091 turns a model that cannot answer into `not_run` with that hint. QA-089 has the same dependency.
- **The finding is about one profile.** Codex did not report `blocked` on codex-cli 0.174.0 in the full preset. Nothing in the code now says it never can.
- **Not verified here:** a real run on the built head. The operator runs it after the three tickets merge. Saved runs cannot be re-judged with `qa.py judge` once `qa.toml` changes; the in-memory judgement above stands in for that.
- **Outside this ticket, filed by pm for the backlog:** a full-preset Codex member that wants an answer from the owner is not seen as `blocked`. The keeper sends no blocked note, and the member's turn sleeps or ends. While it sleeps, messages to it wait as `queued (busy)`.
