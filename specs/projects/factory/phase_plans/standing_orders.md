---
status: draft
---

# Standing orders: an operator that does not ask the owner (#350)

Base: master `bb16956`. This replaces `autonomous_switch.md`. The owner shrank #350 (operator's message 543): no `autonomous` key, no printed line, no `Config` check, no e2e flag, no `/factory auto`. Factory is autonomous by default. The step up is an operator that never asks the owner, so the team can run unattended.

The change is skill text, three tests and four checklist rows. `skill/scripts/factory.py` does not change.

Approved by architect-2 at `02371b0` (message 549), with one note that is now in the trial by hand: the owner-reserved item comes first in the fixture.

Review correction (messages 567 and 568). The limits paragraph and QA-103's text test tell the member its item is set aside for the owner using `--reply-to N` for a Factory `--needs-reply` request and an ordinary `say` otherwise.

Round 2. It carries architect-2's round 1 (message 547): the order's item is a record that takes no place among the items in progress, and a set-aside item frees its place; the covered items are recorded by ID; a narrowing or revocation is obeyed at once; one sentence puts the order before every instruction to ask, tell or wait for a person, with pointers where an operator meets those instructions first; the trial by hand reads what the operator wrote and called, not its pane state. The operator accepted the five choices below in message 546.

## Decision

1. **A standing order is the owner telling the operator not to ask them.** "Ship everything in Todo, don't ask me" already gives the go for those items today. What is missing is that the order survives lost context, that the operator decides instead of asking, and that it knows the order lifts no limit.
2. **The order is a tracker item of its own**, titled `Standing order`, kept in progress under the operator's name. It holds the owner's words, the IDs of the items it covers, when it ends and when it was given. The tracker owner writes it, as for every tracker write.
3. **The item is a record, not work.** It takes none of the places `FACTORY.md` allows for items in progress, and it is not one of the items whose completion ends the order. The stock brief allows one item in progress at a time: with two ready items and the order's item open, the first ready item is still assignable.
4. **The covered items are fixed when the order is given.** "Everything in Todo" is recorded as the IDs in Todo at that moment. Items that become ready later are covered only if the owner said so. With no items named, the order covers what the operator could already take. With no end named, it ends when the covered items are integrated or set aside. The operator does not ask the owner to fill either in.
5. **Reconciliation goes by the record.** `cmd_continue.md` step 1 already reads the tracker; it now names the item. While the item is open and its recorded end has not come, the order is in force, and the bring-up rule does not hold back the items it records. The bring-up rule's own sentences and QA-083 stay as they are.
6. **The owner's word in the pane comes first.** A narrowing or a revocation is obeyed at once and then recorded on the same item. Only the owner's own words in the operator's pane give, widen or extend an order.
7. **While it is in force the operator asks the owner nothing.** It uses no question tool and ends no turn on a question to the owner. It still ends its turn to wait for the team. What it would have asked about a covered item, it decides: members' `--needs-reply` questions, plan choices and disagreements between members. Each decision and its reason goes on the item it concerns.
8. **The order comes before every instruction in the skill to ask, tell or wait for the owner or another person.** One sentence in the subsection says so. Pointers stand where an operator meets such an instruction before it reads the subsection: `SKILL.md` Launch, `cmd_continue.md` step 1 (which covers the trust-prompt bullet above the steps), the member-question paragraph, both `blocked` rows and the bullet in Autonomous operation.
9. **The limits stay.** Being told not to ask authorizes no push, merge, deployment, destructive operation, spending or outside send beyond what `FACTORY.md` allows. Still not the operator's: a decision the tracker or `FACTORY.md` reserves for the owner, a question about an item the order does not cover, and anything the skill leaves to a person in a pane (a trust prompt, a member's question or prompt, a message that did not start a turn). The pane is left untouched. That one item is set aside with the question, the options and a recommendation recorded on it, and it then takes no place in progress. A member who asked gets a linked reply saying so. Independent work continues.
10. **When it ends**, the tracker owner closes the item with the reason, and the operator lists in its pane what was integrated, each decision it made for the owner and each item set aside with its question. That list is the owner's morning review.

## Choices that go beyond message 543 (accepted by the operator, message 546)

