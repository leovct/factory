---
status: draft
---

# QA2 · Updates in full, and what a replacement dropped (#288, #289, #290, #291)

Base: master `671ffa4`. Branch `peter/288-deferred-delivery`. Built by lead-dev, followed by lead-dev-2; planned by architect; plan checked by reviewer. Direction approved by the owner on 2026-12-03: solve the four as simply as possible. Line numbers are for `skill/scripts/factory.py` at `671ffa4`.

## Decision

1. **An update is the operator's copy of a `--no-wake` message, while it can still ride.** One test, used everywhere a copy is still waiting: `is_update(msg, name, operator, box)` is true when the message has `no_wake`, `name == operator`, and the copy has not missed a ride (`(msg["id"], name) not in box.converted`, below). Every other copy is an ordinary message.
2. **An update is typed in full, never as a pointer.** It rides in the same paste as the next ordinary `say` to the operator, as a whole envelope with its own header, under #241's size budget. `delivered` again always means the text was typed. The index block and its receipt are deleted.
3. **What still waits is said plainly**: in the overflow line, the quiet note and `status`, each with a lookup by number.
4. **A message names what its chain of replacements dropped before the recipient saw it.**
5. **`inbox --id`** looks messages up by number, so no line asks anyone to guess a count.

Rejected: refusing `--no-wake` to a member (a refusal costs a resend and can lose the message); a maximum wait or a keyword warning (the owner's direction); letting the quiet note carry the updates (it would change the rule that a keeper note never brings other text with it); a separate log outcome for pointer-only delivery (after point 2 it cannot happen).

## Changes

**`say` (line 3996 on).** `--no-wake` keeps its refusals. The record carries `no_wake` only when a copy can be deferred at all: the operator is among the recipients and the text is at most `BATCH_BYTES`. Otherwise the flag is left off the record and the message is ordinary in every respect. Wait for outcomes (`SAY_WAIT`) for every recipient except the operator's update copy; with only the operator, return at once as today. Output:
- for the operator's copy: `@<operator>: stored as an update; it is typed with the next ordinary message to @<operator>`;
- once, when any other recipient was named: `--no-wake only defers the operator's copy: @a, @b get message N as an ordinary message`, followed by their ordinary outcome lines;
- when the text is longer than `BATCH_BYTES`: `--no-wake only defers a text of at most 8192 bytes: message N is sent as an ordinary message`, and the operator's copy is waited for and reported like any other.

**Keeper, `_deliver` and `_claim` (lines 2946, 3052).** Only for `name == operator`: `updates` are the eligible copies that are updates; for a member there are none, so a member's copy takes the ordinary path with no special case. Choose the ordinary messages exactly as today (one for a steering operator, the eligible prefix for a between-turns one). Riders are allowed only when that selection contains a `say` that is not an update; a keeper note alone carries none. Candidate riders: the updates older than the first ordinary message left unselected (all of them when none is left), so the operator's order by number is kept.

```python
def batch_prefix(messages, recipient, lead=lambda msg: (), riders=()) -> tuple[list, str]
    # -> (the messages to claim, in number order; the notice). The ordinary prefix is chosen as today. Then riders
    # are added oldest first while the whole paste, with the notice for everything then left out, fits BATCH_BYTES;
    # stop at the first that does not. No rider goes past the budget. The single-envelope exception stays for the
    # first ordinary message only (with it, no rider fits).
```

**An update that misses its ride becomes ordinary** (the operator's decision, 2026-12-03). The candidate riders that did not fit beside this paste have missed their ride. `_claim` keeps their numbers with the in-flight claim; when the paste's result is `delivered`, `_settle_result` writes them as `"missed": [N, …]` on the `delivered` record of the lowest-numbered ordinary message in that paste (one more optional field in `Log.OUT_FIELDS["delivered"]`, a list of distinct positive integers in `_record_problem`). `Box` derives `converted: set[(id, recipient)]` from that field on replay. So the conversion is tied to a confirmed ride, written in the same record, and survives a later `busy` or `sending` outcome, a keeper restart and a crash; a refused or unconfirmed paste converts nothing. From the next tick the copy is ordinary: it is chosen and typed by the normal queue, and the keeper's pane says `#N missed its ride with #A: now ordinary`. An update waits for at most one ordinary message it could not ride with.

The notice names what was left out, ordinary or update, and stays one bounded line: `3 more messages (#351 to #358) were waiting at this send. Before starting work, read them with <inbox --for NAME --id 351-358>. Use message IDs to avoid acting twice.` `claim_many` claims the selected list as it does now; every claimed copy is rendered with `pane_message` and gets the ordinary receipt.

**Deleted, with their tests:** `update_prefix` and the index text (line 2293); the `delivered (update listed; …)` wording (line 1700), so a delivered update reads plain `delivered`; `claim_many`'s update check (lines 1497 to 1500: a changed or dropped anchor already makes it claim nothing); the drop of a stopped member's updates (lines 2965 to 2968); `down`'s deferred-update lines (6134, 6163 to 6165, 6180 to 6188); `release`'s deferred line (5488 to 5492); the `no_wake` exclusions in `_held_waiting` (3022), `_unstarted_notes` (3146), `operator_unstarted` (6237), `outcome_lines` (3714) and `Box._outcome`'s delivery count (922); `inbox_count` (1704) once its callers use `--id`. **The quiet count needs no special case:** every delivery that is not a note counts. An update does not count while it waits, and each copy typed in full is activity: a member's copy, an oversized send, a converted copy, and a rider beside its ordinary message. `Box.last_to(waking_say=True)` drops its `no_wake` test: it is only asked about members. `Box.waking_pending` is only asked about the operator; it and `quiet_now`'s head (line 2410, which loops over every recipient) use `is_update` for the recipient at hand, so a member's copy of a `--no-wake` message counts as waiting work.

**What waits, said plainly.**
- `outcome_word` (line 1696): a queued update reads `queued (update: typed with the next ordinary message)`.
- `deferred_lines` (line 2139), operator only: `2 updates waiting for <operator> (#105 to #107, oldest 12m). Read them with <inbox --id 105-107>.` Used by `status` and at the end of the operator's `inbox`, as today.
- `quiet_text` (line 2430): when the operator has waiting updates, the first line ends `… nobody is working and nothing is waiting to be delivered except 2 updates for you (#105 to #107, oldest 12m). Read them with <inbox --id 105-107>.` Otherwise unchanged.

**`inbox --id` (lines 1661, 4083, 6554).** `--id N[,M][,A-B]`: the committed messages with those numbers, or in those ranges, that were addressed to the recipient, oldest first, in the usual row form; the count argument is ignored. A number that names no message for that recipient prints `message N: none for @NAME`. A malformed value is exit 2. `inbox_rows(log, name, count=10, *, ids=None, …)`.

**#291, `replace_lead` (line 2257).**

```python
def never_arrived(msg, to, box) -> list[int]
    # Walk msg["replaces"], then what each of those replaces, and so on, over messages that went to `to`.
    # Keep each whose outcome for `to` is "dropped" with a reason starting "replaced by message". Ascending.
```

`replace_lead` returns the existing line for copies that are `delivered` or `unconfirmed` (unchanged), then, when `never_arrived` is not empty: `Replaced before reaching you: #60, #62. Read them with <inbox --for NAME --id 60,62>.` With more than ten, name the ten newest and say how many earlier ones there are. A copy dropped for any other reason is not listed. The line is a lead line, so the size budget already counts it. No warning is added for the sender.

**Text.** `SKILL.md` line 43, `leading.md` line 38, `roles/pm.md` line 14, `member-prompt.md` line 22: `--no-wake` is for a member's routine update to the operator, which then arrives in full with the next ordinary message; to anyone else it is an ordinary message. Remove every mention of a listed number and a lookup for updates. Add to `leading.md` and `member-prompt.md`, where `--replaces` is taught: "Write a replacement so that it stands on its own: do not point the reader at a message it replaces." Specs in the same change: functional spec §8 (updates, `inbox`), `keeper.md` §§3, 6, `message_log.md` (outcome words, `inbox --id`), `cli_skill.md`.

## Build order and tests (fake `hc`)

1. **`inbox --id`.** `test_inbox_by_numbers_and_ranges`; `test_inbox_id_names_a_number_not_for_the_recipient`; `test_inbox_id_malformed_is_refused`.
2. **Per-copy updates.** `test_no_wake_to_a_member_is_delivered_as_an_ordinary_message` (an idle member is typed to at once; a busy between-turns member gets it at its turn's end); `test_no_wake_to_operator_and_member_defers_only_the_operator_copy`; `test_say_no_wake_lines` (operator only, member only, both); `test_no_wake_to_members_only_stores_no_flag`; `test_quiet_waits_for_a_member_copy_of_a_no_wake_message` (the team is not quiet while that copy can be sent, with and without an operator update beside it); `test_no_wake_text_over_the_budget_is_ordinary_for_the_operator` (8,193 bytes: typed alone, starts a turn, conversion line printed, no `no_wake` on the record). **Quiet and re-arm, one test each:** `test_mixed_message_member_delivery_rearms_quiet_while_the_operator_copy_waits`; `test_oversized_send_rearms_quiet`; `test_converted_copy_rearms_quiet_when_delivered`; `test_waiting_update_alone_does_not_rearm_quiet`.
3. **Whole-message delivery.** `test_update_rides_in_full_with_the_next_ordinary_say` (one paste, two headers, both `delivered` at one turn); `test_update_alone_is_never_typed_and_starts_no_turn`; `test_keeper_note_carries_no_update`; `test_update_newer_than_an_unselected_ordinary_message_waits` (steering operator, order by number kept); `test_update_that_does_not_fit_stays_queued_and_is_named_in_the_notice`; `test_update_that_misses_its_ride_becomes_ordinary` (an 8,000-byte update and a 1,000-byte report: the report is typed alone, its `delivered` record names the update as missed, and the update is typed by itself on the next tick); `test_oversized_ordinary_anchor_converts_every_waiting_update`; `test_missed_ride_survives_busy_restart_and_crash_after_the_receipt` (the copy stays ordinary after a `queued (busy)` record, after a keeper restart, and when the keeper dies right after the anchor's receipt); `test_refused_or_unconfirmed_paste_converts_nothing`; `test_notice_stays_one_line_for_a_long_backlog`; `test_anchor_dropped_before_the_claim_types_nothing`; `test_restart_between_store_and_ride`; `test_omp_operator_unstarted_notice_names_the_update_too`.
4. **What waits.** `test_quiet_note_counts_operator_updates`; `test_quiet_note_unchanged_without_updates`; `test_status_and_inbox_list_waiting_updates_by_number`.
5. **#291.** `test_never_arrived_follows_the_chain` (the qa2 case: 60←62←65 and 61←63←66←68, both lines as in the issue); `test_never_arrived_skips_delivered_unconfirmed_and_otherwise_dropped`; `test_both_lead_lines_together`; `test_more_than_ten_are_summarised`.
6. **Text and specs**, with one skill-text test for the new sentence and for the absence of "listed" and "lookup" wording.

Run the whole suite and `git diff --check`. Net code should go down.

## Live trial (lead-dev-2, rodeo on a private `hc` core, evidence outside `/tmp`)

1. A busy Codex member: A is queued, B replaces A, C (ordinary) refers to "message A". The member's turn shows B with `Replaced before reaching you: #A`, and `inbox --id A` prints A's text.
2. `--no-wake` to an idle member: typed at once, `say` prints the conversion line.
3. A member's update to the operator, then an ordinary report: the operator's turn count does not rise for the update alone; the report's paste carries the update in full; both read `delivered`.
4. `inbox --id` with a list and a range, as the operator and as a member.

## Risks

- A steering operator (Claude Code and others) now gets a paste with more than one envelope. Multi-line pastes are qualified there; several headers in one paste are qualified only for Codex and omp (case 14). Trial 3 covers Claude Code; the others are a gap until the next qualification run.
- **No compatibility with a log written before this change** (the operator's decision, 2026-12-03: v2 is not released). The new code reads every log by these rules. A team running an earlier build should be brought down and started fresh after upgrading; its old quiet counts may differ, and an update it delivered by number reads plain `delivered`.
