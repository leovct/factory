# #335 · Who hands off each item

Use the existing `## Workflow` in `skill/templates/FACTORY.md` as the single editable lifecycle. Setup copies it to the project and `render_team_brief` delivers the project’s version to every member. Keeping it only in the operator’s leading guide would make members seek out a second document. Build after #334 and use its eight role names.

## 1. Tighten the existing table

Replace its seven rows in place. Retain all six bullets below the table, including their shared-checkout commit order, review levels and separate-review rules.

At the five transitions named below, the tracker owner (pm, otherwise operator) adds one state line to the **existing item** as the handoff happens. Include the transition, branch and relevant full SHA when known, the pending handoff’s Factory message ID when one exists, and who does what next. Keep the item’s existing next-action field current. Use the tracker’s native format.

| Step | Handoff |
|---|---|
| 1. Direction | The owner marks an item ready. If it grows beyond the ask, the operator takes the scope decision back to the owner before assigning the extra work. |
| 2. Prepare | The operator names the writer, follower when available, issue, criteria, ticket branch and full base commit where applicable, agreed checks and the risky assumption the follower should probe. Record **assigned**. For UI work, the operator or architect asks the designer for screens and states before planning. The operator, architect or pm can commission the researcher with a question, decision and size limit. Each specialist gives the requester a file and a short report. |
| 3. Plan | The architect seeks architect-2’s review when present. The operator decides after at most two plan rounds. Without an architect, lead-dev writes the nontrivial plan and reviewer checks it once. Small fixes may skip planning. The build handoff names one approved plan commit. For a shared-checkout developer, the operator commits the reviewed plan file. Fold later decisions into a new plan commit and confirm its SHA before the writer starts. Record **plan approved** with that SHA. |
| 4. Build | Lead-dev writes, or frontend-dev writes a frontend ticket. A second developer follows the writer’s commits and sends the writer and operator focused evidence about the assigned risk. The writer runs the agreed suite and addresses one ordinary review request to the reviewer and tracker owner. For separate reviews the writer sends the build handoff to the operator and tracker owner. The tracker owner records **built** from that message ID and its branch and full SHA, or its identified diff for ordinary uncommitted work. |
| 5. Review | Before GUI/TUI acceptance, designer checks the running flow and qa exercises the product through its real interface. The operator assigns uncovered checks to an available member. The planning architect checks fit when present. The writer requests ordinary review and replaces their own outstanding request when the head changes. The operator does this for separate reviews. Reviewers check the head before starting and again before giving their verdict, and report a mismatch. Review the exact diff for ordinary uncommitted work. Record the **verdict** against the reviewed head or diff, after both verdicts are released for separate reviews. After two review rounds the operator decides. |
| 6. Integrate | The operator verifies approvals name the exact PR head being integrated and required checks passed. A changed head returns to Review. Anyone authorized to push the integration branch, including the operator, first needs a full project suite pass on the candidate being integrated. |
| 7. Record and continue | On confirmed integration, the tracker owner records **merged** with the resulting commit (locally integrated for a project without PRs). The operator takes the next ready item without asking. |

## 2. Point to the handoffs

End **You own** in each post-#334 file under `skill/roles/` with one bullet: “For your handoff, see STEP in the Workflow section of `{brief}`.” Substitute Prepare for researcher, Prepare and Review for designer, Plan for architect, Build for both developers, Review for reviewer and qa, and Record and continue for pm. `member_prompt` already expands `{brief}` in role text. The project’s own workflow governs existing teams.

In `skill/references/leading.md`, point Assign and coordinate to the project’s Workflow. For #324, give the requester’s recipe: send one self-contained correction with `--replaces N`, `--review-branch` and the new full `--review-commit`. A waiting copy is withdrawn. A delivered copy may already be under review. Preserve separate verdicts on the same commit for security or data-loss work. Retain #334’s instructions for engaging specialists.

Align both sides of commissioning with **Prepare**. In `skill/roles/pm.md` under **Never**, replace “Assign work or change priorities” with “Assign tracker items or build work, or change priorities”. Keep the direction to propose these to `{operator}` and edit only the tracker. In `leading.md` under **Assign and coordinate**, replace the sentence ending “new work and scope come from you” with “You assign tracker items and build work and decide scope. Members may request reviews and advice directly and commission the specialist jobs listed in the project’s Workflow.” Keep the following sentences on disagreements and message headers.

## 3. Recover the current assignment

Extend the opening recovery sentence in `skill/templates/member-prompt.md`: after rereading standing instructions and the project brief, reread the inbox messages for your assignment and its tracker item when it has one. Use recent inbox entries to find the assignment and `inbox --id N` to reopen a known handoff. In `skill/SKILL.md`, keep the existing “After compaction” reads and link directly to `references/cmd_continue.md#reconcile-before-assigning`. The reconcile steps already cover Git, PRs, CI and messages.

## 4. Prove it

Mirror Workflow verbatim in the existing fenced default in `specs/projects/factory/components/cli_skill.md`. Keep step 6 as the integration step the PR recipe customizes. Extend `SkillTextTests` to check the role pointers against the default step names. Run `python3 tests/test_factory.py SkillTextTests ConfigTests DocumentationTests` and the full suite. Walk a Small shared-checkout fix and an Elite UI ticket through the resulting text, including a plan correction and a moved review head. Check that each handoff has a recipient and the same suite and approval rules reach integration in both cases.

Also verify that each of the five transition instructions occurs in its corresponding Workflow row. Check the tracker and inbox pointer in a rendered member prompt and the reconcile link in the operator’s compaction sentence. In the walkthrough, resume at **built** using the tracker line and its handoff message to identify the exact work, reviewer and next action.

Read the rendered pm and researcher prompts alongside **Prepare** and the leading guide. A pm can send the researcher a bounded question tied to an existing decision. If the answer warrants a build ticket, pm records the finding and the operator assigns the work.
