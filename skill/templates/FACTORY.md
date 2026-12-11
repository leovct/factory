# Factory

## Project

## Tasks

Tasks and bugs are tracked in `TODO.md` at the repo root. Start each item with `- [ ] (N) Title`. A new item takes the largest number in the file plus one, counting every section, or 1 when there are no items. A number never changes and is never reused. When `## Done` holds more than 20 items, remove the ones with the lowest numbers until 20 remain. Always keep the item with the largest number in the file. Refer to a TODO.md item as `(N)` and reserve `#N` for GitHub issues and pull requests. When an item needs more detail, add four-space `*` description bullets. Use the same bullets for record fields (`owner`, `criteria`, `work`, `verdict`, `next`) as they become known. Indent nested lists eight spaces. Leave exactly one blank line between items in the same section and none inside an item.

```markdown
- [ ] (2) Title
    * description
    * criteria: ...
    * next: ...
        1. ...

- [ ] (1) Fix the README typo
```

`## Ready` holds, in the order they will be done, the items the operator may assign without asking the user; only a person puts an item there or reorders it, never the team. Members report discoveries to pm, or the operator when there is no pm, who records them in `## Backlog`. An assigned item moves to `## In progress` with its owner at the end of the checkbox line, `(lead-dev)`. Integrated work moves to the top of `## Done` as `- [x]` with its commit.

## Workflow

The team works through the ready items on its own. The owner sets direction; the team carries each ready item from plan to integration, then takes the next, and stops only for the owner's decisions.

At the five transitions named below, the tracker owner (pm, otherwise the operator) adds one state line to the **existing item** as the handoff happens. Include the transition, the branch and the relevant full SHA when known, the pending handoff's Factory message ID when one exists, and who does what next. Keep the item's existing next-action field current. Use the tracker's native format.

| Step | Handoff |
|---|---|
| 1. Direction | The owner marks an item ready. If it grows beyond the ask, the operator takes the scope decision back to the owner before assigning the extra work. A scheduler files tickets for its checks' problems and tells the operator; a `dispatch: auto` ticket counts as ready when filed, an owner-dispatched one waits for the owner. |
| 2. Prepare | The operator names the writer, the follower when one is available, the issue, the criteria, the ticket branch and full base commit where applicable, the agreed checks and the risky assumption the follower should probe. Record **assigned**. For UI work, the operator or an architect asks the designer for screens and states before planning. The operator, an architect or pm can commission the researcher with a question, the decision it informs and a size limit. Each specialist gives the requester a file and a short report. |
| 3. Plan | The architect seeks architect-2's review when present. The operator decides after at most two plan rounds. Without an architect, lead-dev writes the nontrivial plan and the reviewer checks it once. Small fixes may skip planning; the rest of this step applies when there is a plan. The build handoff names one approved plan commit. For a shared-checkout developer, the operator commits the reviewed plan file. Fold later decisions into a new plan commit and confirm its SHA before the writer starts. Record **plan approved** with that SHA. |
| 4. Build | lead-dev or dev writes, or frontend-dev writes a frontend ticket. A second developer follows the writer's commits and sends the writer and the operator focused evidence about the assigned risk. The writer runs the agreed suite and addresses one ordinary review request to the reviewer and the tracker owner. For separate reviews the writer sends the build handoff to the operator and the tracker owner. The tracker owner records **built** from that message ID and its branch and full SHA, or its identified diff for ordinary uncommitted work. |
| 5. Review | Before GUI/TUI acceptance, the designer checks the running flow and qa exercises the product through its real interface. The operator assigns uncovered checks to an available member. The planning architect checks fit when present. The writer requests ordinary review and replaces their own outstanding request when the head changes; the operator does this for separate reviews. Reviewers check the head before starting and again before giving their verdict, and report a mismatch. For ordinary uncommitted work, review the exact diff. Record the **verdict** against the reviewed head or diff; for separate reviews, after both verdicts are released. After two review rounds the operator decides. |
| 6. Integrate | The operator verifies that the approvals name the exact head being integrated and that the required checks passed. A changed head returns to Review. Anyone authorized to push the integration branch, the operator included, first needs a full project suite pass on the candidate being integrated. |
| 7. Record and continue | On confirmed integration, the tracker owner records **merged** with the resulting commit (locally integrated, for a project without pull requests). The operator takes the next ready item without asking. |

- The operator assigns each step with acceptance criteria. Only pm writes the tracker when present. Without pm, the operator writes it. Record owner, criteria, branch or commit, verdict and next step.
- Choose the review level for each item when assigning it. **Low** gets a quick review of the exact change and a relevant check. **Normal** gets a full review, with fixes checked on the revised diff or commit before approval. In a shared checkout, the operator commits ordinary changes after review approval; an architect may commit its own. Keep the project's required checks, including exact-head approval for pull requests. The optional review tool has its own rules.
- Work that could lose data or touch security gets two separate reviews of the same exact commit. In a shared checkout, the operator commits the developer's changes on an authorized ticket branch before requesting both reviews. A developer with a worktree commits on their branch. Integrate only after both reviewers approve that commit and the required checks pass. Follow the skill's leading guide for separate verdicts. If only one reviewer is available, ask the owner how to staff the second.
- One item is in progress at a time. Its tasks may run in parallel when each writer has its own worktree; in a shared checkout only one task writes at a time.
- For a developer using `worktree = true`, the operator assigns a ticket branch name and full base commit. The developer confirms a clean tree and no Git operation in progress, then runs `git switch --no-track --no-overwrite-ignore -c <branch> <base-sha>` in their worktree and verifies the branch and HEAD. The developer publishes only their assigned ticket branch and PR. The operator handles merges.
- Every member reports to whoever assigned its work when it finishes, is blocked, or needs a decision. A member that is rate-limited or stuck says so; the operator reassigns.

## Notes

Disabled.
