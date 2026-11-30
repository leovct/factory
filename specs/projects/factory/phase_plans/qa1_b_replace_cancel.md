---
status: draft
---

# QA1 workstream B · Replace, drop and cancel (#243, #244)

Base: master `802ab3a`. Built by lead-dev-2 on `peter/243-replace-cancel`, followed by lead-dev; planned by architect, reviewed by architect-2. **B rebases on workstream A** (`qa1_pane_delivery.md`: #241, #242, #238, #245) once A merges, and builds on three things A provides:

- `pane_message(msg, recipient, lead=()) -> str`: one message as it is typed, with B's optional lines under the header.
- `eligible_messages(name, box, ready) -> (ordered_messages, [(message, drop_reason), ...])`: a recipient's candidates and the copies to drop.
- `Log.claim_many(box, recipient, ids, term)`: under one lock, refresh, check every selected ID is committed and still `queued` for the recipient, then write the `sending` records.

Where this plan names `head_of` or `Keeper._claim`, read A's replacements. Evidence and background: #240, #243, #244. Line numbers are for `skill/scripts/factory.py` at `802ab3a`. Text Factory generates for agents uses bare names, as A's §2 decides; command output keeps `@name` as today.

## 1. Decision

Four operator-visible additions, all recorded so that a keeper restart changes nothing:

| Command | Who | Effect |
|---|---|---|
| `say NAME... --replaces N [--replaces M]` | N's sender, or the operator | The new message replaces message N for the recipients both went to. A copy of N still waiting is never delivered. A copy that arrived (or may have) stays, and the new message starts with `This replaces message N.` |
| `drop N [N...] [--for NAME]` | N's sender, or the operator | Drops the copies of N that are still waiting. Nothing else in any queue changes |
| `cancel NAME [TEXT \| --file PATH]` and `down [NAME...] --cancel` | the operator | Stops the member's turn (or the member), marks it **held**, and tells it to report and wait. While held, the member gets only briefs and the cancel notice; every other message to it waits as `queued (held)` and none is dropped |
| `release NAME... [--drop-queued]` | the operator | Ends the hold. The waiting messages are delivered in order, or with `--drop-queued` each is listed and dropped |

State lives where its facts already live. **Replacement is a fact of the log**: the new message's record names what it replaces, and everything else is derived from committed records. **The hold is a fact of the team**: `held` in `team.json`, which shares the log's lock.

Each rule is enforced at the point where a copy becomes `sending`, under the log lock: the claim refuses a replaced copy and a held recipient's ordinary message. A sender's command only records intent and reports what it sees; it never types and never says a copy was stopped unless the log proves it.

Decided by the operator (2026-11-30): `drop` and `release` are in; while a member is held the operator's own messages wait too; a plain `down` of a held member keeps its queue; the live checks are cases 11 and 12 of functional spec §10. Condition on the second: `status` shows each held member with its waiting count, and the keeper tells the operator about a held member that sits idle with messages waiting.

## 2. Rejected alternatives

- **`say --replaces` drops the old copies itself.** Then two writers enforce one rule, and a say that dies between its two writes leaves the old copy deliverable. The keeper has to apply the derived rule anyway (a copy that was `sending` can come back to `queued` after an `hc` refusal), so it is the only one that does.
- **A new log record type for replace, hold and release.** Readers reject records they do not know (message_log.md, "Replay is strict"). An extra key on `msg` is accepted by older readers, and `team.json` tolerates extra keys.
- **Deriving the hold from the log** (cancel notice seen, no release yet). Release has no message to carry it, and a hold set by `down --cancel` has no notice.
- **Ending the hold when the member reports.** #244 asks that the operator decide each waiting message after reading the report.
- **Accepting `say` to a held member that is stopped.** A stopped member takes no messages today (`nothing sent: @x is not running`), and the sender learns that at once. The hold decides what a member receives; it does not make a stopped member a mailbox.
- **Pressing the stop key on a `blocked` or idle member.** On a dialog it answers for the owner; on an idle input it may touch a draft. `cancel` presses it only when it reads the member as `working`.
- **Replacing by topic or label.** #243 says to start with exact numbers.

## 3. Replace (#243)

### 3.1 Log format

A `msg` record may carry `"replaces": [219]`: a non-empty list of distinct positive integers; `_record_problem` (line 635) checks that shape. A number that is not an earlier committed message is ignored on replay, never damage: a stale reference must not make a log unreadable.

```python
class Log:
    def add(self, sender, to, text, kind="say", file=None, meta=None, replaces=None, guard=None)
        # guard: (box, check). Under the lock, before anything is written: self._refresh(box), then
        # problem = check(box); a problem raises ValueError and nothing is touched.
class Box:
    def replaced_by(self, ident: int, to: str) -> int | None   # the newest committed message that replaces this copy
```

`replaced_by` is filled when a message with `replaces` commits: for each N it names and each recipient `r` in both N's `to` and its own, `(N, r)` is replaced by the new id. A partial box (`Box.for_message`) ignores it.

### 3.2 The rule and where it is enforced

A copy `(N, r)` with `replaced_by(N, r)` set is never moved to `sending`.

1. **The claim.** `claim_many`'s check of the selected IDs, on the box it refreshed under the lock, also requires `box.replaced_by(id, recipient) is None`; one failing ID means nothing is claimed and the keeper selects again next tick. If any `sending` record is still written outside `claim_many`, `Log._out_locked` (line 1302) refuses it the same way. A claim and a replacing `say` therefore cannot interleave: either the claim is recorded first (the copy was in flight when the replacement was stored) or it is refused.
2. **The selection.** `eligible_messages` puts every pending copy for the recipient that is `queued` and replaced into its drop list, with the reason `replaced by message <id>`, and never among the candidates. This also catches a copy that returns from `sending` to `queued` after a refusal.

Briefs and notes cannot be replaced (`say` refuses), so the rule never meets them.

### 3.3 The line the recipient sees

When the keeper builds message B for recipient `r`, it passes `lead=replace_lead(msg, r, box)` to `pane_message`:

```python
def replace_lead(msg, to, box) -> list[str]
    # [] unless msg has "replaces". Take the numbers N whose message went to `to` and whose outcome for `to` is
    # "delivered" or "unconfirmed". None: []. One: ["This replaces message 219."].
    # Several: ["This replaces messages 211, 219 and 220."] (ascending).
```

The line says nothing about whether the old copy was stopped. A recipient whose copy was dropped while waiting, or who never was a recipient of N, gets no line. Per-recipient order and the single in-flight slot mean N's outcome for `r` is final before B is built for `r`.

### 3.4 `say --replaces`

`sy.add_argument("--replaces", type=int, action="append", metavar="N")` (line 4836); repeated numbers are stored once.

```python
def replace_problem(box, numbers, sender, operator, recipients) -> str | None
```

| Condition | Reason |
|---|---|
| N is not a committed message | `message N does not exist` |
| its `kind` is not `say` | `message N is a brief; only a message sent with say can be replaced` (or `is a Factory note; …`) |
| the caller is neither its sender nor the operator | `message N was sent by @x; only @x or @<operator> can replace it` |
| no recipient of N is among the new message's recipients | `message N did not go to @a, @b` |

`cmd_say` reads one box after the recipients are resolved and passes `guard=(box, check)` to `Log.add`, so the numbers are judged on the log as it is when the message is stored. Any problem is `nothing sent: <reason>`, exit 2, and one bad number stores nothing.

After the usual outcome lines, read the log once more and print one line for each N and each recipient `r` of N. Exit codes do not change. If that read fails, print `message B is stored; what it replaced could not be read: <error>`.

| N's outcome for `r` | Line |
|---|---|
| `r` is not a recipient of the new message | `message N for @r: unchanged (<outcome>); @r does not get message B` |
| `queued`, or `dropped` with why `replaced by message B` | `message N for @r: was still waiting; it will not be delivered` |
| `sending` | `message N for @r: is being delivered and was not stopped; if it arrives, message B says it replaces it` |
| `delivered` | `message N for @r: already delivered; message B tells @r it replaces it` |
| `unconfirmed` | `message N for @r: delivery unconfirmed, it may have arrived; message B tells @r it replaces it` |
| `dropped` for another reason | `message N for @r: was already dropped (<why>)` |

"It will not be delivered" is true from the moment B is committed, because of §3.2 rule 1 and §3.6; the keeper writes the `dropped` record on its next loop.

### 3.5 `inbox`

A owns the row header. B adds, after the outcome word: the reason of a `dropped` copy (`dropped (replaced by message 223)`); `replaced by message 223, not delivered` in place of `queued (…)` for a waiting copy the keeper has not swept yet; and `; replaces 219` on a row whose message replaces one that went to this recipient.

### 3.6 Only with a keeper that knows the rule

A keeper started before this change knows nothing of `replaces` or `held`, and it keeps serving for up to 30 s after a new `factory.py` is installed: `ensure_keeper` (line 2600) returns any healthy keeper whatever its version, and the keeper compares versions itself every 30 s (`_check_version`, line 2057), then drains and replaces itself. In that interval it would claim a replaced copy, or deliver to a held member. (Found by architect-2 on `abde3ca`; this plan's first text wrongly said `ensure_keeper` replaces a keeper of another version.)

```python
def require_current_keeper(cfg, state, hc, view) -> None
    # ensure_keeper, then: no keeper because the team is stopped (None) is fine, the next one starts from this
    # script. Otherwise the keeper's beat must name this terminal and this script's VERSION (read_beat).
    # If not, or if ensure_keeper raises: Problem("the keeper still runs Factory <its version>, or could not be
    # checked (<error>)", "it replaces itself within about 30 s; run this command again then").
```

`say` with `--replaces` calls it **before** `Log.add`: a refusal is `nothing sent: …`, exit 2, nothing stored. `cancel` and `down --cancel` call it before `set_held`: exit 2, nothing changed. A plain `say`, `drop` and `release` do not need it: they rely on nothing an older keeper lacks (`drop` writes `dropped` itself, and a final outcome is honoured by every version; `release` only removes a hold).

## 4. Drop

`factory.py drop N [N...] [--for NAME]`, run from the operator's pane or the sender's. The first three reasons of §3.4 apply (with "dropped" for "replaced"); with `--for`, also `message N did not go to @NAME`.

```python
def drop_queued(self, box, names, why="stopped by down", ids=None, guard=None, keep_held=False) -> list[tuple[int, str]]
    # LOCK_EX, one section. Drops every copy still queued to one of names; with ids, only copies of those messages.
    # guard as in add. keep_held: names in team.json's "held", read from the directory descriptor of this lock,
    # are skipped. Returns the (id, recipient) pairs it dropped.
```

(Line 1331; it returns a count today, and `_down` prints from the list instead.) `drop` calls it with the recipients of the named messages (or `[NAME]`), the numbers, the guard and why `dropped by @<caller>`, then prints one line per named copy from the refreshed box: `message N for @r: dropped`, or why nothing was done (`already delivered`, `being delivered: not stopped`, `delivery unconfirmed`, `already dropped (<why>)`). Exit 0 when every named copy is now dropped, 1 otherwise. A managed message file is left for `up`'s leftover report, as after `down`.

## 5. Cancel (#244)

### 5.1 State

`team.json` gains `"held": {"reviewer": "2026-11-30T14:00:00Z"}`: member name to the UTC time its hold began. `_validate_team` (line 1526) requires an object of non-empty strings to UTC strings when present.

```python
def set_held(state, names, on: bool) -> dict
    # LOCK_EX, like mark_stopped (line 1591): read team.json, add names with the time now (a name already held
    # keeps its time) or remove them, write it; returns the new mapping.
```

A message **passes a hold** when its `kind` is `brief`, or it is the cancel notice: `kind == "say"` with `meta == {"what": "cancel"}`. (`meta` on a `say` is new; message_log.md says "notes only" today.)

### 5.2 Keeper

- `Keeper._read_team` loads `team.json` each tick; `held = self.team.get("held", {})`.
- `decide(name, msg, view, box, cfg, now, op_null_since, still_true=True, held=False)` gains one row, first in the member branch:

  | # | Recipient | Condition | Action |
  |---|---|---|---|
  | M0 | member | `held` and `msg` does not pass a hold | `("queue", "held")` |

  It comes before M1, so a held member that is stopped keeps its ordinary messages. A cancel notice to a stopped member still falls to M1 and is dropped: `up`'s brief carries the instruction instead.
- **Selection.** `eligible_messages(name, box, ready, held=False)`: for a held member only messages that pass a hold are candidates. The keeper records every other copy whose outcome is `queued` as `queued`, why `held`, once. A copy that is `sending` keeps that outcome until its result settles it.
- **The claim is fenced.** `claim_many` reads `held` from `team.json` through the directory descriptor of its own lock (as `settle_refusal` reads `stopped`, line 1612; no public `Log` or team call inside the lock) and claims nothing when the recipient is held and a selected message does not pass the hold. A tick that read `team.json` before a `cancel` cannot type ordinary work after it. **An unknown hold is a hold:** when `team.json` is missing or unreadable inside that lock, the claim claims nothing, and the stop drop below drops nothing; the keeper already withholds dispatch for a team whose `team.json` it cannot read.
- **So is the stop drop.** M1's drop of a stopped member's queue goes through `drop_queued(box, [name], why="stopped by down", keep_held=True)`, not per-copy records, so a tick with a stale view cannot destroy a queue that `down --cancel` just held.
- `settle_refusal` (line 1612): when the claimed terminal is in `stopped` and the recipient is in `held`, the copy goes back to `queued`, why `held`, not `dropped`.
- `quiet_now` (line 1847) takes `held` and passes `held=name in held` to `decide`; `_true_in` passes it on. Without it a held head would decide `send` and the team would never count as quiet.
- `QUEUE_REASONS` (line 572) gains `"held"`. Only a keeper of this version writes it, and a hold is set only once such a keeper serves (§3.6), so no older reader of the log remains when the reason first appears.
- **The held note.** `Keeper._held_notes(view)`, called beside `_member_notes`: for each held member whose terminal is live and `idle` or `done`, with at least one waiting ordinary copy, and with no committed note whose `meta` is `{"what": "held", "about": name, "since": <the hold's time>}`: once that has been true for `cfg.quiet_grace` seconds on this keeper's clock, add a note to the operator with that `meta`:

  ```text
  <name> is held after a cancel and idle, with K messages waiting (#a, #b). Read its report, then discard the ones you do not want with <drop N...> and run <release name>.
  ```

  One note per hold. It does not depend on the whole team being quiet. `quiet_text` (line 1883) also names each held member and its count.

### 5.3 `cancel NAME [TEXT | --file PATH]`

One member per call: positional `name`, optional positional `reason`, `--file`. Run from the operator's pane (as `_down` checks, line 4477); holds `lifecycle_lock`. Refuse with exit 2 and change nothing when the name is not a member, or has no live terminal or is `gone` (`@x is not running; to hold its queue run <down x --cancel>`), or when `require_current_keeper` refuses (§3.6). The reason is read as `_say_payload` reads a message.

1. `set_held(state, [name], True, guard=...)`. The guard records, from the box refreshed under that lock, the ordinary copies to the member that are `sending`: those were claimed before the hold. From here nothing ordinary is claimed for it.
2. (The keeper is running and current: §3.6 checked it before step 1.)
3. Read the member's terminal now with `hc.get`, not from the view taken before the hold, and read the box. The state and turn T of this read decide step 4. If the state is `working`, note the IDs `delivered` to this terminal at turn T.
4. Only if the state is `working`: `hc.interrupt(term, 5)`, then read the terminal again. **The turn ended** when `hc` did not report `still_working` or `unknown`, the state is no longer `working` and `turn > T`. `hc` returns `stopped` for an idle terminal too (measured on 0.1.20), so its word alone is not used.
5. `log.add(operator, [name], cancel_text(...), kind="say", meta={"what": "cancel"})`, then `wait_outcomes`.

```python
class Hc:
    def interrupt(self, term: str, timeout: float = 5) -> dict
        # terminal.interrupt {terminal, timeout}: {"key", "outcome"}; outcome "stopped", "exited", "still_working"
        # or "unknown"; error kind "finished" for an ended terminal. Called only from the cancel command, whose Hc
        # deadline (30 s) is above the watch; never from the keeper (deadline 10 s).
```

Output:

| Fact | Line |
|---|---|
| the turn ended (step 4) | `@x: its turn ended (stopped by cancel, or it finished as cancel pressed the stop key)` |
| `exited`, or error `finished` | `@x: its harness exited; run <up x>` |
| anything else after a press | `@x: could not confirm its turn ended (<hc's outcome or the error>)` |
| was `blocked` | `@x: is blocked on a dialog; Factory pressed nothing. Answer or dismiss it in its pane` |
| was not working | `@x: was not working` |
| the notice is stored | `cancel notice: message N <outcome word>`, with the hint `say` prints for `busy` or `blocked` |
| the notice was certainly not sent: `Log.add` raised `NotStored` or `LogDamage`, or its outcome is `dropped` | `@x is held, but the cancel notice was not sent (<why>). Run <cancel x> again to send it` |
| the notice may have been sent: `Log.add` raised the "storage outcome unknown" `OSError`, or its outcome is `unconfirmed` | `@x is held. Cancel notice N may have reached it (<what is known>). Before sending anything more, check <inbox --for x> and its pane, or wait for its report` (with no number when none is known). No resend is suggested |
| IDs delivered in the stopped turn | `reached @x during that turn, it may still act on them: #a, #b` |
| copies in flight | `being delivered when the hold began, they may still arrive: #c` |
| always | `held: K messages waiting for @x (#…); nothing was dropped` |
| always | `Factory undid nothing. Check <worktree or checkout> and for commands still running.` |
| always | `when @x has reported: <drop N...> for the ones to discard, then <release x>` |

Exit 0 when the turn ended or the member was not working, and the notice is `delivered`, `queued` or still `sending`; 1 otherwise. `cancel` on a member that is already held is allowed: the hold keeps its time, the key is pressed only if the member is working, and a new notice is sent.

`cancel_text(operator, reason, earlier_ids)`, exactly:

```text
Your current task is cancelled. Stop it now and do not continue it.
<reason, when given>
Do not undo anything. Do not act on messages you received before this one<: #a, #b> unless <operator> repeats them.
Send <operator> a report with the say command in your standing instructions: what you changed (files, commits, pushes), what is unfinished, and any command you left running. Then wait for new instructions.
```

### 5.4 `down [NAME...] --cancel`, `up`, `brief --send`

- `down --cancel` (parser at line 4819): `require_current_keeper` (§3.6), then `set_held` for the selected names before any stop. `_down` (line 4515) calls `drop_queued(..., keep_held=True)`, with or without `--cancel` on this call: **a hold always keeps the queue.** For a held member the line is `stopped @x (was working); K queued messages held (<release x> or <drop N...>)`.
- `say` to a stopped member is refused as today, held or not.
- `closings(operator)` (line 4016) returns two more texts:

  ```text
  cancelled:        Your earlier task was cancelled: do not continue it. Send <operator> a report for this launch with the say command in your standing instructions: what you changed (files, commits, pushes), what is unfinished, and any command still running. Then wait for new instructions. A reply in your own pane does not reach <operator>.
  cancelled_fresh:  You are starting in a new session and know nothing of the work so far. The task this member was doing was cancelled: do not start it. Look at your worktree (its status, its recent commits) and send <operator> a report with the say command in your standing instructions: what you find changed or unfinished. Then wait for new instructions.
  ```

- `_up` and a `team.json` it cannot use: `update_team(state, reset=True, …)` reads the file again under its write lock and rebuilds it only when, there, the file is missing or its content is not a valid `team.json` (it does not parse, or fails `_validate_team`). A read error on a file that exists (an `OSError` other than not-found) proves no damage: nothing is written, and `up` stops with `team.json could not be read (<error>); it was left as it is and no member was started. Run <up> again`, exit 3 (as when the keeper cannot start: the operator's label is already set by then). So no failed read, however often it repeats, drops a hold. The rebuild warning below is printed from that locked decision. **A hold does not survive the real loss of `team.json`** (malformed, or missing from a state directory whose log already has messages): `up` rebuilds it and resumes as usual. That is damage to Factory's own state, outside the merge bar; the operator accepted it on 2026-11-30 as the one exception, and functional spec §9.6 says so. In both cases, whenever the log has messages, `up` prints: `warning: team.json was <missing|unreadable> and was rebuilt; Factory cannot tell whether @a, @b were held after a cancel. Check <status> and <inbox --for NAME> for each before assigning work`, naming every member of `factory.toml`. No member is held automatically.
- `_up` (line 4368): for a member in `held`, `closing = cancelled if sess["resume"] else cancelled_fresh`; this covers `--fresh` and a resume that failed and fell back to a fresh start. Other members keep the existing choice. After the briefs, `up` prints for each held member it started: `@x is held after a cancel: K messages waiting. Read its report, then <release x>.`
- `_brief_send_locked` (line 4744): for a held member with no confirmed brief, the closing is `cancelled`, not the `ready` text.

### 5.5 `release NAME... [--drop-queued]`

Operator's pane; `lifecycle_lock`. Refuse with exit 2 and change nothing when a name is not held (`@x is not held`), or, without the flag, when a held member is stopped (`view.state(name) == "not started"`): `@x is stopped; released now, its K waiting messages would be dropped. Run <up x> first, or <release x --drop-queued>`.

- Without the flag: `set_held(..., False)`, `ensure_keeper`, print `released @x: K messages will be delivered in order (#…)`, or `nothing was waiting`.
- With `--drop-queued`, in this order:
  1. Read the box and take the member's waiting ordinary copies, by ID.
  2. Print and flush one line per ID: `message N from @s at <time>: <first line, at most 80 characters>`. If this output fails, stop: nothing is dropped and the hold stays.
  3. `drop_queued(box, [name], why="dropped by @<operator>", ids=<those IDs>)`. If it raises, the hold stays; print the error and the IDs the refreshed box shows as dropped.
  4. Print `dropped: #a, #b` from the pairs it returned, and `not dropped: #c (<its outcome now>)` for any listed ID that was no longer waiting.
  5. Decide the release under one lock. `set_held(state, names, on, guard=None)` takes the same kind of guard as `Log.add`: with the log lock held it refreshes a box and calls the check, and a problem leaves `team.json` unwritten. For a stopped member the check fails when any ordinary copy for it is `queued` or `sending` (a copy still in flight can be refused later and come back). For a running member: `set_held(..., False)` and `released @x`; a message that arrived after step 1 was not listed, is not dropped, and is delivered now. For a stopped member whose check failed (a late arrival, a claim that was refused and came back, or one still in flight): the hold stays, and the line is `@x stays held: K more messages are waiting (#…). Run <release x --drop-queued> again, or <up x>`. Otherwise `set_held(..., False)` and `released @x`.

### 5.6 Other output

- `outcome_lines` (line 2942): for `queued` with why `held`: `@x: queued (held): @x's work was cancelled; @<operator> decides when it gets messages (<release x>)`.
- `cmd_status` (line 4577), after the pending line: for each held member, `held: @x since <time>, K waiting; release with: <release x>`.
- The keeper's pane lines need no change: they print the outcome and reason they record.

## 6. Files

| File | Change |
|---|---|
| `skill/scripts/factory.py` | Everything in §§3–5; parsers for `drop`, `cancel`, `release`, `say --replaces`, `down --cancel` |
| `tests/fake_hc.py` | `terminal.interrupt`: `stopped` with the turn raised for a working terminal; `stopped` with no turn change for an idle one; scripted `still_working`, `unknown` and `exited`; error `finished` for an ended one |
| `tests/test_factory.py` | §7's tests |
| `tests/live.py` | §8's live cases |
| `specs/projects/factory/functional_spec.md` | §5.2: the four commands and `say --replaces`. §8.5: reason `held`; `dropped` also by replace, `drop` and `release --drop-queued`. New §8.8 "Replacing and dropping a message". New §9.6 "Cancelled work" (old §9.6 becomes §9.7). §10: cases 11 and 12 |
| `components/message_log.md` | `replaces` on `msg`; `meta` on a cancel notice; `held`; the diagram's new `dropped` causes; `replaced_by`; `add`'s and `drop_queued`'s new arguments; the writers table (`drop`, `release`); `inbox` output |
| `components/keeper.md` | §1 `held`; §3 row M0, the selection and the fenced claim and stop drop; §4 the held refusal; §5 the held note; §6 the quiet note's held line |
| `components/hc_client.md` | `interrupt`, with the measured facts of §5.3 |
| `components/launch_layout.md` | `down --cancel`, the two closings, `team.json`'s `held` |
| `skill/SKILL.md`, `skill/references/leading.md` | When to use `--replaces`, `drop`, `cancel`, `release`; that `down` alone still drops a queue and `cancel` never does. Keep leading.md line 41 (an Esc the owner pressed by hand: read the inbox), and add that `cancel` lists those messages itself (#233, for a cancel) |
| `skill/templates/member-prompt.md` | A correction is sent with `--replaces N`; what `This replaces message N.` means; what to do on a cancel notice; `queued (held)` needs no action |
| `docs/` guides | The commands, wherever `down` and `say` are described |

## 7. Build order and tests

Two pull requests: steps 1–3 close #243, steps 4–6 close #244. Every test below uses the fake `hc`.

1. **Log and box.** `replaces`, `replaced_by`, the guard, the refused claim.
   - `test_replaces_shape_rejected` (empty list, non-integers); `test_replaces_unknown_or_later_number_ignored_on_replay`
   - `test_replaced_by_only_for_shared_recipients`
   - `test_claim_refused_for_replaced_copy`; `test_claim_before_replace_stays_in_flight`
   - `test_add_guard_runs_on_the_refreshed_log` (a message appended between the caller's read and `add` is seen by the check; a failing check writes nothing)
2. **Keeper and `say`.** The selection's drop, `replace_lead`, the refusals and report lines, `inbox`.
   - `test_replace_waiting_copy_never_delivered` (A queued behind a busy recipient, B replaces it: only B is typed; A ends `dropped (replaced by message B)`)
   - `test_replace_delivered_copy_gets_lead_line`; `test_replace_unconfirmed_copy_gets_lead_line_and_no_stopped_claim`
   - `test_replace_one_of_two_recipients_leaves_the_other`
   - `test_replace_in_flight_then_refused_is_dropped_not_requeued`
   - `test_replace_several_numbers_one_lead_line`; `test_repeated_number_stored_once`
   - `test_replace_refused_for_other_sender`, `..._for_brief_and_note`, `..._unknown_id`, `..._no_shared_recipient`; `test_one_bad_number_stores_nothing`; `test_operator_may_replace_any_say`
   - `test_replace_survives_keeper_restart` (restart between the replacing `say` and the next tick)
   - `test_replace_refused_while_an_older_keeper_serves` (a healthy keeper whose beat names another version: nothing is stored, the old copy is delivered as before); `test_replace_accepted_once_the_new_keeper_serves`; `test_replace_accepted_on_a_stopped_team`; `test_replace_refused_when_the_keeper_cannot_be_checked`
   - `test_replace_inside_a_batch` (a between-turns recipient with A, B replacing A, and C waiting gets B and C in one turn, never A)
   - `test_say_replaces_lines` (one case per row of §3.4, and the failed read); `test_inbox_shows_replaced_and_replaces`
3. **`drop`.** `test_drop_one_waiting_copy_keeps_the_rest`; `test_drop_reports_delivered_and_in_flight_as_not_dropped`; `test_drop_for_one_recipient`; `test_drop_refused_for_other_sender`.
4. **Hold.** `team.json`, `set_held`, M0, selection, the two fences, `settle_refusal`, `quiet_now`, the held note, the output lines.
   - `test_decide_M0` and `test_decide_row_order` extended; `test_held_member_gets_brief_and_cancel_notice_only`
   - `test_held_queue_marked_once`; `test_sending_copy_is_not_marked_held`; `test_held_survives_keeper_restart`; `test_held_stopped_member_keeps_queue` (M0 before M1)
   - `test_claim_after_hold_with_stale_view_claims_nothing` and `test_claim_before_hold_is_in_flight` (both lock orders, the second with a delayed worker)
   - `test_claim_and_stop_drop_do_nothing_while_team_json_is_missing_or_unreadable`; `test_up_with_one_failed_team_read_keeps_the_hold`; `test_up_stops_when_team_json_exists_but_every_read_fails` (three reads raise `EAGAIN`: nothing rebuilt, the queue untouched, and the next `up` keeps the hold); `test_up_that_rebuilds_a_malformed_or_missing_team_json_warns_and_names_the_members`; `test_first_up_with_no_log_prints_no_such_warning`
   - `test_stop_drop_with_stale_view_keeps_held_queue` (the keeper read `team.json` before `down --cancel` and the view after)
   - `test_in_flight_refusal_after_down_cancel_is_held_not_dropped`
   - `test_team_counts_as_quiet_with_only_held_messages_waiting`
   - `test_held_note_once_per_hold_while_another_member_works`; `test_no_held_note_before_grace_or_with_nothing_waiting`; `test_held_note_not_repeated_after_keeper_restart`; `test_new_hold_gets_a_new_note`
   - `test_say_to_held_member_reports_held`; `test_status_lists_held_with_count`; `test_quiet_note_names_held_members`
5. **`cancel`, `down --cancel`, `up`, `release`.**
   - `test_cancel_working_member_ends_turn_holds_and_notifies`
   - `test_cancel_unconfirmed_says_so_and_exits_1` (`still_working`, `unknown`, `HcDown`, and `stopped` with no turn change)
   - `test_cancel_blocked_member_presses_nothing`; `test_cancel_idle_member_presses_nothing`
   - `test_cancel_between_turns_notice_waits_busy_when_turn_did_not_end`
   - `test_cancel_lists_messages_delivered_in_the_stopped_turn_and_in_flight`; `test_cancel_lists_a_copy_that_was_sending_at_the_hold_and_delivered_before_the_read`; `test_cancel_presses_nothing_when_the_member_went_idle_before_the_hold`
   - `test_cancel_notice_not_stored_keeps_hold_and_says_resend`; `test_cancel_notice_uncertain_append_or_lost_reply_keeps_id_and_suggests_no_resend`; `test_cancel_again_resends_notice_without_a_second_press_when_idle`
   - `test_cancel_and_down_cancel_refused_while_an_older_keeper_serves` (nothing held, nothing pressed, nobody stopped)
   - `test_cancel_refused_for_stopped_member`; `test_cancel_only_from_operator_pane`; `test_cancel_reason_inline_and_from_file`
   - `test_down_cancel_keeps_queue`; `test_plain_down_of_held_member_keeps_queue`; `test_plain_down_still_drops` (unchanged behaviour); `test_say_to_stopped_held_member_is_refused`
   - `test_up_after_down_cancel_sends_cancelled_closing`; `test_up_fresh_after_cancel_sends_cancelled_fresh_closing_and_stays_held`; `test_failed_resume_of_held_member_falls_back_to_cancelled_fresh`; `test_plain_resume_keeps_pickup_text`
   - `test_release_delivers_in_order`; `test_release_refused_when_not_held`; `test_release_of_stopped_member_refused_without_drop_queued`
   - `test_release_drop_queued_lists_before_the_first_drop` (the rows are flushed before the first `dropped` record is written; a failed print drops nothing)
   - `test_release_drop_queued_drops_exactly_the_listed` (a message appended between the list and the drop survives and is delivered); `test_release_drop_error_keeps_hold_and_reports_actual_drops`
   - `test_release_drop_queued_of_stopped_member_with_late_copy_stays_held`; `test_release_of_stopped_member_with_a_copy_in_flight_stays_held` (the refusal is settled between the last read and the release: the hold stays and the copy is not dropped)
   - `test_cancel_then_keeper_restart_then_down_up_stays_held`
6. **Specs and skill text**, with the existing `SkillTextTests` pattern: one test that SKILL.md, leading.md and member-prompt.md name each new command and the fixed lines (`This replaces message`, the cancel notice's first line).

## 8. Live checks (rodeo, private `hc` session, never an installed copy)

Two qualification cases in `tests/live.py`, run per harness with `qualify HARNESS --role member --case N`; the report pages gain the rows. (A's are cases 13 and 14.)

| Case | Subcase | Passes when |
|---|---|---|
| 11 | `replace-waiting` | With the member kept from taking messages (blocked, for a steering harness; in a long turn, for a between-turns one), A then B `--replaces A`: the member acts on B's token only; A is `dropped`; `say` printed the "was still waiting" line |
| 11 | `replace-delivered` | A acted on, then B `--replaces A`: the member's pane shows the lead line directly under message B's own header, and the member acts on B |
| 11 | `drop-one` | Three messages waiting, the middle one dropped: the member acts on the first and third, in order |
| 12 | `cancel-report` | During a long turn, `cancel`: the member sends a report through `say`, and the cancelled task's receipt gains nothing after the notice was delivered; a message sent meanwhile stays `queued (held)`; after `release` it is acted on once. This is judged whether or not the stop was confirmed |
| 12 | `cancel-stop` (measured) | Records, for this harness: whether the turn ended after the press, `hc`'s outcome, and the seconds from press to turn end. Never decides the case |
| 12 | `idle-esc` (measured) | Records what one stop key does to an idle member with an empty input and with a typed, unsent line |
| 12 | `cancel-resume` | During a long task, `down --cancel` then `up`: the member's first message after the brief is a report, and the task's receipt gains nothing after the resume; a waiting message is `queued (held)` until `release` |
| 12 | `plain-resume` | Control: `down` then `up` sends the unchanged pickup text |

A harness whose `cancel-stop` shows the turn did not end is listed on its qualification page as "`cancel` cannot stop its turn: the notice arrives when the turn ends". `cancel-resume` is `not_run` with the reason for a harness that cannot resume.

## 9. Risks and gaps

- **What a harness already holds cannot be recalled.** A message typed into a working Claude Code member is queued inside the harness and runs as its next turn after an interrupt (measured in #173). `cancel` lists those IDs for the operator and names them in the notice; the member may still start on one before it reads the notice. `cancel-report` on Claude Code records what happened.
- **The stop key can land on an idle input.** A member that ends its turn between `cancel`'s read and `hc`'s press gets the key while idle; `hc` cannot press it conditionally. `idle-esc` measures what that does per harness. A conditional interrupt is a request for #178.
- **"Its turn ended" does not say why.** A turn that finished by itself in that window looks the same; the line says so.
- **A stopped turn can leave a command running** (Codex says so in its `turn_aborted` text). Factory does not look for it; the operator is told to.
- **`cancel` holds the lifecycle lock for up to the 5 s watch.** Accepted: it is an operator command.
- **For up to about 30 s after Factory is updated, `say --replaces`, `cancel` and `down --cancel` refuse** and ask to be run again (§3.6). Accepted: it happens once per update.
- **A lost `team.json` loses the holds** (§5.4): accepted by the operator, warned about, recorded in spec §9.6. Holding every member after such a loss is in the backlog, not built.
- **A downgrade to a Factory that does not know `held`** would refuse the log. Not handled; v2 has no release yet.
