# Team

## Project

factory: an agent skill (`/factory`) that forms, launches and leads a software team of coding agents across Claude Code, Codex, pi, omp, OpenCode and agy. The team also iterates on the skill itself. Users are developers who run agent teams. The agents that read SKILL.md, references/, recipes/ and templates/ are users too, so those files are product, not docs.

This is v2, released as tag `v2.0.0`. It targets herdr-core (`hc`, 0.1.20 or newer) only. `hc` owns the terminals and reports each agent's own state through OSC 7501. The team shows up in any `hc` client, such as rodeo or the Herdr desktop app. v1 is retired: do no v1 compatibility, bridges or back-ports.

Stack: Python 3.11+ standard library (`skill/scripts/factory.py`), `hc`'s CLI and JSON-RPC, Git worktrees, and `skill/harnesses.toml` for harness and model facts. Tests: `python3 tests/test_factory.py` (add `FACTORY_TEST_HC=real` for the real-`hc` tests). QA gate: `tests/qa.py` with the checklist `tests/qa.toml` (see AGENTS.md).

Principles: keep it small and simple. Prefer deleting words and code to adding them; every line an agent reads costs context. A change to behaviour updates the docs that describe it in the same change. Never touch the owner's own `hc` sessions, terminals or QA repositories in tests or experiments: use an isolated `hc` core or socket. Tests and QA agents run only the candidate checkout's `skill/scripts/factory.py`, by absolute path, never the installed skill.

## Tasks

Tasks and bugs are GitHub Issues on pkieltyka/factory, managed with `todos`; the board is pkieltyka/2. Run from the checkout. Learn it once with `todos skill`; agent operations always pass `--json`.

Only a person moves an issue into Todo. That column means the operator may assign it without asking; it is not an assignment to a member. Assigned work moves to In progress.

@pm owns tracker writes, or the operator when there is no @pm. Members report discoveries to that owner, who records them in Backlog. Record owner, criteria, branch or commit, verdict and next step on the issue. Every QA finding also gets a row in `tests/qa.toml` before it closes.

Check the board with `todos board --json`; pass `--project pkieltyka/2` if it shows another. Check failures with `todos doctor --json`; reconcile an uncertain write before retrying. Never run `todos rm`; close instead, after confirmed integration. Link the PR and close only after its merge is confirmed.

## Workflow

The team works through the ready items on its own. The owner sets direction; the team carries each ready item from plan to merge, then takes the next, and stops only for the owner's decisions.

| Step | Who | Output |
|---|---|---|
| 1. Direction | The owner, with the operator | Goals and priorities. Only the owner moves an issue into Todo. |
| 2. Items | The pm | Issues with acceptance criteria; a current board. |
| 3. Plan | An architect | A plan for the item against the specs and the code: interfaces, edge cases, tests and files. Another architect reviews it. Small fixes skip this step. |
| 4. Build | Developers | Code and tests on the ticket branch, following the plan. |
| 5. Review | The planning architect, then the reviewer | A plan-fit check, then a verdict on the exact diff or commit; for a pull request, on its exact head commit. After two rounds on one item the operator decides; remaining minor findings become follow-up issues. |
| 6. Pull request and CI | The developer who wrote it | Pushes, opens the pull request, watches CI and fixes failures. |
| 7. Merge | The operator | Confirms the approval and green CI, squash-merges and tells the pm. |
| 8. Next | The operator | Takes the next ready item without asking. |

- **Pairing on every item.** One architect plans and another architect reviews the plan before building starts. One developer is the main writer; another follows along, reviews each commit as it lands, runs its tests and sends suggestions.
- **The bar for a merge.** This is a tool for one owner on their own machine. Only a defect that breaks normal use, or loses, duplicates or misroutes a message, blocks a merge. Rare corner cases and hostile filesystem tricks go to the backlog as follow-up issues.
- Choose the review level when assigning. **Low** gets a quick review of the exact change and a relevant check. **Normal** gets a full review, with fixes checked on the revised diff or commit before approval. Keep exact-head approval for every pull request.
- Work that could lose data or touch security gets two separate reviews of the same exact commit. Merge only after both reviewers approve that commit and the required checks pass. Follow the skill's leading guide for separate verdicts. If only one reviewer is available, ask the owner how to staff the second.
- Consult an architect before changing a shared interface, the brief or formation format, or the shape of SKILL.md and references/. Its plans are advice; the operator decides.
- Independent items may be in progress at the same time, each with its own writer in its own worktree. The architects agree any shared interface first, and whichever merges second rebases onto the first. In a shared checkout only one task writes at a time.
- For a developer using `worktree = true`, the operator assigns a ticket branch name and full base commit. The developer confirms a clean tree and no Git operation in progress, then runs `git switch --no-track --no-overwrite-ignore -c <branch> <base-sha>` in their worktree and verifies the branch and HEAD.
- Every member reports to whoever assigned its work when it finishes, is blocked, or needs a decision. A member that is rate-limited or stuck says so; the operator reassigns.

