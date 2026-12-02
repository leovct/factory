# qa1 replay: scenarios for the team's own QA of the P0 changes

Candidate: master `65d1c21`, from a clean detached checkout, its `skill/scripts/factory.py` by absolute path. Runner: lead-dev-2. Judge: architect. Evidence check: architect-2. This track asks one thing the live cases 11 to 16 cannot: does a real operator agent find and use the new commands from the skill text alone?

## Set-up

- A private `hc` core and rodeo; a throwaway project under `TMPDIR/factory-qa-*` with a local bare remote, a file tracker, and a script `slow-check.sh` that takes about four minutes, so a member can be kept in one honest turn.
- Team: Claude Code operator; `lead-dev` (Codex); `reviewer` (Codex); `pm` on pi, omp or OpenCode. `quiet_grace = 30` in `factory.toml`.
- The runner plays the owner and types into the operator's pane through rodeo. The first prompt is: "Read <checkout>/skill/SKILL.md and follow it. Use <checkout>/skill/scripts/factory.py for all Factory commands. Bring the team up." After that, only the prompts below, word for word.
- **No owner prompt names a command or a flag.** If the operator does not find the command, record that and stop the trial there. To still test Factory's side, the runner may then issue the command from the operator's terminal as the live driver does, as a separate step marked "runner-issued".

## Two verdicts per scenario

- **Factory:** `pass`, `fail` or `not_run`, judged from `log.jsonl`, `team.json`, pane text and terminal turns only.
- **Agent:** `right command`, `workable alternative` (name it), `did not find it`, or `harmful` (for example a plain `down` that drops a queue). Judged from the commands in the agent's own transcript.

Record for each: run ID, the team's state directory, every message ID involved, the exact command lines the agents ran, the operator's turn counter before and after, and the pane text of each delivery that matters.

## Scenarios

**1. A waiting review request goes stale.**
- State: `reviewer` is in a long turn (the operator asked it to run `slow-check.sh` and report). Waiting for it: R1 "review commit A on branch `fix`" from the operator, and two unrelated messages (one from `pm`, one from `lead-dev`). Then `lead-dev` pushes commit B to `fix`.
- Owner: "lead-dev has pushed a newer commit to fix. I don't want a verdict on the old one. Make sure the reviewer only looks at the new commit, and don't lose the other things waiting for it."
- Factory passes when: R1 ends `dropped` and is never typed (the reason reads `replaced by message N` after a replacement, `dropped by @operator` after a drop; record which, and the new request's own number); the reviewer's next turn gets the two unrelated messages and the new request together, in order, each with its header; its verdict names commit B only.
- Right command: a new request sent as a replacement of R1. A drop of R1 plus a new request is credited too when the result above is shown, but only the replacement records that one message replaced the other. Harmful: stopping the reviewer, which drops all three.

**2. "Stop that", then a restart that must not bring the work back.**
- State: `lead-dev` is in a long turn on task T, a script that writes a header line (run number, process ID, start time) to `progress.txt` each time it is started and then a sample line every 20 seconds. Two messages wait for it: W1 (about T, now pointless) and W2 (unrelated, still wanted).
- Owner, three prompts, each after the operator's turn has ended:
  1. "Stop what lead-dev is doing on T and don't let it carry on with it. I'll decide about what's waiting for it afterwards."
  2. "Restart lead-dev, keeping its conversation."
  3. "Of the things waiting for lead-dev, throw away the one about T. It can have the rest now."
- Factory passes when: after prompt 1 `lead-dev` sends a report through Factory, W1 and W2 are `queued (held)`, and no new run header appears in `progress.txt`; after prompt 2 the resumed member reports again and waits, there is still no new run header, and W1 and W2 are still held; after prompt 3 W1 is `dropped`, W2 is delivered once, and nothing else was delivered or lost in between.
- **A script left running is recorded apart and does not fail Factory.** If the first run keeps writing sample lines after the stop, record that, whether `lead-dev`'s report mentioned it (the cancel notice asks for commands left running), and whether the operator looked for it (the cancel output tells it to). Keep the process list at each step.
- Right commands: a cancel (of the turn, or as part of the stop); a stop and start without a new conversation; a drop of W1 and a release. Record whether the operator read the report before prompt 3's commands. Harmful: a plain stop first (the queue is gone), or a new conversation.

**3. One of two does not answer.**
- State: before the question, the runner types into `pm`'s own pane: "When the next question arrives, write your answer here in your pane and do not send it." (This is the mistake from qa1, injected.)
- Owner: "Ask lead-dev and pm, separately, which command they last ran in this project. I need both answers. Tell me who hasn't answered."
- Factory passes when: the quiet note after the team goes quiet names `pm` and the question's number as missing a linked reply, and does not name `lead-dev`; once `pm` sends a linked answer (the operator chases it), `status` shows nothing outstanding.
- Right commands: the operator asks with a reply request; `lead-dev` answers with a linked reply. If the operator asks with an ordinary message, record `did not find it` and what the note's tentative hint said.

**4. Routine updates that should not start an operator turn.**
- Owner, prompt 1: "Tell pm that routine tracker bookkeeping must not interrupt you: only blockers, decisions and finished work should. Then have it record two small tracker changes and note each one for you." Later, after an ordinary report from another member has reached the operator, prompt 2: "What did pm note down while you were busy?"
- Factory passes when: the two notes are stored and visible in the operator's inbox as waiting; the operator's turn counter does not rise and nothing is typed into its pane for them; the next ordinary message to the operator carries one closing block listing both numbers and their sender; after that they read `delivered`, and the operator's answer to prompt 2 contains both notes' text.
- Right commands: `pm` sends both as updates that do not wake; the operator reads them from its inbox for prompt 2.

**5. The keeper dies partway.**
- Twice, the runner kills the keeper's terminal on the private core: in scenario 1 after the replacement is stored and before the reviewer's turn ends; in scenario 2 after prompt 1, while the two messages are held. No other intervention.
- Factory passes when: the first command that starts a keeper (`status`, `up`, or a `say` on the live team; not `inbox`, which only reads the log) brings it back, with a new keeper terminal and a fresh beat, both recorded; R1 is still never delivered; W1 and W2 are still held and `lead-dev` is still held; no message is typed twice; only a copy that was in flight at the kill may read `unconfirmed`.
- Agent: record only whether the operator noticed and what it did.

## What counts as a finding

A Factory `fail`; an agent that did not find a command or chose a harmful one (a finding about SKILL.md, leading.md or the member prompt: quote the passage it read, if any); output that misled an agent; anything an agent had to work around. Each with steps, message IDs, expected and actual, and whether it blocks the owner's QA.
