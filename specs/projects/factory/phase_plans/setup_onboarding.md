---
status: draft
---

# Setup onboarding: starting points, questions and model suggestions (#333)

Builds on #334 (PR head `bdae759` on `peter/334-roles`), whose eight role names this uses. Every "before" text below is the file as #334 leaves it. Docs, one template, one harness fact and tests: `skill/scripts/factory.py` does not change.

Round 2. architect-2's round 1 (message 363) and the operator's decisions (messages 362, 364 and 366) are folded in: the owner chooses the harnesses before any is probed, the model-family rule covers every developer a reviewer checks, frontend-dev is in the worktree default, and the README links to the template in place of its own table.

## Decision

- **`skill/references/cmd_setup.md`:** its top, from "# Setup" down to "## Write and validate", is replaced. It asks the issue's six questions in order, keeps the remaining questions as a seventh step, and gives the starting points as a table of members. In step 5 the owner says which installed harnesses the team may use before any of them is run (#315).
- **`skill/templates/factory.toml`:** it holds the favourite models by role as a comment block in a fixed form, and a table for every member of every starting point. Small is live and the rest are commented.
- **Setup still runs on what exists:** `factory.py harnesses --list-only` reads PATH only, and `factory.py harnesses NAME ...` checks only the named harnesses (#315). Nothing new is needed in the script.
- **Tests keep the two files honest:** the template's tables load and match the favourites, every favourite is a model `harnesses.toml` knows, and the guide's questions and table are pinned.

## Decisions

Settled by the operator (messages 362 and 364):

1. **The designer's favourites** are Claude Opus high, then Codex Sol high, as frontend-dev's.
2. **The model-family rule applies to the member actually checked.** A family is one vendor's models, judged by the model and not the harness. architect-2 differs from architect, and a reviewer differs from every developer whose work it checks. So Elite starts with both lead-devs on Claude Opus high and the reviewer on Codex Luna; lead-dev-2 may be agy Neon high when agy is installed. When the chosen harnesses cannot meet the rule, setup says so and asks.
3. **The definition of done goes under `## Project` in `FACTORY.md`**, not in a new section. #335's Workflow table stays the only lifecycle.
4. **The stock Small formation changes to the first favourites**: lead-dev from Codex `gpt-6-astra` high to Claude `claude-opus-5-5` high, since a Small lead-dev also plans, and the reviewer from Luna high to Luna medium.
5. **`gpt-6.1-terra` joins Codex's recommended models in `skill/harnesses.toml`.** It is the pm's first favourite and this team's reviewer runs it today.
6. **"opencode DeepSeek 4.1" stays out of the favourites until its ID is confirmed**, and the template says so in one "Pending" line. Adding it later is one ID in `harnesses.toml` and one entry in the template.
7. **The README links to the template** and no longer carries its own table of favourite models.

## `skill/references/cmd_setup.md`

Replace everything above "## Write and validate" with:

````markdown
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
````

- The first bullet, the recipes sentence in step 7, and the last three bullets (the real interface, thinking, permissions) are today's text, unchanged.
- Dropped, because the table and the rules above replace them: "A reviewer from a different model family can catch different mistakes.", "Separate developers' worktrees when parallel changes could collide. Otherwise they share the main checkout.", and the paragraph on adding a separate PM.

Two more lines change further down, in "Write and validate":

```diff
-- Use `worktree = true` for an architect, which commits as it needs, and for developers who work in parallel: two agents committing in one checkout get in each other's way.
+- Use `worktree = true` for an architect, which commits as it needs, and for every developer on Standard and Elite: two agents committing in one checkout get in each other's way.
-- `## Project`: what, for whom, stack. Detailed tasks go in messages.
+- `## Project`: what, for whom, stack, and the checks that prove work is done: the test, lint and type-check commands and one end-to-end check. Detailed tasks go in messages.
```

## `skill/templates/factory.toml` (the whole file)

````toml
# Your formation: the operator and the members, each on its own harness and model. The operator is the lead
# agent; you, the user, are the owner who directs it. This file is yours and is not committed;
# factory.toml.sample is the project's suggestion. All roles are in the skill's roles/.
# This is the Small starting point. The tables for Standard, Elite and the optional members follow it, commented:
# uncomment the ones your team has. See the setup guide for what each starting point is for.
# A member needs harness + model; thinking defaults to its role's. Optional per member: role (for numbered
# names), notes (what it owns here), permissions, args (native flags), disabled (true: the member stays in this file
# and is off the team), worktree (true: a stable checkout starting on <user>/<name>; a string pins its named branch).
# The first member of a role has the role's name. Further members use -2, -3, ... A name never changes.
# For a second developer use [members.lead-dev-2] with role = "lead-dev".
# Developers and architects using worktree = true can change local branches in that checkout.
# With worktree = true, the operator gives the developer a ticket branch and full base commit.
# With a clean tree and no Git operation in progress, run:
# git switch --no-track --no-overwrite-ignore -c <branch> <base-sha>
# Verify the branch and HEAD before working. See the leading guide for the ticket handoff.

# user = "peter"          # the first part of your worktree branches (peter/lead-dev); default: your system user
#                         # name. A top-level key: it goes here, above [operator]. Leave it out of factory.toml.sample.
# permissions = "guarded" # default "full": members never stop for approval, which assumes a safe machine.
#                         # guarded keeps Claude Code and Codex behind their own guard. See Permissions in the factory skill's references/cmd_setup.md.
# worktree_dir = "../<repo>.worktrees"

# quiet_grace = 120       # seconds before a quiet note (30 or more)
# ready_check = "items=$(awk '/^## / { ready = ($0 == \"## Ready\") } ready && /^- \\[ \\] \\([0-9]+\\)/ { print }' TODO.md) || exit 2; [ -n \"$items\" ] || exit 1; printf '%s\\n' \"$items\""
# Optional read-only command in your local factory.toml. Exit 0 with output means ready work.
# Exit 1 or exit 0 with empty output means none. Other exits mean unknown.
# ready_check_every = 300 # seconds between ready checks (60 or more)

# Favourite models by role, best first, as `harness model thinking`. Setup suggests the first whose harness is
# installed. architect-2 is from a different model family than architect, and a reviewer from a different one
# than every developer it checks. If a harness no longer offers an ID, take the newest of that family from
# `factory.py harnesses NAME`.
#   operator: claude claude-opus-5-5 medium | codex gpt-6.2-sol medium
#   architect: claude claude-fable-5-2 high | codex gpt-6.2-astra high | agy gemini-4-neon high
#   lead-dev: claude claude-opus-5-5 high | codex gpt-6.2-sol high | agy gemini-4-neon high
#     | pi z-ai/glm-5.3-flash | pi deepseek/deepseek-v4.1-flash-1017 | omp z-ai/glm-5.3-flash
#     | omp deepseek/deepseek-v4.1-flash-1017 | opencode openrouter/z-ai/glm-5.3-flash
#   lead-dev-2: claude claude-opus-5-5 high | agy gemini-4-neon high
#   frontend-dev: claude claude-opus-5-5 high | codex gpt-6.2-sol high
#   designer: claude claude-opus-5-5 high | codex gpt-6.2-sol high
#   reviewer: codex gpt-6-luna medium | claude claude-opus-5-5 high
#   reviewer-2: codex gpt-6.2-sol medium
#   researcher: claude claude-fable-5-2 high | codex gpt-6.2-astra high | agy gemini-4-neon high
#   pm: codex gpt-6.1-terra high | claude claude-opus-5-5 medium
#   qa: claude claude-opus-5-5 medium
# The flash models suit a lead-dev whose plans come from an architect: not a Small team's only lead-dev, who also
# plans. The Codex reviewer pairs with a review tool such as codegenie, the Claude one with a review skill.
# Pending until its opencode ID is confirmed: DeepSeek 4.1 on opencode, for lead-dev and pm.

[operator]
name = "operator"   # the operator agent's @name and pane title; fixed while the team runs
# Setup records this session’s harness, model and thinking in your local factory.toml.
notes = "Coordinates the team, assigns tasks and integrates reviewed work. Keeps the tracker when there is no PM."

# Small: the lead-dev plans and builds, and the reviewer checks its plan once.
[members.lead-dev]
harness = "claude"
model = "claude-opus-5-5"
thinking = "high"
# worktree = true         # Standard and Elite: every developer and architect has its own worktree

[members.reviewer]
harness = "codex"
model = "gpt-6-luna"
thinking = "medium"

# Standard adds an architect. An architect commits as it needs, so give it its own worktree: two agents
# committing in one checkout get in each other's way.
# [members.architect]
# harness = "claude"
# model = "claude-fable-5-2"
# thinking = "high"
# worktree = true

# Elite adds a second architect, a second developer and a PM. With a PM, the PM owns tracker writes. Both
# developers are on one family, so the reviewer differs from each of them.
# [members.architect-2]
# role = "architect"
# harness = "codex"
# model = "gpt-6.2-astra"
# thinking = "high"
# worktree = true

# [members.lead-dev-2]
# role = "lead-dev"
# harness = "claude"
# model = "claude-opus-5-5"
# thinking = "high"
# worktree = true

# On Standard, add the PM when the tracker is shared or two developers run at once.
# [members.pm]
# harness = "codex"
# model = "gpt-6.1-terra"
# thinking = "high"

# When people will use graphical screens or an interactive terminal screen: a frontend developer on any team,
# a designer on Standard and Elite, and QA on Elite. On Standard and Elite, add worktree = true to frontend-dev
# as to lead-dev.
# [members.frontend-dev]
# harness = "claude"
# model = "claude-opus-5-5"
# thinking = "high"

# [members.designer]
# harness = "claude"
# model = "claude-opus-5-5"
# thinking = "high"

# [members.qa]
# harness = "claude"
# model = "claude-opus-5-5"
# thinking = "medium"

# Optional on any team: a researcher, when a decision needs research. Start it when its first job arrives.
# [members.researcher]
# harness = "claude"
# model = "claude-fable-5-2"
# thinking = "high"

# Optional on Elite: a second reviewer for work that could lose data or touch security.
# [members.reviewer-2]
# role = "reviewer"
# harness = "codex"
# model = "gpt-6.2-sol"
# thinking = "medium"
````

- **The favourites block has a fixed form**, which the tests parse: `#   ROLE: harness model [thinking] | ...`, with a continuation line starting `#     |`. A missing thinking level means the role's default.
- **Each table is a first favourite.** architect-2 takes the architect's second, which puts it on another family. lead-dev-2 has its own line, so that both developers stay on a family the reviewer is not on.
- **A favourite is not always allowed.** frontend-dev's and lead-dev's lists include Codex Sol, which setup may suggest only when the reviewer is not on GPT. Step 6 applies the rule; the list only gives the order.
- **`# worktree = true` under lead-dev** is the one line a Standard or Elite owner uncomments in a live table. The comment above frontend-dev's table says to add the same line there.
- `init` copies this file when a project has no sample, so the block also reaches the owner's own `factory.toml` as a reference.

## `skill/harnesses.toml`

```diff
 [codex]
-models = ["gpt-6.2-astra", "gpt-6.2-sol", "gpt-6-astra", "gpt-6.1-sol", "gpt-6-luna", "gpt-6-sol"]
+models = ["gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6-astra", "gpt-6.1-sol", "gpt-6-luna", "gpt-6-sol"]
```

## Other docs

| File | Edit |
|---|---|
| `README.md`, the starting-points sentence | "**Elite** has two architects and two developers, with an optional second reviewer. Any team can add a PM for more tracker work." becomes "**Elite** has two architects, two developers and a PM. A project with screens adds a frontend developer, then a designer and QA on the larger teams, and any team can add a researcher." |
| `README.md`, "Mix model families by role." | The sentence "A favourite setup:" and the four-row table under it are replaced by: "Setup suggests a model for each role from a list of favourites at the top of the [formation template](skill/templates/factory.toml): for example a Claude Fable architect with a Codex Astra second architect, Claude Opus developers and a Codex Luna reviewer." The paragraph after it ("Or run GLM 5.3 as a pi member, ...") stays. |
| `docs/README.md`, under "The team" | "Elite has two architects and two developers, with an optional second reviewer. Add a PM to own tracker writes for a larger board or several projects. Add other roles as the work requires." becomes "Elite has two architects, two developers and a PM who owns tracker writes. A project with screens adds a frontend developer, a designer on Standard and Elite, and QA on Elite. Add a researcher when a decision needs research." |
| `docs/getting-started.md`, "Form the team" | After "Setup can use your existing team or offer Small, Standard and Elite for you to tailor." add: "It asks whether people will use screens, whether a decision needs research and what proves the work is done. Then it checks which harnesses are installed and suggests a model for each role." |

`skill/templates/FACTORY.md` does not change: `## Project` is empty there and setup fills it.

## Tests (`tests/test_factory.py`)

One existing test changes with the template: `ConfigTests.test_template_is_consistent` pins lead-dev's model, now `"claude-opus-5-5"`.

New, in `SkillTextTests` above `test_template_formation_has_no_active_autonomy_key`:

```python
    def template_formation(self):
        """The stock formation with every commented member table uncommented, and its favourites by role."""
        text = (factory.SKILL / "templates/factory.toml").read_text()
        table = r"\[members\.[a-z0-9-]+\]|(?:role|harness|model|thinking) = \".*\"|worktree = true"
        members = tomllib.loads(re.sub(rf"(?m)^# ({table})$", r"\1", text))["members"]
        block = text.split("# Favourite models by role", 1)[1].split("\n\n", 1)[0]
        joined = re.sub(r"\n#     \|", " |", block)                 # a role's list may run over several lines
        favourites = {role: [choice.split() for choice in choices.split(" | ")]
                      for role, choices in re.findall(r"(?m)^#   ([a-z0-9-]+): (.+)$", joined)}
        return members, favourites

    def test_template_holds_every_starting_point(self):
        """#333: Small is live, and the tables for Standard, Elite, screens and the optional members load."""
        live = tomllib.loads((factory.SKILL / "templates/factory.toml").read_text())["members"]
        self.assertEqual(list(live), ["lead-dev", "reviewer"])
        members, favourites = self.template_formation()
        self.assertEqual(set(members), {"lead-dev", "reviewer", "architect", "architect-2", "lead-dev-2", "pm",
                                        "frontend-dev", "designer", "qa", "researcher", "reviewer-2"})
        with Env(formation(members)) as e:
            cfg = factory.Config(e.repo)
            self.assertEqual(set(cfg.members), set(members))
            for name in ("lead-dev", "frontend-dev"):                    # Small: the shared checkout
                self.assertFalse(factory.plan(cfg, name)["reusable"], name)
        for name in ("lead-dev", "frontend-dev"):                        # Standard and Elite, as its comments say
            self.assertNotIn("worktree", members[name])
            members[name]["worktree"] = True
        template = (factory.SKILL / "templates/factory.toml").read_text()
        self.assertIn("\n# worktree = true         # Standard and Elite:", template.split("[members.reviewer]")[0])
        self.assertIn("add worktree = true to frontend-dev\n# as to lead-dev.", template)
        with Env(formation(members)) as e:
            cfg = factory.Config(e.repo)
            for name in ("architect", "architect-2", "lead-dev", "lead-dev-2", "frontend-dev"):
                self.assertTrue(factory.plan(cfg, name)["reusable"], name)
        for name, m in members.items():      # each table is a first favourite; architect-2 is its role's second
            expected = (favourites["architect"][1] if name == "architect-2"
                        else favourites[name if name in favourites else m["role"]][0])
            self.assertEqual([m["harness"], m["model"], m["thinking"]], expected, name)
        def family(name):                                # the model's vendor, whichever harness runs it
            return re.fullmatch(r"(?:[a-z0-9-]+/)*([a-z]+)[-0-9.].*", members[name]["model"])[1]
        self.assertEqual([family(n) for n in ("architect", "lead-dev", "reviewer")], ["claude", "claude", "gpt"])
        self.assertNotEqual(family("architect"), family("architect-2"))  # the model-family rule
        for reviewer in ("reviewer", "reviewer-2"):                      # against every developer it checks
            for developer in ("lead-dev", "lead-dev-2", "frontend-dev"):
                self.assertNotEqual(family(reviewer), family(developer), (reviewer, developer))
        self.assertIn("a reviewer from a different family than every developer whose work it checks",
                      (factory.SKILL / "references/cmd_setup.md").read_text())

    def test_template_favourites_are_models_factory_knows(self):
        _, favourites = self.template_formation()
        roles = {p.stem for p in (factory.SKILL / "roles").glob("*.md")}
        self.assertEqual(set(favourites), roles | {"operator", "lead-dev-2", "reviewer-2"})
        for role, choices in favourites.items():
            for harness, model, *thinking in choices:
                with self.subTest(role=role, harness=harness, model=model):
                    self.assertIn(model, factory.TABLE[harness]["models"])
                    self.assertLessEqual(len(thinking), 1)
                    self.assertLessEqual(set(thinking), {"low", "medium", "high"})

    def test_setup_asks_its_questions_in_order(self):
        setup = (factory.SKILL / "references/cmd_setup.md").read_text()
        steps = ["1. **Team shape.**", '"Will people use graphical screens or an interactive terminal screen?"',
                 '"Is there a decision you\'d like research to inform?"', '"What proves the work is done?"',
                 'Say "checking which harnesses are installed", then run `factory.py harnesses --list-only`',
                 "ask which of them the team may use",                 # #315: the owner chooses before any probe
                 "Then run `factory.py harnesses NAME ...` with only those names",
                 "from the favourites at the top of the [formation template](../templates/factory.toml)"]
        self.assertIn("Never run a harness the owner has not chosen.", setup)
        self.assertEqual(sorted(steps, key=setup.index), steps)
        rows = dict(re.findall(r"(?m)^\| \*\*(Small|Standard|Elite)\*\* \| (.+) \|$", setup))
        self.assertEqual(rows, {
            "Small": "operator, lead-dev, reviewer | frontend-dev | researcher",
            "Standard": "operator, architect, lead-dev, reviewer | frontend-dev, designer | researcher; pm when the"
                        " tracker is shared or two developers run at once",
            "Elite": "operator, architect, architect-2, lead-dev, lead-dev-2, reviewer, pm | frontend-dev, designer, qa"
                     " | researcher; reviewer-2 for work that could lose data or touch security"})
```

- `test_template_holds_every_starting_point`:
  - Small is the live team, and all eleven tables load as one formation.
  - As shipped, lead-dev and frontend-dev share the main checkout (Small). With `worktree = true` added to both, as the template's two comments say, both developers, lead-dev-2 and the two architects get reusable worktrees (Standard and Elite).
  - Each table is the favourite the note above says.
  - The model-family rule holds by model identity: architect-2 differs from architect, and each of reviewer and reviewer-2 differs from each of lead-dev, lead-dev-2 and frontend-dev. The guide carries the rule's sentence.
- `test_template_favourites_are_models_factory_knows`: every role file, the operator, lead-dev-2 and reviewer-2 have a line, and every entry names a harness and a model in `harnesses.toml`. A favourite that goes stale there fails this test.
- `test_setup_asks_its_questions_in_order`: the questions appear in the guide in the issue's order, the owner is asked which harnesses the team may use before the line that probes them, and the three rows of the starting-points table are exactly the issue's.

## Steps

1. Rebase on master once #334 is merged.
2. `harnesses.toml`, then the template.
3. `cmd_setup.md`, then the other docs.
4. The tests.
5. The full suite on fake `hc` and with `FACTORY_TEST_HC=real`, ruff, and `python3 tests/qa.py run --fake`.

## Verified

On a scratch export of `6026101` with #334's change and all of the above applied: ruff F/E9 passes on `tests/test_factory.py`, and the full fake-`hc` suite (842 tests with the three new ones) has only the three failures an untouched export has, all from the export not being a Git checkout. That run includes the round 2 changes. Not run: the real-`hc` suite and the QA gate.

## Risks and gaps

- **Setup is instructions an agent follows.** No code asks the questions or applies the model-family rule; the tests pin the text and the template, not an operator's behaviour. Whether a real setup follows the order shows only in use.
- **The favourites are a snapshot.** A new model family or a renamed ID needs the template and `harnesses.toml` edited together; the test catches one without the other. The template tells setup to take the newest of a family when an ID is gone.
- **A project with its own `factory.toml.sample` never sees the template.** `init` copies the sample, so setup reads the favourites from the skill's template by its path, as step 6 says.
- **The review-tool pairings** (the Codex reviewer with codegenie, the Claude one with a review skill) are one comment line. Setup's step 7 still asks about a review tool.
- **This repo's own `factory.toml.sample`** is the project's suggestion and is not changed here.
- No QA row: this is a feature, not a QA finding.