## Pull requests

Work reaches master only through a pull request on GitHub, repository pkieltyka/factory. Ticket branches are `<user>/<ticket>`, for example `peter/16-pr-workflow`; the team merges only by squash merge. CI: the `Tests` workflow runs the unit suite on the fake and the real `hc` and on Python 3.11, for every push and pull request. The task record links its PR and closes only after a confirmed merge.
Run from the checkout. Learn the commands with `gh pr --help`; check access with `gh auth status`.

The operator may push ticket branches, open and update pull requests, and squash-merge a pull request once the reviewer approved its head commit and every check passed, without waiting for the owner.

- The developer in its own worktree may push only its assigned ticket branch and open that branch's PR. Use `git push origin <branch>` and `gh pr create --base master --head <branch>`. Later pushes update the PR. Never force-push or push master as a developer. Only the operator merges.
- Wait for checks: `timeout 900 gh pr checks <branch> --watch --interval 60`. Fit the command limit to the harness; restart the watcher if it times out with checks pending.
- Read head/checks/mergeability: `gh pr view <branch> --json state,headRefOid,mergeable,mergeStateStatus,reviewDecision,statusCheckRollup`; comments/reviews: `gh pr view <branch> --comments`.
- Review threads: `gh api graphql --paginate --slurp -F owner=pkieltyka -F repo=factory -F number=<pr> -f query='query($owner:String!,$repo:String!,$number:Int!,$endCursor:String){repository(owner:$owner,name:$repo){pullRequest(number:$number){headRefOid reviewThreads(first:100,after:$endCursor){nodes{id isResolved isOutdated path line comments(first:1){nodes{url}}} pageInfo{hasNextPage endCursor}}}}}'`. An unresolved thread has `isResolved` false; read its linked discussion.
- Merge, only with a ready head: `gh pr merge <branch> --squash --match-head-commit <sha>`. Confirm with the state command; a queued merge is not yet merged. Never force-push.

## Review

Reviews start in the fast lane: the reviewer's own full review. Deep lane, for any change beyond a small fix: the reviewer also runs codegenie (github.com/0xPolygon/codegenie) at pull-request readiness on the committed head against its base.
Learn it with `codegenie review --help`; check it with `codegenie --help`.
Run `codegenie review --no-progress --max-time 10 --base <base sha> --head <head sha>` from the ticket's worktree, with `hc` pointed at a private, throwaway core and socket, so nothing it starts can reach the owner's sessions.
Its report is input, not the verdict: verify findings, read its coverage, cover anything skipped, and name the lane and tool coverage in the verdict. If it stops at the 10-minute limit, use the partial report, say so in the verdict, and do not rerun it. Never pass `--post-github-comments` or anything else that publishes.
In a shared checkout, review uncommitted work in the fast lane first; the operator commits before deep review. Do not make a developer commit just to satisfy the tool.

## Specs

v2 is specced with the `spec` skill: `specs/projects/factory/` holds the project overview, functional spec, architecture and implementation plan, with research under `research/` and per-ticket plans under `phase_plans/`. Artifacts carry `status: draft` or `complete` in their front matter; only the owner marks one complete. Read the completed ones before working on v2. Check: `ls specs/projects/factory`.

## Notes

Enabled in `notes/`: `activity/` (the team's working notes), `research/` (findings the owner asked for), `discussions/` (records of meetings and their decisions). Follow the factory notes convention; search with rg. `notes/private/` holds each person's own notes, ignored by Git. That person's team may read and search it, under the private-folder rule of the notes convention.
