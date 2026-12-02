# #252 — Choosing a team at setup

Setup offers three editable starting points when the owner has yet to choose a team. An existing project sample or an owner-specified formation takes precedence. A team size selects responsibilities. The operator recommends available harnesses and models for those roles separately, including an all-one-harness choice where appropriate.

| Starting point | Who does the work |
|---|---|
| **Small** | The operator coordinates, keeps the tracker, assigns and integrates approved work. The developer plans and builds. The reviewer checks it. |
| **Standard** | The operator also acts as PM. An architect plans, a developer builds and a reviewer reviews. Offer a second developer only for work that can actually proceed in parallel. |
| **Elite** | Standard with two architects and two developers. A second reviewer is optional. |

Any starting point can have a separate PM for a larger board or several projects. One person owns tracker writes. The operator retains assignment and integration, subject to the project's merge permissions. An owner may change any role, count, harness or model.

## Implementation order

1. Replace the old default-formation offer in `skill/references/cmd_setup.md` with the table and PM guidance. For a new project, show a recommendation and let the owner tailor it before recording the formation. For an existing team, keep the current setup path and ask only about requested changes. Retain harness discovery and validation, numbered role names, the shared-sample portability instructions and the final brief preview. A formation is still just `[operator]` and `[members.NAME]` in TOML. Three runtime profiles would duplicate a choice the setup conversation already records.
2. In `skill/templates/factory.toml`, make Small the minimal example that plain `init` can copy. Keep the current developer/reviewer model entries. Comment the optional PM table in full and keep the UI example optional. Label the example and point to the setup choices. Show how numbered members declare their role. Coordinate any architect example with #251's worktree guidance. In the root `factory.toml.sample`, label the existing expanded team as this project's choice and keep its active roster. In `README.md`, introduce the three sizes before the model example and link to setup. Align any directly conflicting default-roster descriptions in the getting-started and overview docs.
3. In `skill/templates/FACTORY.md`, name the developer as planner when there is no architect. Give the operator a per-ticket review decision when assigning work. **Low** gets a quick review of the exact change and relevant check. **Normal** gets a full review. If the developer makes fixes, the reviewer checks them on the revised head before approving. **Work that could lose data or touch security** gets two separate reviews of the same exact commit under #249. If only one reviewer is available, ask the owner how to staff the second before relying on two verdicts. Use #249's guide/template for independent reporting. Keep project-required checks and exact-head approval. Review depth is separate from the optional review tool. Reconcile `skill/roles/reviewer.md`'s blanket “own full review”/whole-diff-and-callees wording with a requested quick review while retaining the existing default when no level is specified. Mirror the Workflow block in `specs/projects/factory/components/cli_skill.md`, which the tests compare verbatim.

## Acceptance

- In a scratch project, plain `init` followed by `brief` shows the Small example. Adjust it to Standard and Elite, using `architect-2`, `lead-dev-2` and optionally `reviewer-2` with their base roles. Check the roster in each preview. Add a separate PM in one example and check the tracker handoff. Re-run `init` against a custom sample and customized local formation and verify both files retain their bytes.
- Check setup text against four conversations on paper: owner already named their roles, blank project with one harness, genuine parallel work, and a Small team with a security-sensitive change. Verify who plans, keeps the tracker and reviews in each. A named team size alone says nothing about the level a ticket needs.
- Update `ConfigTests.test_template_is_consistent` for the stock roster. Exercise the existing fake launch fixtures that use the stock template, `SkillTextTests.test_template_workflow_is_the_spec_default` and the documentation link checks. Keep the ordinary fake suite green and let #249 supply the guidance for exchanging separate verdicts.
