# Bring-up starts no new work (#295)

Owner's decision (2026-12-04, option B), and the owner's scope: the wording change, one cheap unit check, no replay scenario and no real-agent run. The owner checks the behaviour in qa3.

Base: master `246132b`. Branch: `peter/295-bringup`.

## Decision

When the owner says only "bring the team up", or types a bare `/factory2` or `up`, the operator:

- starts the team and reconciles;
- resumes work that was already assigned and in progress;
- starts no other tracker item;
- summarizes the open items and waits for the owner's word on new work.

In every case, not only on bring-up, it never assigns work that the tracker or `FACTORY.md` reserves for the owner.

## The change

Three files change, and nothing else: `skill/SKILL.md`, `skill/references/cmd_continue.md` and `tests/qa.toml`, plus one new test in `tests/test_factory.py`. No line of `skill/scripts/factory.py` changes.

### 1. `skill/SKILL.md`, the paragraph that starts "Bare `/factory2` starts setup" (line 45)

Add these two sentences at the end of that paragraph, on the same line, after "Reconcile unfinished work even if everyone is running.":

> When the owner asks only to bring the team up (bare `/factory2` and `up` included), resume work that was already assigned and in progress, summarize the open items, and start no other item until the owner says so, even when a `ready work` note arrives. Never assign work that the tracker or `FACTORY.md` reserves for the owner.

Nothing else in `SKILL.md` changes.

### 2. `skill/references/cmd_continue.md`, step 4 of "Reconcile before assigning" (line 27)

Replace the step's last sentence, "Verify the task still needs assignment before sending it.", with:

> Before sending a member its task again, check that the task is still unfinished. When the owner asked only to bring the team up, start no new tracker item, and in every case assign no work reserved for the owner: see the [bring-up rule in SKILL.md](../SKILL.md#commands).

The limit is tied to the request and to new tracker items. When the owner assigns a new item with the bring-up, or has already told the operator to work the board, this step does not stop a new assignment. It never stops a message that reconciles or resumes existing work, such as asking for a missing report or for evidence. The ban on owner-reserved work is stated here without a condition, as it is in `SKILL.md`.

The rest of step 4, the heading and its anchor stay. `SKILL.md` links to `#reconcile-before-assigning`.

### 3. The unit check, in `SkillTextTests` (`tests/test_factory.py`)

```python
    def test_bring_up_alone_starts_no_new_work(self):
        """#295: a request only to bring the team up resumes work in progress and starts nothing else, and work
        reserved for the owner is never assigned. The recovery steps no longer read as "hand out open work"."""
        skill = (factory.SKILL / "SKILL.md").read_text()
        commands = skill.split("## Commands", 1)[1].split("\n## ", 1)[0]
        for text in ("asks only to bring the team up", "already assigned and in progress",
                     "start no other item until the owner says so", "even when a `ready work` note arrives",
                     "Never assign work that the tracker or `FACTORY.md` reserves for the owner."):
            self.assertIn(text, commands)
        recover = (factory.SKILL / "references" / "cmd_continue.md").read_text()
        steps = recover.split("## Reconcile before assigning", 1)[1].split("\n## ", 1)[0]
        self.assertNotIn("still needs assignment", steps)
        self.assertIn("check that the task is still unfinished", steps)
        self.assertIn("When the owner asked only to bring the team up, start no new tracker item", steps)
        self.assertIn("in every case assign no work reserved for the owner", steps)
        self.assertIn("(../SKILL.md#commands)", steps)
```

Each paragraph in these two files is one line, so every phrase above is on one line. Keep it so.

### 4. The QA row, in `tests/qa.toml`, right after QA-075

```toml
[[check]]
id = "QA-083"
rule = "The skill tells the operator that a request only to bring the team up starts no new item, and that owner-reserved work is never assigned."
source = "#295"
by = "unit"
test = "SkillTextTests.test_bring_up_alone_starts_no_new_work"
```

QA-083 is unused: the highest ID is QA-082, and the dropped ones are QA-014, QA-027 and QA-038. It follows QA-075, which pins skill text the same way.

**What the row decides, and what it does not.** It is a unit row, and it gates. It decides that the words are in the skill. It does not decide that an operator obeys them: that is an agent's choice, and the owner checks it in qa3.

## Rejected

- **A replay scenario with a reserved task in its seed.** The owner ruled it out for this ticket. It would also need a sixth team bring-up in every real run.
- **Putting task T back into the shared seed `TODO.md`.** `bring_up` is shared by four scenarios. In real-1 the assigned task stopped `stale-review` at "team up and briefed", and QA-034, QA-035 and QA-043 were `not_run`. That is why #292 took the section out.
- **An `unexercised` row instead of the unit row.** The owner allows one or the other. The unit row guards the two sentences against a later clean-up; an `unexercised` row guards nothing.
- **Changing `leading.md`.** Out of scope ("no other skill changes"). See the first risk.

## Steps

1. Create `peter/295-bringup` from `246132b` and cherry-pick this plan.
2. Add the test from section 3. Run `python3 tests/test_factory.py SkillTextTests`: the new test fails on the first phrase.
3. Make the two text changes from sections 1 and 2. The new test passes.
4. Add the row from section 4.
5. Run `python3 tests/test_factory.py`, `FACTORY_TEST_HC=real python3 tests/test_factory.py` and `python3 tests/qa.py run --fake`. The fake gate passes with one more row than at the base (37 at `c17f5f0`, as @reviewer reported for #202).
6. `git diff --stat 246132b` names only this plan, `skill/SKILL.md`, `skill/references/cmd_continue.md`, `tests/qa.toml` and `tests/test_factory.py`.

## Risks and open points

- **`ready work` notes.** `leading.md` says of a `ready work` note: "Read the current tracker and take its next ready item if you can assign it." After a bare bring-up the team is quiet, so with a ready check set, that note arrives within minutes. Without the clause "even when a `ready work` note arrives", the two texts disagree and the note wins in practice. The clause settles it inside `SKILL.md`, in six words. Owner: @operator, to strike the clause if the owner means a ready check to count as their word.
- **After compaction.** `SKILL.md` tells a compacted operator to reread the active command's reference. The new limit in `cmd_continue.md` names its condition, a request that asked for nothing but the bring-up, as the rule in `SKILL.md` does. An operator the owner already told to work the board keeps working it.
- **Other texts that describe working through ready items** are unchanged and still true once the owner has given the word: `leading.md` "Autonomous operation", `skill/templates/FACTORY.md` step 7 ("Takes the next ready item without asking."), `README.md` line 11 and `docs/getting-started.md` line 89. None of them says what a bare bring-up does.
- **Not verified here:** that an operator follows the new sentences. No test in this change can show it.
