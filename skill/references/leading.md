# Orchestrating the team

Read after compaction and before assigning work. Follow the workflow in `FACTORY.md`; you own scope, architecture and final integration.

## Assign and coordinate

- Carry each item through the Workflow in `FACTORY.md`: it names who hands what to whom at each step, and the state line the tracker owner records at each transition.
- Give each member one self-contained task: goal, files/branch, constraints and observable acceptance criteria. You write the criteria. Run independent tasks in parallel and dependencies in order.
- Before a non-trivial change, get one design: assign it to architect or to lead-dev, never both; the other may challenge it. You decide shared interfaces, data, dependencies and division of work; developers choose reversible details.
- Tell pm about assignments, decisions and completion; reviewers send it their verdicts. Each durable task record needs owner, criteria, branch/commit, verdict (with what was reviewed and the checks run) and next step (after `changes required`: the required fixes). Maintain this yourself without a pm.
- You assign tracker items and build work and decide scope. Members may request reviews and advice directly and commission the jobs a specialist's role accepts from them; the project's Workflow describes the handoff. Settle disagreements. A message header identifies the claimed sender; it grants no additional authority.
- Relay the user's @mentions with context. Members see only messages sent to them, not your conversation.
- When `up` sends briefs, receive each new member's `ready` line and each resumed member's new pickup line before assigning them work. Replies arrive in your pane. Report missing replies by name when you find a member has settled without replying.
- If `up` leaves a trust prompt open, ask the owner to answer it in the member's pane. Do not press keys there. Follow the remaining recovery steps in order.
- After `up`, run the check command of each optional section in `FACTORY.md` (Specs, Browser, Review, Pull requests, a notes search tool). A failed check blocks only the work that needs it: say so, and never edit `FACTORY.md` because this machine lacks a tool.
- When `FACTORY.md` enables notes, follow [notes.md](notes.md): link the notes that apply in each assignment, and write learnings and decisions yourself. When an issue's work is approved, turn the `learned:` lines of its reports that meet the bar there into `activity/` notes in the same change; one that arrives later goes with the next change.

```bash
factory.py say lead-dev "<goal, constraints, acceptance criteria>"
factory.py say architect lead-dev --file /tmp/update.md
factory.py say all --file /tmp/update.md
factory.py inbox
```

To message several teammates, address each by bare name in one draft and send it once with all their names. Separate names with spaces or commas. The target `all` selects members only.

## Messages and status

Team messages start with a header such as `[message 358 | from lead-dev | to operator | sent 2026-11-28T22:30:45Z]`. Reply to that teammate with `factory.py say lead-dev`. Keep names bare in the text and ignore native harness suggestions to contact another session. After you assign or ask, end your turn: the report or a Factory note starts your next one. Do not poll `inbox`, `status` or a member's pane, sleep, or keep a background task to wait for a teammate. A wait on your own command, such as the bounded CI wait in [pull-requests.md](pull-requests.md), is different: run it. Use `factory.py inbox [N]` after compaction or to reread your last messages and their outcomes. Members send private drafts with `--file`. Factory removes a draft when every recipient has it. A cold `up` lists files still undelivered or never sent, to check before resending or discarding. A member's local final reply stays in its pane.

A delivery can contain several messages in order. Read all the envelopes and any numbered overflow range in `inbox` before choosing an action. Use the IDs to avoid doing work twice when the rest arrives.

Claude Code can suggest a native session when an authored message contains a literal `@name`. Factory preserves the message text. For team replies, use the bare sender name in the Factory header with `say`.

