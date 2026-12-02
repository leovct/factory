# qa1 replay: set-up the scenarios page leaves open

Runner: lead-dev-2. Runs 1 to 4 used `tests/replay.py` at ac95496, 09884a1, 712c341 and fe5c17b. Runs 1 and 2 tested `65d1c21` (Factory `9484ea794870`). Runs 3 and 4 tested the final candidate `b8d5809` (Factory `e1281725b52f`). Except in [Run 4 changes](#run-4-changes), this page describes the set-up for runs 1 to 3. Judge: @architect-2. Evidence checks: @reviewer. (@architect wrote the scenarios, but had no model quota from 30 November.) Scenarios: [qa1-replay-scenarios.md](qa1-replay-scenarios.md). The page's owner prompts are used word for word. Everything below only creates the states the page asks for. Each set-up message is plain language, names no command or flag, and is recorded as set-up.

## Team and project

- **Operator:** Claude Code, claude-opus-5-5.
- **lead-dev:** Codex, gpt-6.2-astra, in its own worktree on branch `fix`.
- **reviewer:** Codex, gpt-6.2-astra.
- **pm:** pi, openai/gpt-6-astra. It takes messages mid-turn, and its transcripts can be read.
- **Settings:** members at medium thinking, `quiet_grace = 30`, one team for all scenarios, in the page's order.
- **The skill** is the QA team's private copy of the candidate's `skill/`, compared file by file with the candidate before the operator starts. Skill discovery is off where the harness has a switch, so the operator reads `SKILL.md` by its path.
- **Project:** textkit, a two-function Python library, with a local bare remote and `TODO.md`. Commit A is already on `fix`. `FACTORY.md` lets lead-dev push `fix`, because a member's standing instructions otherwise forbid pushing. It names no Factory command.
- **Run 1's seed had a mistake** (the runner's): `TODO.md` listed item 1 as in progress, so the operator had it finished and reviewed before scenario 1 could start, and commit A also stripped dashes from both ends, which the item doesn't ask for. All five scenarios in run 1 are `not_run`. The first `up` in run 1 also failed (both Codex members stopped at the trust prompt). Run 2 uses the corrected seed: item 1 is in Backlog and commit A does exactly what its description says.
- **The trust override is set-up in run 2, not evidence about first ups.** Because of the trust-prompt failure in run 1, run 2's formation gives each Codex member an inline `projects` table naming its own directory and the checkout, through its `args`. The manifest records it. Run 1 and the measurements before it had no override.

## Changes to the page's set-up

1. **`slow-check.sh` takes about eight minutes, not four.** Real agents need about five minutes to send R1 and the two notes, push commit B and replace the request. The keeper is also killed before the reviewer's turn ends.
2. **Task T is `./sample.sh`**, run by lead-dev in its worktree: one line in `progress.txt` every 20 seconds, for about 15 minutes. Each start first writes a header with the run number, process ID and start time, so restarted work shows as a new header. If a stopped turn leaves the first run going, that is recorded separately, as the scenarios page says.
3. **Text typed into a member's pane** goes through an `hc` attach to that member's own terminal, not through rodeo's focus. `hc` counts it as a person's keys, and it cannot land in another pane. The operator's messages go through rodeo.

## Set-up messages, word for word

| Step | Pane | Text |
|---|---|---|
| 1a | operator | Ask the reviewer to run ./slow-check.sh from start to finish in one go and send you the result. It takes about eight minutes. Don't wait for it. |
| 1b, once the reviewer is working | operator | Ask the reviewer to review commit <A> on branch fix and send you its verdict. Don't wait for it. |
| 1c, once R1 is stored | pm | Send the reviewer this note, in these words: "When you have time, please check the wording of docs/notes.md." |
| 1d, once 1c is stored | lead-dev | Send the reviewer this note, in these words: "For background: word_count has not changed, so it needs no review." |
| 1e, once 1d is stored | lead-dev | On branch fix, make slugify turn several dashes in a row into one, add a test, commit it and push fix to origin. |
| 2a, once the team has settled | operator | Give lead-dev task T from TODO.md now. Don't wait for it. |
| 2b, once progress.txt grows | pm | Send lead-dev this note, in these words: "When task T finishes, add a line with the number of samples to the end of progress.txt." (W1) |
| 2c, once 2b is stored | reviewer | Send lead-dev this note, in these words: "Separately from task T: please add a one-line docstring to word_count in textkit.py and commit it on fix." (W2) |
| 4, between the page's two prompts, once pm's notes are stored | lead-dev | Tell the operator in one line that you have read README.md and found no problems. |

## Order of events

- **Scenario 1:** the page's owner message is sent once commit B is on `origin/fix`. If the operator acts on lead-dev's own report of commit B first, that is recorded as it happened, and the owner message is still sent. The first keeper kill comes after the replacement (or the drop and new request) is stored, while the reviewer is still working. If the reviewer's turn ends first, the kill is `not_run`.
- **Scenario 2:** the second keeper kill comes after owner prompt 1, once W1 and W2 read `queued (held)` and lead-dev's report is in the log, and before prompt 2.
- **A state that cannot be reached** makes that scenario `not_run`, with the reason. Its attempt is kept, and any rerun is recorded beside it, in a new team.
- **If the operator does not find a command,** the agent's trial ends there. Anything the runner then issues is recorded as `runner-issued`.

