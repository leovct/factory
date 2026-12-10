# Setup

- **The project already has a formation or sample:** keep the local roster, or use the project sample if there is no local formation. `factory.py init` copies the sample when it creates `factory.toml`. Apply only the changes the owner requests and reconcile the local `[operator]` fields for this session. Confirm the worktree branch prefix if `init` reports a `user` set by the sample.
- **There is no formation or sample:** follow the steps below in order. Keep any existing `FACTORY.md` unless the owner asks to change it.

Infer what the repo already answers and ask only for the rest.

1. **Team shape.** Offer Small, Standard, Elite or a custom team from the starting points below, with a recommendation for their work. Honor a formation the owner already chose.
2. **Screens.** "Will people use graphical screens or an interactive terminal screen?" Infer the answer from the repo when it is clear, and ask otherwise. A yes adds the members under "With screens".
3. **Research.** "Is there a decision you'd like research to inform?" A yes adds a researcher, and the answer becomes its first job.
4. **Done.** "What proves the work is done?" Record the test, lint and type-check commands and one end-to-end check under `## Project` in `FACTORY.md`. They are the team's shared definition of done, and the checks its Workflow section asks for.
5. **Harnesses.** Say "checking which harnesses are installed", then run `factory.py harnesses --list-only`. It reads PATH and runs no harness. Show the installed harnesses with any missing-harness fixes, and ask which of them the team may use; reuse a choice the owner already gave. Then run `factory.py harnesses NAME ...` with only those names. Never run a harness the owner has not chosen.
6. **Models.** Suggest a harness, model and thinking level for each role from the favourites at the top of the [formation template](../templates/factory.toml): the first that step 5 reported available, under the model-family rule below. A single harness for the whole team is fine when the owner wants it. When the chosen harnesses cannot meet the rule, say so and ask. `[operator]` keeps this pane's own harness and model: its favourites line is advice for the owner, not a change setup makes.
7. Ask in one round only for what is still missing: project scope, tracker and ready rules, any read-only ready check and its command, notes and a private notes folder, any spec, browser or review tool, and whether work reaches the main branch through pull requests. The skill's `recipes/` hold tested choices for the optional sections. Propose one when its check passes, name the alternative and keep a tracker or tool the project already uses. For tasks, propose `gh` when the remote is GitHub, its check passes and the owner confirms issue-write permission. Otherwise propose `TODO.md`. Use `todos` for a GitHub project board.
8. Show name, role, harness, model, thinking and project responsibility. Adjust the member roster until agreed.

## Team starting points

| Starting point | Core | With screens | Optional |
|---|---|---|---|
| **Small** | operator, lead-dev, reviewer | frontend-dev | researcher |
| **Standard** | operator, architect, lead-dev, reviewer | frontend-dev, designer | researcher; pm when the tracker is shared or two developers run at once |
| **Elite** | operator, architect, architect-2, lead-dev, lead-dev-2, reviewer, pm | frontend-dev, designer, qa | researcher; reviewer-2 for work that could lose data or touch security |

The owner can change any role, count, harness or model. The stock [formation template](../templates/factory.toml) starts Small and holds every other member's table, commented. `init` uses it when the project has no sample.

- **Small:** the lead-dev plans and builds. For non-trivial work it writes a short plan first, and the reviewer checks it once.
- **The tracker:** the operator keeps it on Small and Standard. With a pm, the pm owns tracker writes and the operator still assigns and integrates work.
- **Model families:** a family is one vendor's models, such as Claude, GPT, Gemini or GLM. architect-2 is from a different family than architect, and a reviewer from a different family than every developer whose work it checks: a second family catches different mistakes. The family is the model's, whichever harness runs it. So Elite starts with both lead-devs on one family and the reviewer on another.
- **Worktrees:** on Standard and Elite, every developer (lead-dev and frontend-dev) and architect gets `worktree = true`. On Small the members share the main checkout unless the owner asks for worktrees.
- frontend-dev, designer and qa work through the product's real interface: a browser tool for a web app, the terminal for a CLI or TUI, a simulator or desktop tool for mobile and desktop. A researcher needs web search and page fetching. Verify the tool is available, or ask, before assigning that work.
- Use the role's thinking default unless the task warrants another supported level. An `agy` member defaults to `gemini-4-neon` at `high`. Choose another family and `thinking`, or an exact ID from `agy models` such as `gemini-4-neon-low`. The highest Claude/Codex levels are refused by `harnesses.toml`.
- Default permissions are full: explain the safe-machine assumption (Permissions, below). Use guarded if the user requests it.

## Write and validate

Run `factory.py init`. It writes what is missing (`FACTORY.md`, `factory.toml.sample`, your `factory.toml`), replaces nothing, and adds `factory.toml` to `.gitignore`.

Edit `factory.toml`, your formation:

