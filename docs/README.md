# The factory on one page

Factory is an owner-directed software factory: a team of agents running in `hc` and shown in rodeo, with the workflow from `FACTORY.md`. You choose the work and permissions; the operator assigns, coordinates and integrates it. Start with the built-in tracker and review, then add only what the project needs. [Get started](getting-started.md).

| Section | Built-in default | Recommended choice and when | Recipe or reference |
|---|---|---|---|
| Tasks | `TODO.md` | `gh` for GitHub Issues; `todos` when a project board drives readiness | [gh](../skill/recipes/tasks-gh.md) (label flow untrialled), [todos](../skill/recipes/tasks-todos.md) |
| Pull requests | Off | GitHub when changes must reach the integration branch through PRs | [GitHub](../skill/recipes/pull-requests-github.md) |
| Review | Fast: the reviewer's full own review | Deep with codegenie for an additional review of committed changes | [codegenie](../skill/recipes/review-codegenie.md) |
| Notes | Off | Enable the built-in convention with `rg` for working notes, research and decisions | [Notes convention](../skill/references/notes.md) |
| Specs | Off | Keep the project's specification process | no tested recipe yet |
| Browser | Off | Use the project's browser tool for UI work | no tested recipe yet |

With pull requests enabled, a task flows like this:

1. The owner marks an item ready.
2. The operator assigns it with scope and acceptance criteria.
3. A developer implements and tests it.
4. The reviewer checks the change; the developer fixes findings.
5. The operator pushes the approved change; CI and head review establish readiness.
6. An authorized person or operator squash-merges it; the tracker closes after confirmation.

## The team

| Member | Responsibility |
|---|---|
| Operator | Your current agent coordinates, owns the tracker, assigns work and integrates reviewed changes. |
| @lead-dev | Plans and builds changes across layers and tests how they work together. |
| @reviewer | Checks the exact change against its criteria and reports findings. |

This is the Small starting point. Standard adds an architect to plan. Elite has two architects, two developers and a PM who owns tracker writes. A project with screens adds a frontend developer, a designer on Standard and Elite, and QA on Elite. Add a researcher when a decision needs research, and a dev for well-specified tickets on a cheaper model. [Team starting points](../skill/references/cmd_setup.md#team-starting-points) · [Role descriptions](../skill/roles/)

## Commands

Use these in the Claude Code operator conversation. For another harness, use its spelling of the skill command. [Operator harnesses](getting-started.md#operator-harnesses)

| Command | What it does |
|---|---|
| `/factory` | Reads the current state and chooses the next step. |
| `/factory setup` | Forms or changes the team and project brief. |
| `/factory up` | Starts or resumes members and briefs those launched. To apply changed settings, stop the member, then start it again. |
| `/factory down` | Stops configured members so they can resume later. Pass names to stop selected members. |
| `/factory status` | Shows member state, pending messages, the keeper and the operator. |
| `/factory inbox` | Rereads recent messages addressed to you and their outcomes. |
| `/factory brief` | Previews or resends the team brief. |
| `/factory say` | Lets the operator send one message to one or more teammates. With `--replaces N`, the new message replaces message N: a copy still waiting is never delivered. |
| `/factory drop N` | Drops the copies of message N that are still waiting. |
| `/factory cancel NAME` | Asks a member to stop its current task: holds what is sent to it, presses its stop key if it is working (that may not end the turn; the command says), and asks it to report and wait. `/factory release NAME` ends the hold. |

Members send messages with the standalone command `factory.py say NAME --file <path>`.

## Qualification

[Release candidate](qualification/release-candidate.md): the six harnesses in both roles, native discovery, cross cases and the proposed release notes. Each harness has its own report in [qualification](qualification/).