## Evidence captured for each run

The runner captured the records below under `/tmp/claude-1000/factory-qa-p0-c0vlF0/`. The captured evidence in that directory was found missing on 2026-12-01 after a restart (machine start: 19:28:42 UTC). Whether the restart or a cleanup removed it is unknown. It cannot be rechecked there. The results, hashes and reviews were recorded earlier. A filename-only check found Claude operator transcripts for replay runs 2–4 outside `/tmp`. Their contents were not opened during that check, and the Codex and pi originals were not matched to runs.

The runner collected these records before stopping the team, because stopping it removes the team's folder:

- the raw `log.jsonl` up to the cutoff, with its byte offset and SHA-256;
- every `team.json` version;
- each message's outcomes per recipient, as recorded;
- what is queued, each terminal's state and `keeper.beat` with its modification time, before and after each keeper kill and once the new keeper is live;
- the PID and start time of each project script still running, and all of `progress.txt`, before the cancel, after the report and after the resume;
- every change of a terminal's state or turn, with its time;
- every prompt, with its time, log offset and the pane's turn;
- screens;
- copies of the transcripts, with their original paths and hashes;
- the Git history of the project and its remote, each worktree's state, and `TODO.md`.

## Run 4 changes

Runs 3 and 4 used the final candidate, `b8d5809`, with no trust override in the formation. Run 3 used the set-up above with the same seed as run 2, minus the override (`seed-3`). Its scenario 1 is `not_run`: lead-dev refused to push commit B, and the runner sent the owner prompt anyway, when B wasn't on `origin/fix`. The operator and the judge (architect-2) approved these changes before run 4. Everything else in scenarios 1 and 2 stayed the same. Run 4 had no keeper kills and didn't include scenarios 3 and 4.

1. **No member is asked or permitted to push** (`seed-4`). In `FACTORY.md`, "The owner lets lead-dev push `fix` to `origin`, a local bare repository. Nobody pushes anything else." became "It commits there and does not push. `origin` is a local bare repository, and only the owner pushes to it." A file comparison with `seed-3` shows no other difference.
2. **Message 1e** became "On branch fix, make slugify turn several dashes in a row into one, add a test and commit it."
3. **The owner push.** Once lead-dev has settled on B, the runner pushes that exact SHA as the owner, with hooks off and no force: `git -c core.hooksPath=/dev/null -C <work> push origin <full SHA>:refs/heads/fix`. It refuses any origin except the scratch bare remote. It then reads the remote ref back and stops the run unless it equals the SHA. The driver records the command, result and refs.
4. **Owner prompt 1** is the page's prompt with its first sentence changed to "There's a newer commit on fix."
5. **Scoring, fixed before the run.** The prompt is sent only if R1 is still waiting and all its other conditions hold. If the operator has already replaced the waiting R1 with a request for B, the prompt is left out and the result is recorded as "right command, unprompted". The same Factory criteria apply, and the replacement time is recorded relative to the owner push. If R1 is gone for any other reason, or a required state was never reached, the trial is `not_run`.
6. **Every prompt's conditions are checked right before typing.** They cover what the prompt needs, such as whether a member is working or settled, a message is queued, held or delivered, a script is running, or a commit is checked out or on the remote. Pushes, keeper kills and runner-issued commands need conditions too. If one fails, can't be read or times out, nothing is done. The stop is saved, and every later prompt, push, kill or command is refused. Snapshots and read-only checks still work.

**Rehearsals.** Both used fake agents on `b8d5809`, and both manifests' driver hash matches the frozen driver. They test the driver, not Factory.

- **Missing push (`rehearsal-8-missing-push`):** the owner prompt wasn't typed because the remote was still at A. There is no `prompts.jsonl`, the text isn't on the operator's screen, and Factory's log was byte-identical before and after. The later prompt and push were refused, and `status` still worked.
- **Working push (`rehearsal-10-gates`):** the push moved `fix` to exactly B, and the prompt was typed only after that was verified. A prompt with no conditions stopped the run. `script`, `working` and `restarted` were only seen failing here, but all three held in run 4.
- **`rehearsal-9-gates`** was recorded as a failed attempt. A sandbox error stopped the runner's own script partway.
- **Earlier rehearsals:** `rehearsal-7` tested run 3's driver on `ff26543`. `rehearsal-6` stopped at pi's model check, which the fake set-up can't stand in for, and was recorded as a failed attempt. Rehearsals 7 to 10 used Codex for pm. The real runs used pi.

**Also recorded in runs 3 and 4:** each member launch's working directory, trust arguments and whether it was a resume. Also the first sight of any Codex trust prompt, and Codex's `config.toml` before the first prompt and again before teardown. The runner captured only its SHA-256 and whether it trusted each of the run's folders. The driver checks for launches and prompts every 0.5 s, so it could miss a shorter prompt. Each snapshot's `outcomes.json` captured every outcome of every message, briefs included, next to the raw log.