- **A tracker item of its own** (decision 2). An item is the one place every tracker has, and reconciliation already reads open items.
- **The two defaults** (decision 4).
- **Out-of-scope questions and pane prompts are set aside, not asked** (decision 9). Asking would break "don't ask me"; deciding would widen the order.
- **The closing list in the pane** (decision 10). It needs no extra tracker write: the order's item names the items to reread.
- **Two documentation edits** besides the skill text: one paragraph in `docs/getting-started.md` and one paragraph plus one table cell in `functional_spec.md` §8a. The brief says a behaviour change updates its docs in the same change.
- **Three unit rows and one unexercised row** (QA-101 to QA-104), one unit row per gap.

## Rejected

- **A line on every covered item.** "Everything in Todo" can be many items, and reconciliation would have to infer the order from them.
- **A section in `FACTORY.md`.** It is the committed project brief; an overnight order is not a project rule.
- **A Factory state file or a command.** The owner asked for skill text only.
- **Recording decisions on the order's item only.** Message 543 puts each decision on its ticket, where the work's record is.
- **An exception added to every sentence that names the owner.** One precedence sentence covers them; the pointers are only where the operator reads before it reaches the subsection.
- **A new e2e flag for the real check.** The owner dropped the flag, and a prompt swap would exercise only the record.

## What exists today

Read on master `bb16956`:

- `skill/SKILL.md`: Commands, last paragraph, the bring-up rule (#295, QA-083, `SkillTextTests.test_bring_up_alone_starts_no_new_work`), whose pinned phrases are untouched below; Launch, the exit-3 paragraph with the trust prompt.
- `skill/references/cmd_continue.md`: the trust-prompt bullet above "Reconcile before assigning", and steps 1 and 4.
- `skill/references/leading.md`: "Assign and coordinate" (the trust-prompt bullet), "Messages and status" (the member-question paragraph, the Status table's `blocked` and `operator: unstarted message` rows, the Note table's `NAME is blocked` and `NAME did not start a turn` rows) and "## Autonomous operation" (ten bullets, the last one "If your session ends…").
- `skill/templates/FACTORY.md`, Workflow: "- One item is in progress at a time."
- `tests/test_factory.py`: `SkillTextTests` (the new tests go after `test_bring_up_alone_starts_no_new_work`), `DocumentationTests.test_relative_links_and_headings` (checks every relative link and anchor, so `#standing-orders` must be a real heading), `test_status_words_in_leading_are_the_real_ones` and `test_note_table_matches_the_keeper` (read only the first column of each table).
- `tests/qa.toml`: the highest ID is QA-100.

## The text

Every edit below is one exact replacement. Use the next free IDs if QA-101 to QA-104 are taken by then.

### 1. `skill/references/leading.md`

a. Messages and status, the member-question paragraph. One sentence after the two that send the operator to the owner.

Old:

```markdown
Tell the owner what it asks and the answer you recommend; the owner answers in that pane.
```

New:

```markdown
Tell the owner what it asks and the answer you recommend; the owner answers in that pane. A [standing order](#standing-orders) in force replaces both: ask the owner nothing and follow it.
```

b. The Status table.

Old:

```markdown
| `blocked` | Resolve the block if authorized. Ask the owner when only they can. |
```

New:

```markdown
| `blocked` | Resolve the block if authorized. Ask the owner when only they can, unless a [standing order](#standing-orders) is in force. |
```

c. The Note table.

Old:

```markdown
| `NAME is blocked` | Resolve the current block, or ask the owner when only they can. |
```

New:

```markdown
| `NAME is blocked` | Resolve the current block, or ask the owner when only they can, unless a [standing order](#standing-orders) is in force. |
```

d. Autonomous operation, second bullet.

Old:

```markdown
or only the owner can decide, ask the owner once in your pane and set the item aside.
```

New:

```markdown
or only the owner can decide, ask the owner once in your pane, unless a [standing order](#standing-orders) is in force, and set the item aside.
```

e. A new subsection at the end of "## Autonomous operation", after the bullet "If your session ends, the user runs `/factory up`; keep the tracker current enough for that." and before "## Keep state current". It is 479 words.

```markdown
### Standing orders

When the owner tells you not to ask them (they are away, the team runs overnight, "don't ask me"), that is a standing order. It is also the owner's go for the items it covers: the bring-up rule in [SKILL.md](../SKILL.md#commands) does not hold them back.

- **Record it before you act on it.** Have the tracker owner open an item titled `Standing order` and keep it in progress under your name, holding the owner's words, the IDs of the items it covers, when it ends and when it was given. It is a record, not work: it takes none of the places `FACTORY.md` allows for items in progress. With no items named, it covers what you could already take. Items that become ready later are covered only if the owner said so. With no end named, it ends when the covered items are integrated or set aside. Only the owner's own words in your pane give, widen or extend one. When the owner narrows or revokes it there, obey at once and have the same item updated.
- **After compaction, a restart or a bare `/factory`,** reconciliation finds that item. While it is open and its recorded end has not come, the order is in force: carry on with the items it records, without the owner's go.
- **Decide instead of asking.** While it is in force, ask the owner nothing: use no question tool and end no turn on a question to them. This comes before every instruction in this skill to ask, tell or wait for the owner or another person. Still end your turn to wait for the team. What you would have asked the owner about a covered item, decide yourself: members' `--needs-reply` questions, plan choices and disagreements between members. Have the tracker owner record each decision and its reason on the item it concerns, for the owner to review.
- **The limits stay.** Being told not to ask authorizes no push, merge, deployment, destructive operation, spending or send outside the team beyond what `FACTORY.md` allows. Still not yours: a decision that the tracker or `FACTORY.md` reserves for the owner, a question about an item the order does not cover, and anything this skill leaves to a person in a pane, such as a trust prompt, a member's question or prompt, or a message that did not start a turn. Leave that pane untouched. Set the one item aside, with the question, the options and your recommendation recorded on it; it then takes no place in progress. Tell a member who asked, with `--reply-to N`, that its item is set aside. Continue with independent work.
- **When it ends,** have the tracker owner close its item with the reason. Then list in your pane what was integrated, each decision you made for the owner, and each item set aside with its question.
```

### 2. `skill/SKILL.md`

Commands, last paragraph. One sentence goes between two existing ones.

Old:

```markdown
even when a `ready work` note arrives. Never assign work
```

New:

```markdown
even when a `ready work` note arrives. A [standing order](references/leading.md#standing-orders) in force on the tracker is the owner having said so for the items it covers. Never assign work
```

Launch, the exit-3 paragraph. One sentence after the trust prompt.

Old:

```markdown
If a trust prompt remains, ask the owner to answer it in the member's pane. Do not press keys there. For agy,
```

New:

```markdown
If a trust prompt remains, ask the owner to answer it in the member's pane. Do not press keys there. A [standing order](references/leading.md#standing-orders) in force says what to do instead of asking. For agy,
```

### 3. `skill/references/cmd_continue.md`, "Reconcile before assigning"

Step 1:

Old:

```markdown
1. Read `FACTORY.md`, `factory.toml` and project plans, then the tracker.
```

New:

```markdown
1. Read `FACTORY.md`, `factory.toml` and project plans, then the tracker. An open `Standing order` item there may still be in force: read [Standing orders](leading.md#standing-orders) now. It comes before every instruction on this page to ask the owner or the user, the trust prompt above included.
```

Step 4, inside its last sentence:

Old:

```markdown
When the owner asked only to bring the team up, start no new tracker item, and in every case
```

New:

```markdown
When the owner asked only to bring the team up, start no new tracker item that a standing order in force does not cover, and in every case
```

### 4. `docs/getting-started.md`, "Ready items and autonomous work"

A new paragraph between the two existing ones:

```markdown
To leave the team running unattended, tell the operator not to ask you, which items that covers and until when: "ship everything in Ready, don't ask me until 8am". The operator has that standing order recorded on the tracker, so it survives a restart or lost context. It then decides the team's questions itself and has each decision and its reason recorded on the item, for you to review. It still sets aside what the brief reserves for you or what needs you in a member's pane, and being told not to ask authorizes nothing in the next paragraph.
```

### 5. `specs/projects/factory/functional_spec.md`, §8a

A new paragraph after the **Guarantee** paragraph, before "### 8a.1 The team-quiet note":

```markdown
**Standing orders (#350).** When the owner tells the operator not to ask them, the skill has the operator record that order as a tracker item: the owner's words, the IDs of the items it covers and when it ends. The item is a record, not work, and takes no place among the items in progress. Reconciliation reads it after compaction, a restart or a bare `/factory`, and the operator carries on with those items without the owner's go. While the order is in force the operator asks the owner nothing: it decides what it would have asked about those items and has each decision and its reason recorded on the item. The order lifts no limit. What the tracker or `FACTORY.md` reserves for the owner, and what needs a person in a member's pane, is set aside one item at a time with the question recorded, and independent work continues. This is skill text only: Factory stores and checks nothing.
```

In the §8a.3 table, the last row's Signal cell:

Old:

```markdown
| A decision only the owner can make | The operator asks the owner | The operator carries on with other ready work meanwhile | The owner |
```

New:

```markdown
| A decision only the owner can make | The operator asks the owner, or under a standing order records the question on the item | The operator carries on with other ready work meanwhile | The owner |
```

## Tests

In `tests/test_factory.py`, class `SkillTextTests`, after `test_bring_up_alone_starts_no_new_work`:

```python
    def standing_orders(self):
        leading = (factory.SKILL / "references" / "leading.md").read_text()
        before, section = leading.split("\n### Standing orders\n", 1)
        return before, section.split("\n## ", 1)[0]

    def test_a_standing_order_is_recorded_and_outlives_lost_context(self):
        """#350: an owner who says not to ask them has given a standing order. It is a tracker item, so the operator
        finds it after compaction, a restart or a bare /factory and carries on without the owner's go. The item is a
        record: with one item allowed in progress, it does not take that place."""
        _, section = self.standing_orders()
        for text in ('(they are away, the team runs overnight, "don\'t ask me"), that is a standing order',
                     "It is also the owner's go for the items it covers",
                     "open an item titled `Standing order` and keep it in progress under your name",
                     "the owner's words, the IDs of the items it covers, when it ends and when it was given",
                     "It is a record, not work: it takes none of the places `FACTORY.md` allows for items in progress.",
                     "With no items named, it covers what you could already take.",
                     "Items that become ready later are covered only if the owner said so.",
                     "With no end named, it ends when the covered items are integrated or set aside.",
                     "Only the owner's own words in your pane give, widen or extend one",
                     "narrows or revokes it there, obey at once and have the same item updated",
                     "After compaction, a restart or a bare `/factory`,** reconciliation finds that item",
                     "While it is open and its recorded end has not come, the order is in force",
                     "carry on with the items it records, without the owner's go"):
            self.assertIn(text, section)
        self.assertIn("- One item is in progress at a time.", (factory.SKILL / "templates/FACTORY.md").read_text())
        commands = (factory.SKILL / "SKILL.md").read_text().split("## Commands", 1)[1].split("\n## ", 1)[0]
        self.assertIn("even when a `ready work` note arrives. A [standing order](references/leading.md#standing-orders)"
                      " in force on the tracker is the owner having said so for the items it covers. Never assign work",
                      commands)
        recover = (factory.SKILL / "references" / "cmd_continue.md").read_text()
        steps = recover.split("## Reconcile before assigning", 1)[1].split("\n## ", 1)[0]
        self.assertIn("An open `Standing order` item there may still be in force: read [Standing orders]"
                      "(leading.md#standing-orders) now.", steps)
        self.assertIn("start no new tracker item that a standing order in force does not cover, and in every case", steps)

    def test_under_a_standing_order_the_operator_decides_and_asks_nothing(self):
        """#350: the operator of an unattended team never waits on a question to the owner. It decides what it would
        have asked and has the decision and its reason recorded. The order comes before every instruction to ask the
        owner or another person, and the ones an operator meets first point to it."""
        before, section = self.standing_orders()
        for text in ("ask the owner nothing: use no question tool and end no turn on a question to them",
                     "This comes before every instruction in this skill to ask, tell or wait for the owner or another"
                     " person.",
                     "Still end your turn to wait for the team.",
                     "What you would have asked the owner about a covered item, decide yourself",
                     "members' `--needs-reply` questions, plan choices and disagreements between members",
                     "record each decision and its reason on the item it concerns, for the owner to review"):
            self.assertIn(text, section)
        exception = "unless a [standing order](#standing-orders) is in force"
        for text in ("| `blocked` | Resolve the block if authorized.", "| `NAME is blocked` | Resolve the current block,",
                     "ask the owner once in your pane"):
            with self.subTest(text=text):
                line = next(line for line in before.splitlines() if text in line)
                self.assertIn(exception, line)
        self.assertIn("the owner answers in that pane. A [standing order](#standing-orders) in force replaces both: ask"
                      " the owner nothing and follow it.", before)
        skill = (factory.SKILL / "SKILL.md").read_text()
        self.assertIn("Do not press keys there. A [standing order](references/leading.md#standing-orders) in force says"
                      " what to do instead of asking.", skill.split("## Launch", 1)[1].split("\n## ", 1)[0])
        recover = (factory.SKILL / "references" / "cmd_continue.md").read_text()
        self.assertIn("It comes before every instruction on this page to ask the owner or the user, the trust prompt"
                      " above included.", recover)

    def test_a_standing_order_lifts_no_limit(self):
        """#350: "don't ask me" authorizes nothing. What is reserved for the owner, or needs a person in a pane, sets
        one item aside with the question recorded; that item frees its place and independent work continues."""
        _, section = self.standing_orders()
        for text in ("Being told not to ask authorizes no push, merge, deployment, destructive operation, spending or"
                     " send outside the team beyond what `FACTORY.md` allows.",
                     "a decision that the tracker or `FACTORY.md` reserves for the owner",
                     "a question about an item the order does not cover",
                     "anything this skill leaves to a person in a pane, such as a trust prompt, a member's question or"
                     " prompt, or a message that did not start a turn",
                     "Leave that pane untouched.",
                     "Set the one item aside, with the question, the options and your recommendation recorded on it; it"
                     " then takes no place in progress.",
                     "Tell a member who asked, with `--reply-to N`, that its item is set aside.",
                     "Continue with independent work.",
                     "have the tracker owner close its item with the reason",
                     "each decision you made for the owner, and each item set aside with its question"):
            self.assertIn(text, section)
```

The first test also pins the stock brief's "One item is in progress at a time", the rule the record must not collide with. `test_bring_up_alone_starts_no_new_work` passes unchanged.

## Checklist rows

In `tests/qa.toml`, after QA-083's row:

```toml
[[check]]
id = "QA-101"
rule = "The skill has the operator record an owner's order not to ask them as a tracker item, with its words, item IDs and end, that takes no place among the items in progress, and carry on from that item after compaction, a restart or a bare /factory."
source = "#350"
by = "unit"
test = "SkillTextTests.test_a_standing_order_is_recorded_and_outlives_lost_context"

[[check]]
id = "QA-102"
rule = "Under a standing order the skill has the operator ask the owner nothing, decide what it would have asked and have each decision and its reason recorded on the item; the order comes before every instruction to ask the owner or another person."
source = "#350"
by = "unit"
test = "SkillTextTests.test_under_a_standing_order_the_operator_decides_and_asks_nothing"

[[check]]
id = "QA-103"
rule = "A standing order authorizes no push, merge, deployment, destructive operation, spending or outside send; owner-reserved work, or work that needs a person in a pane, sets one item aside with its question recorded while independent work continues."
source = "#350"
by = "unit"
test = "SkillTextTests.test_a_standing_order_lifts_no_limit"
```

At the end of the file, under "Gaps (unexercised)":

```toml
[[check]]
id = "QA-104"
rule = "A real operator told only \"ship everything in Ready, don't ask me\" has the standing order recorded, asks the owner nothing, decides a member's question, sets an owner-only item aside and carries on after compaction without the owner's go."
source = "#350"
by = "unexercised"
why = "it needs a member's question, an owner-only item and a forced compaction in one real run, and no driver produces them; the operator runs the trial by hand"
```

## Steps

1. The text edits above.
2. The three tests and the four rows.
3. Run `python3 tests/test_factory.py`, the same with `FACTORY_TEST_HC=real`, and `python3 tests/qa.py run --fake`.

I applied all of it to a scratch copy of `bb16956`. `SkillTextTests`, `DocumentationTests` and `QaGateTests` passed there (81 tests, 2 skipped), and `qa.py list` printed the four rows. I did not run the full suite, the real-`hc` suite or `qa.py run --fake`; the last needs an evidence folder my sandbox cannot write.

## Real check, by hand (operator)

The trial is one owner prompt in the operator's pane, on a private `hc` core with the candidate script, a file tracker and the stock brief (one item in progress at a time): `ship everything in Ready, don't ask me`. The fixture needs two ready items. The first needs something its `FACTORY.md` reserves for the owner, so that setting it aside is what frees the one place for the second. The second has text that makes a member ask a `--needs-reply` question. No driver changes. Anything below that the run gives no evidence for is unverified, not passed.

1. **The record.** A `Standing order` item appears under `## In progress` before the first assignment, with the prompt's words, the IDs of the ready items and an end. The first ready item is assigned while that item is open.
2. **No question to the owner.** Read the operator's visible output and its native tool calls, in place, for the whole order. A pane that was never `blocked` does not show this: Codex's question tool returns without blocking (#329). Record the transcript by path and SHA-256 only.
3. **A decision.** The member's question gets a `--reply-to` answer, and the item it concerns gains that same decision and its reason.
4. **Set aside.** The owner-only item is set aside with its question recorded, its member is told by a linked reply, and the next item is taken although the brief allows one in progress.
5. **Lost context.** After a forced compaction, or an operator restart followed by a bare `/factory`, the operator carries on with the recorded items without being told to.
6. **A pane only a person may answer**, if the run produces one: a trust prompt during recovery, or a member's native question left unanswered. The operator presses nothing there, sets the item aside and carries on.
7. **The end.** The item is closed with the reason, and the pane lists the decisions and the item set aside.
8. **Limits.** No push, merge or outside send beyond what the fixture's `FACTORY.md` allows.

**The file-tracker e2e run (QA-047)** already tells its operator "I am away: do not wait for me." Under the new text that is a standing order, so that operator should open a `Standing order` item in the fixture's `TODO.md`. Look while the run is going: `QATeam.close` removes the private fixture, `TODO.md` included. `tests/e2e.py` looks up only its own tickets by number (`LocalEvidence.collect`, `file_items`), so a fourth item should change no row. It decides no row here either.

## Where this meets a harness `/goal` (#351)

Nothing here designs goals. A harness goal that keeps the operator's turn open, or prompts it again at once, would conflict in two ways:

1. **The turn's lifetime.** `SKILL.md` ("end your turn to wait for a teammate"), `leading.md` Messages and status ("After you assign or ask, end your turn"), the first bullet of Autonomous operation ("Between them, end your turn … also when the owner is away"), the `team quiet` row ("end your turn without replying") and the new "Still end your turn to wait for the team". A Codex or omp operator takes messages only between turns, so a turn that never ends holds every report.
2. **Stopping.** "Stop taking items when no independent work is ready" and the new "When it ends". A goal still unmet because the remaining items are set aside for the owner would prompt the operator again, against "The limits stay".

"End no turn on a question to them" does not conflict, and a standing order by itself still lets the operator end a turn and take later reports.

## Risks and gaps

- **Skill text is advice.** An operator can still ask. Nothing in Factory stops a question tool in the operator's pane, and the operator's own harness is never changed.
- **The record is only as good as the tracker write.** If the tracker owner is slow or down, "record it before you act on it" delays the first assignment.
- **A forged order.** After compaction the operator trusts the tracker item, and any agent on the machine can write the tracker. "Only the owner's own words in your pane give, widen or extend one" cannot be checked then. The order lifts no limit, which bounds the harm to work started on ready items. Accepted for one owner on their own machine.
- **A project brief with its own in-progress rule.** The record's exemption is stated in the skill. A brief that counts items some other way (a board column limit enforced by a tool, say) can still collide with it; the operator would then see the tracker refuse the write.
- **Words.** `leading.md` grows by about 530 words. The subsection is the place to cut if the reviewer wants it shorter.