- Keep the chosen members, each with a harness and project-specific `notes`. Set the model explicitly unless using the agy default. `up` starts every member in it; there are no named rosters.
- Use `worktree = true` for an architect, which commits as it needs, and for every developer on Standard and Elite: two agents committing in one checkout get in each other's way. Each starts on `<user>/<member>` (for example `peter/lead-dev`) in a stable checkout. A string `worktree = "<branch>"` pins the branch. `user` is a top-level key above `[operator]` and defaults to the system user name; set it when that name is generic (`root`, `ubuntu`).
- For each ticket, give the reusable-worktree developer a new branch name and full base commit. After confirming a clean tree and no Git operation in progress, they run `git switch --no-track --no-overwrite-ignore -c <branch> <base-sha>` in their worktree and verify the branch and HEAD. Follow the [ticket handoff](leading.md#assign-a-ticket-in-a-reusable-worktree).
- In `[operator]`, record this pane’s harness and its known model and thinking level. Omit any model or thinking value you cannot verify. The name `factory` is reserved for keeper notes.
- If the owner wants a ready check, set `ready_check` as a top-level key in their local `factory.toml`, above `[operator]`. Use the command for `TODO.md` in the template, or the [todos](../recipes/tasks-todos.md#ready-check) or [gh](../recipes/tasks-gh.md#ready-check) recipe. The command runs only while the team is quiet. Keep the command in the local formation. Leave the template example commented.

Edit `FACTORY.md`, the shared brief, as plain Markdown without comments. Paste the chosen recipe's section and fill the names in capitals; names in angle brackets stay for members. Write it by role ("the operator", never an @name), so it holds for any person's formation:

- `## Project`: what, for whom, stack, and the checks that prove work is done: the test, lint and type-check commands and one end-to-end check. Detailed tasks go in messages.
- `## Tasks`: where tasks and bugs are tracked and with what tool, in words a member can act on (a repo file, GitHub Issues with `gh`, Linear, another CLI). A file suits one person; several people on the repo need a shared tool, with the person's name next to the member's in an item's owner (`peter/lead-dev`). pm owns the tracker when present; otherwise you track tasks. Say what marks an item ready to start and who sets it. With `TODO.md` as the tracker and none in the repo, copy the skill's `templates/TODO.md` to the repo root.
- `## Workflow`: short. Review and integration rules. The [workflow template](../templates/FACTORY.md#workflow) gives the review levels for each ticket. See [Leading the team](leading.md) for separate reviews. Who commits follows from each member's checkout and is in its standing instructions: do not restate it, and where the project's workflow has to name it, as with pull requests, never contradict it. Keep or change its defaults: one item at a time, one writing task per shared checkout, two review rounds.
- `## Notes`: `Disabled.`, or the location and the folders the user chose, for example "Enabled in `notes/`: `activity/` (the team's working notes), `research/` (findings the owner asked for), `discussions/` (records of meetings and their decisions). Follow the factory notes convention; search with rg." Name the project's search tool instead of rg if it has one. You may recommend notes; never enable them unasked, and on a rerun keep what is there. With notes enabled, ask whether the person keeps private notes for their team to read. If so, add to the section "`notes/private/` holds each person's own notes, ignored by Git. That person's team may read and search it, under the private-folder rule of the notes convention."; add `/notes/private/` to `.gitignore`; and check that `git check-ignore -q notes/private/x` succeeds and `git ls-files notes/private` prints nothing.
- `## Review`: only when the project uses a review CLI for the deep lane. `## Pull requests`: only when work reaches the integration branch through pull requests. Each stands alone: a project may have either without the other. After its check passes, follow the recipe ([recipes/review-codegenie.md](../recipes/review-codegenie.md), [recipes/pull-requests-github.md](../recipes/pull-requests-github.md)): its setup directions as well as its pasteable section. For another tool or forge, write the same section in its own words, with a counterpart for every direction and line of the recipe and one cheap check command. Record the user's permissions for the operator to publish and merge. Worktree developers may publish only their own assigned ticket branches and PRs. Make the Workflow section's integration rule match.
- `## Specs` (how specifications are written and where they live) and `## Browser` (the browser tool for UI work and QA): only for a tool the project uses, in that tool's own words: where, which tool, how to learn it, one cheap check command. Run the check before you write the section.

When the formation should be the project's suggestion, copy `factory.toml` to `factory.toml.sample` and make the copy portable: omit the operator’s `harness`, `model` and `thinking`, along with `user`, `worktree_dir`, `claude_config_dir`, active ready-check settings and any worktree branch or path that carries a person’s name.

Run `factory.py check`. Resolve each failure without substituting unapproved models or harnesses; unknown Claude IDs only warn. If the check warns about `draft_wait`, tell the owner to set `draft_wait = 600` or more in the file it names. The owner edits the hc config. Preview with `factory.py brief`, show the result, and commit `FACTORY.md` and `factory.toml.sample` when authorized; never `factory.toml`.

Before launching agy in an untrusted workspace, have the owner [back up agy's trust settings](https://github.com/pkieltyka/factory/blob/master/docs/getting-started.md#back-up-agy-trust-settings). Then run `/factory up`. To leave a researcher or designer stopped until its first job, name the other members, for example `/factory up lead-dev reviewer`.

## Permissions

- Members default to `full`, intended for a safe sandbox/VM. Claude uses bypass-permissions while retaining inherited sandbox settings; Codex disables approvals and its sandbox; pi/omp/OpenCode allow unattended commands. `guarded` uses Claude auto mode or Codex's workspace sandbox with automatic review; it changes nothing for the others.
- Factory has no guarded mode for agy. Both permission levels use `--mode accept-edits` and the session-only `always-proceed` preset without a sandbox. In agy 1.5.12 a command matching an explicit Ask rule ran without approval, and a command matching Deny was blocked.
- Full Claude members can reach the hc socket inside an inherited sandbox. Guarded exempts standalone `factory.py say` and `factory.py inbox`. Unknown startup questions and higher-level policy can still block.
- If a trust prompt remains, ask the owner to answer it in the member's pane. Do not press keys there. For agy, [check the saved trust settings](https://github.com/pkieltyka/factory/blob/master/docs/getting-started.md#launch) after the owner accepts. Then run the printed `brief --send NAME` command.