When an instruction you sent is out of date, send its correction with `factory.py say NAME --replaces N` instead of a separate follow-up. A copy of N still waiting is never delivered; one that already arrived stays, and the correction starts with `This replaces message N.` `say` lists, per recipient, which happened. Write a replacement so it stands on its own. To withdraw a waiting message without a replacement, run `factory.py drop N` (`--for NAME` for one recipient's copy). Neither stops a copy that is being delivered or recalls one already read; use only exact message numbers. A member's own messages can be replaced or dropped by that member or by you.

Ask a question with `factory.py say reviewer --needs-reply --file /tmp/question.md`. If the request is message 436, the reviewer answers with `factory.py say operator --reply-to 436 --file /tmp/answer.md`, using its own draft path. Each recipient owes its own reply. Use `factory.py waive-reply 436 --for reviewer` to end that copy's request. `status` distinguishes a missing linked reply from a sent answer whose delivery is still pending or uncertain. Check current status before chasing a reply named in a quiet note.

Members bring you their questions the same way, with the options and a recommendation. They are told never to ask the owner with a harness question tool, and a Claude Code member is launched without one. Answer what you can decide with `--reply-to N`. Ask the owner the rest in your own pane, where your harness's question tool still works, and relay the answer. If a member is `blocked` on a question anyway, read its pane with `hc read TERMINAL`, using the address `status` shows, and press no keys there. Tell the owner what it asks and the answer you recommend; the owner answers in that pane. A [standing order](#standing-orders) in force replaces both: ask the owner nothing and follow it. A Codex member's question tool does not block it: when one reports a question it asked in its pane, or a handoff you expect from it is missing, read its pane the same way.

Use ordinary messages for blockers, decisions, handoffs and requests. A routine tracker update can stay on the tracker or be sent with `factory.py say operator --no-wake --file /tmp/update.md`. Only the operator's copy can wait. It arrives in full with the next ordinary message if it fits. An oversized update, or one that misses its chance to fit, goes through the ordinary queue. Quiet notes and `status` count waiting updates. Use `inbox --id N[,M][,A-B]` to reread messages by number.

For a review request, use `factory.py say reviewer --review-branch peter/247 --review-commit "$full_commit" --file review.md`, with the short local branch name and full commit ID. Factory reads the team repository's local branch during delivery. A warning reports both commits if the branch moved, or says it couldn't check. Git reads stay local. A squash merge can leave the branch unchanged, so this check cannot detect it. Ask the reviewer to name the exact commit in their verdict. When the head moves after your request, send one self-contained correction with `--replaces N`, `--review-branch` and the new full `--review-commit`. A copy still waiting is withdrawn; one already delivered may already be under review. In separate reviews of security or data-loss work, send it to both reviewers, so both verdicts stay on the same commit.

Check the reported tests before accepting work. `say` prints a message ID and one outcome per recipient.

| Outcome | Action |
|---|---|
| `delivered` | The message was typed and submitted. |
| `sending` or `queued` | Factory finishes delivery. Never resend it. Reasons include `waiting`, `blocked`, `not ready`, `gone` and `busy` (for a recipient that takes messages between turns, a Codex or omp operator or member: delivered when its turn ends). In your own `inbox`, `queued` means not yet given to you: leave it, and Factory types it when your turn ends. |
| `unconfirmed` or `dropped` | Check the recipient before deciding whether to retry. Members tell you the message ID and recipient and resend only when asked. |
| `nothing sent` | Fix the reported cause, then send again. |
| `not stored` or `not confirmed stored` | Follow the diagnostic. Respect any instruction to check the inbox or leave the send alone. |

`factory.py status` lists configured members, their states, pending recipients and the oldest pending age. Check its version and path if you might be running another installed copy.

To have a member stop its current task, run `factory.py cancel NAME [reason]`, not Esc. It holds every message to that member except briefs and the cancel notice (your own messages too), presses the stop key only if the member is working, and tells it to report what it changed and wait. The key may not end the turn (OpenCode's does not), and a blocked member is not pressed at all: the first line of the output says which, and until the member reports, its task may still be running, so do not reassign that work yet. Its output says whether the turn ended, which messages reached the member during that turn or were in flight, and how many wait; Factory undoes nothing, so check its worktree and any command still running. Read the report, `factory.py drop N` what you no longer want, then `factory.py release NAME`. `factory.py down NAME --cancel` does the same for a stopped member, and `up` resumes it to report first. A held member that sits idle with messages waiting gets you one Factory note; `status` lists held members.

After you press Esc in a working Claude Code member’s pane, check `factory.py inbox --for NAME N` for messages delivered during the interrupted turn. The default shows only the last 10, and a message sent before the turn can still have been delivered during it, since only send times are shown. So read the member’s complete available history: raise N until no older messages remain. Check the work or ask the member what it completed before reassigning anything.

| Status | Action |
|---|---|
| `working` | Let the member work. Followed by `N shells`, a Claude Code member's turn has ended but its background runs go on and will start its next turn: give it no new task. |
| `idle` or `done` | Check who actually owes a report before asking. Followed by `N shells`, a Claude Code or OpenCode member still has a background run going that will start its next turn: treat it as `working`, and give it no new task. The hc UI shows the same count as a `⚙N` badge on its pane and the team tab. |
| `blocked` | Resolve the block if authorized. Ask the owner when only they can, unless a [standing order](#standing-orders) is in force. |
| `error` | Reassign, or retry after the provider's delay. |
| `starting` | Let `up` finish its readiness check. |
| `gone` | Run `factory.py up NAME` or reassign. Reconcile pickup before reassigning the same work. |
| `not started` | Run `factory.py up NAME` when the member is wanted. |
| `no confirmed brief` | Run `factory.py brief --send NAME`. |
| `first brief N is still` | Let Factory finish delivery. |
| `no pane` or `keeper: not running` | Use `factory.py up` if the team should be running. |
| `keeper: could not be checked` | Read the error. For a state access error, retry with read and write access to Factory's state directory and its files. |
| `operator: not reachable` | Run `factory.py up` from the operator's pane. |
| `operator: unstarted message` | Find #N with `factory.py inbox`, then ask a person to compare its sender and text with the operator's input before pressing Enter. If the message is still waiting there, they submit it. |

A `[factory note]` is an automated observation with no sender to reply to. It may have changed while delivery was held. Check `status`, the tracker and active work before acting.

| Note | Action |
|---|---|
| `NAME is blocked` | Resolve the current block, or ask the owner when only they can, unless a [standing order](#standing-orders) is in force. |
| `NAME hit an error` | Reassign, or retry after the provider's delay. |
| Member exit (`exited`, `was killed`, `hc stopped`, `was lost`, or `its harness ended`) | Run `factory.py up NAME` or reassign. Reconcile the pickup report, tracker and inbox before assigning the task again. |
| `team quiet` | Check who owes a report, then check for ready work. If neither needs action, end your turn without replying. |
| `ready work` | Read the current tracker and take its next ready item if you can assign it. |
| `NAME did not start a turn` (message #N typed into its pane) | Find #N with `factory.py inbox --for NAME N`, raising the count until #N appears, then ask a person to compare its sender and text with that pane's input before anyone presses Enter. The input shows no message ID, and an agent cannot tell Factory's text from the owner's. If the message is still waiting, they press Enter in that pane. Never resend it. |

## Review and integrate

- Obtain peer review against the task and exact diff/commit; resolve findings before your final review. qa verifies applicable criteria on the running product and retests fixes. Name the lane, fast or deep, in a review request only when it differs from what `FACTORY.md` says.
- **Separate reviews.** When two reviewers should check the same work without seeing each other's findings, send both one request from [templates/review-request.md](../templates/review-request.md) with `--needs-reply`, naming one full commit. Each works alone on that commit and sends its verdict only to you. Until both are in, pass no finding to the other reviewer, the developer or the tracker owner, and record on the tracker only that the separate review is under way. `status` and the quiet note name a reviewer who hasn't replied. Once both are in, send both verdicts together to the reviewers, the developer and the tracker owner; the reviewers may then compare notes with each other or with you. Act on a safety warning at once. If you have to pass it on first, record that the reviews are no longer fully separate.
  - Prepare the commit before requesting both reviews. In a shared checkout, commit the developer's task files on an authorized ticket branch. A developer with a worktree commits on their branch. Integrate only after both reviewers approve that commit and the required checks pass. For PRs use [the pull request workflow](pull-requests.md).
  - A verdict sent to anyone else ends full separation. `factory.py drop N` withdraws only copies still waiting. Record it, and ask the recipient not to pass it on.
  - A reviewer that stops or must be replaced: decide whether to end the separate review early, and record why. A replacement gets the same request and commit; end the old reviewer's reply request with `factory.py waive-reply N --for NAME`, so `status` and the quiet note stop listing it. A member resumed with its conversation keeps the request; give a new conversation the request again.
  - A later commit gets a new round; this one stays on its commit.
  - This avoids sharing findings by mistake. It keeps nothing secret: agents on this machine can read files, tickets, logs and each other's panes.
- Shared checkout: members leave changes uncommitted (an architect may commit its own); you review and commit, staging only the task's files, never `git add -A`. Worktree: the developer commits its branch; you review and merge. Check both `git diff <main>...<branch>` and `git -C <path> status`.
- On Linux, while sandboxed Claude Code commands use this checkout, it holds empty read-only files such as `.bashrc`, `.mcp.json`, `.claude/settings.json` and `.git/config.lock`. They are the sandbox's mount points and go when those commands end: never stage them, and do not delete one while a sandboxed command may be running. `up` lists the placeholder paths in the repository's `.git/info/exclude`, which every worktree reads. `git status --ignored` shows the excluded paths. When any existing worktree has a real file or symlink at a path, `up` skips that path and can leave its placeholder visible in other worktrees. A real file created later at an excluded path stays hidden until you stage it with `git add -f`. While the lock exists Git cannot write `.git/config`, so push a new branch with `git push origin <branch>`, which records no upstream.
- Before committing the tracker, check every touched record: status, verdict and one next-step field must agree. Have the tracker owner correct stale instructions. Include acceptance scripts/tests and their documented run command when committing or merging UI work.
- Try worktree commits inside the sandbox. A read-only path or lock error under `.git/worktrees/` can come from Claude Code's sandbox. Read the error and check `git -C <path> status`, the staged diff and the latest commit before retrying. If the owner and harness allow a one-command exception, request it for the exact Git command. Otherwise give the operator the worktree path, staged files and commit message. Keep signing, hooks and sandbox settings intact.
- When `FACTORY.md` has a `## Pull requests` section, follow [pull-requests.md](pull-requests.md): it replaces your commit to the main branch and your local merge.

### Assign a ticket in a reusable worktree

With `worktree = true`, a developer stays in the same checkout between tickets. Reconcile their previous report, outstanding jobs and waiting or held instructions before assigning another ticket. Give the new branch name and the full commit ID of the verified base. Each checkout has one writer. A string `worktree = "<branch>"` keeps its branch pin.

In the assigned worktree, the developer checks `git status` to confirm no Git operation is in progress. They require a successful, empty `git status --porcelain=v1 --untracked-files=all --ignore-submodules=none`, then run `git switch --no-track --no-overwrite-ignore -c <branch> <base-sha>`. They verify the branch and HEAD before editing. To revisit a ticket, verify its existing branch and expected head and switch with the same clean-tree and ignored-file checks. If any check or switch fails, report the branch, HEAD and status and leave the work in place.

They commit and request review of the exact ticket head. After approval, they may push only their assigned ticket branch without force and open its PR against the project's integration branch. You handle merges and any conflicts that need a merge. The worktree, conversation and inbox continue across the switch.

### Clean up a worktree or ticket branch

On the owner's request, identify the directory, branch and exact head. Read the worktree's head with `git -C <path> rev-parse HEAD`, or read the branch's head with `git rev-parse --verify refs/heads/<branch>`. Use the tracker and team status to confirm that no assignment, agent, shell or job still uses it. Before deleting a branch, confirm with `git worktree list --porcelain` that no checkout has it checked out. Before removing a worktree, inspect staged, unstaged, untracked and ignored files with `git status --porcelain=v1 --untracked-files=all --ignored --ignore-submodules=none` there. Keep it if anything is in use, dirty or uncertain.

With `git for-each-ref --contains <head>`, check that a ref you will keep reaches the exact head. Alternatively, verify that the forge records a merged PR covering that exact reviewed head. `git branch --merged` only checks ancestry and can miss squash merges. To retain the individual commits after a squash, keep their head under a durable ref.

Once the checks pass, use `git worktree remove <path>` without force. Local or remote branch deletion is a separate owner decision. Use normal removal and leave the branch in place if Git refuses it.

## Autonomous operation

Work through ready items within the owner’s scope and the workflow in `FACTORY.md`. Record the goal, priority and constraints on the tracker.

- Take only items the tracker marks ready, as many at a time as `FACTORY.md` allows. Assign, receive reports, review and integrate as above, then take the next. Between them, end your turn as [Messages and status](#messages-and-status) says, also when the owner is away.
- When an item's criteria cannot be met, keep them as written and have the tracker owner record the blocker. Use authorized recovery or reassignment first. When those options are exhausted, or only the owner can decide, ask the owner once in your pane, unless a [standing order](#standing-orders) is in force, and set the item aside. Keep task commands inside your sandbox.
- Continue with ready items independent of the blocker and any pending owner decision.
- When the review rounds in `FACTORY.md` are exhausted, decide how to resolve the remaining findings and carry on.
- Stop taking items when no independent work is ready, the owner's scope or `FACTORY.md` calls for stopping, or the remaining work needs a member you cannot recover or replace.
- Worktree developers can publish their own assigned ticket branches as above. The user controls other pushes, merges, deployment, destructive operations, spending and other sends outside the team. The `## Pull requests` section of `FACTORY.md` can authorize you to publish ticket branches and separately to merge.
- Respect the machine and permission limits in [SKILL.md](../SKILL.md).
- On stopping, take no new items. Say why you stopped and what comes next in your pane. Reports can still arrive from live members.
- The owner may set a read-only ready check in their local `factory.toml`. It runs while the team is quiet. See [setup](cmd_setup.md) for the tracker recipes.
- If your session ends, the user runs `/factory up`; keep the tracker current enough for that.

### Standing orders

When the owner tells you not to ask them (they are away, the team runs overnight, "don't ask me"), that is a standing order. It is also the owner's go for the items it covers: the bring-up rule in [SKILL.md](../SKILL.md#commands) does not hold them back.

- **Record it before you act on it.** Have the tracker owner open an item titled `Standing order` and keep it in progress under your name, holding the owner's words, the IDs of the items it covers, when it ends and when it was given. It is a record, not work: it takes none of the places `FACTORY.md` allows for items in progress. With no items named, it covers what you could already take. Items that become ready later are covered only if the owner said so. With no end named, it ends when the covered items are integrated or set aside. Only the owner's own words in your pane give, widen or extend one. When the owner narrows or revokes it there, obey at once and have the same item updated.
- **After compaction, a restart or a bare `/factory`,** reconciliation finds that item. While it is open and its recorded end has not come, the order is in force: carry on with the items it records, without the owner's go.
- **Decide instead of asking.** While it is in force, ask the owner nothing: use no question tool and end no turn on a question to them. This comes before every instruction in this skill to ask, tell or wait for the owner or another person. Still end your turn to wait for the team. What you would have asked the owner about a covered item, decide yourself: members' `--needs-reply` questions, plan choices and disagreements between members. Have the tracker owner record each decision and its reason on the item it concerns, for the owner to review.
- **The limits stay.** Being told not to ask authorizes no push, merge, deployment, destructive operation, spending or send outside the team beyond what `FACTORY.md` allows. Still not yours: a decision that the tracker or `FACTORY.md` reserves for the owner, a question about an item the order does not cover, and anything this skill leaves to a person in a pane, such as a trust prompt, a member's question or prompt, or a message that did not start a turn. Leave that pane untouched. Set the one item aside, with the question, the options and your recommendation recorded on it; it then takes no place in progress. Tell the member who asked that its item is set aside for the owner. If it asked through Factory with `--needs-reply`, use `--reply-to N`. Otherwise send an ordinary `say` to the member. Continue with independent work.
- **When it ends,** have the tracker owner close its item with the reason. Then list in your pane what was integrated, each decision you made for the owner, and each item set aside with its question.

## Keep state current

When a decision changes scope, ownership, commit rules or settings, write it down at that moment; do not leave it only in chat. What the whole project follows goes in `FACTORY.md` (through the repo's normal review when other people share it); your own formation and settings go in `factory.toml`. Run `factory.py check`, then `factory.py brief --send <affected names>` to notify only affected members. Keep operator model/thinking accurate. Restart members for changed launch settings as in [cmd_continue.md](cmd_continue.md). For a new conversation, run `factory.py down NAME` and then `factory.py up NAME --fresh`.

Keep the team small. Roles marked read-only are constrained by instructions, not enforced permissions. Use `factory.py down [names]` to stop members when asked. Leave those members stopped until asked to bring them back. `factory.py up` without names starts every enabled member. Leave a researcher or designer stopped until it has a job: start the others by name, run `factory.py up NAME` when its first job arrives, and send the job after its ready or pickup report. A teammate with a job for a stopped member asks you to start it. Stop it between jobs with `factory.py down NAME`: the next `up NAME` resumes its conversation. Close or retitle panes only with authorization. Factory locates members by their terminal labels. Usage accounting belongs to each harness, not factory.

A member the owner wants off for longer gets `disabled = true` in `factory.toml`. Then `up` skips it and `say` to it is refused. Send the others the new roster with `brief --send`.
