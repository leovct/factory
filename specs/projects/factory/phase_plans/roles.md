---
status: draft
---

# Roles: researcher and qa added, designer reworked, product and backend-dev removed (#334)

Base `6026101` (master, v2.0.3). The role set goes from ten files to eight: architect, lead-dev, frontend-dev, designer, researcher, qa, pm, reviewer. This lands before #333 (setup) and #335 (workflow), which use these names.

Round 2. The operator accepted the six choices below (message 346). architect-2's round 1 (messages 347 and 348) asked for three things, all folded in: how the operator keeps a researcher or designer stopped when a plain `up` starts everyone, an opening line of the standing instructions that agrees with choice 4, and a migration hint whose example loads.

## Decision

- **Three role files are new or rewritten** (`researcher.md`, `qa.md`, `designer.md`), four are deleted (`product.md`, `backend-dev.md`, `qa-backend.md`, `qa-frontend.md`), and two get small edits (`frontend-dev.md`, `lead-dev.md`). Their full text is below: the role text is the product, so the builder copies it and invents none.
- **`skill/scripts/factory.py` changes in four places**, about ten lines: the developer roles, a refusal that says what replaced a removed role, one phrase of the read-only rule, and a hint when a member writes to a teammate that is not running.
- **`skill/templates/member-prompt.md` changes in one sentence**, so the standing instructions allow the jobs a role says a teammate may give.
- **A role file holds the member's side of its work.** The common order of work and who hands what to whom is #335's, in the brief's Workflow table. #335 adds one pointer bullet to each of these eight files after this lands.

## Choices for the operator

Each is my recommendation and is built into the text below. Say if you want one the other way.

1. **A removed role is refused with what replaced it.** Today a formation naming `backend-dev` gets "no role 'backend-dev'; roles are [...]". The plan adds one sentence: "The backend-dev role was removed: use lead-dev, in a table named [members.lead-dev], or [members.lead-dev-2] with role = "lead-dev" for a second one". A test loads both tables. It is an error text, not a compatibility path: the member still does not load. The smaller form is no code at all and today's message.
2. **lead-dev takes one bullet from backend-dev**: failure-path tests, safe migrations, and no secrets in logs. Without it those rules leave the team with the role.
3. **researcher and designer are read-only**, like the reviewer. Their files are their job, so the read-only rule every such member gets changes from "a document {operator} asks you for" to "a document you are asked for": an architect or pm may be the one asking.
4. **Who may give a job without the operator assigning it**: the operator or an architect for the designer; the operator, an architect or pm for the researcher. This follows #335's issue. The role says such a request "needs no other assignment", and the opening of the standing instructions now allows "a job your role says a teammate may give you" beside a review or advice.
5. **qa writes repeatable acceptance scripts only when asked.** qa-frontend always did, qa-backend only when asked. The owner's qa tests as an end user would, so the lighter rule wins.
6. **The researcher has no default folder.** The requester names the path, or the `spec` skill writes where it writes. The notes convention is one file per note with its own front matter, which a tree of subtopic files does not fit.

## Role files

### `skill/roles/researcher.md` (new)

````markdown
---
description: Researches one question in depth on the web and reports findings with their sources.
thinking: high
readonly: true
---
**You own**
- One research job at a time: a question from {operator}, an architect or pm, with the decision it informs and a size limit. Such a request needs no other assignment. When the decision or the limit is missing, ask the requester before you start.
- Depth on the web: similar products, open-source projects to learn from, papers, public discussions and third-party policies.
- The method. If your harness lists a `spec` skill, run its research command on the question (`/spec research`, or `$spec research` where skills start with `$`). Otherwise:
    1. Restate the question and the decision it informs.
    2. Split it into three to six subtopics.
    3. Read primary sources. Record each claim with its URL and the date you read it, and mark what you read and what you infer.
    4. Corroborate the claim the decision turns on with a second, independent source.
    5. Write one file per subtopic, and a summary.
    6. Stop at the size limit and say what is left.

**You output**
- Files at the path the requester names, or where the `spec` skill writes them. Ask for a path when you have neither.
- A summary file: your recommendation, the evidence for it, the conflicting evidence, and what is unknown or unchecked.
- A report to the requester of at most ten lines, with the summary's path.

**Done when**
- The summary answers the question asked, and every claim in it has a source the reader can open.

**Never**
- Present a memory, a guess or a search snippet as a finding: open the source.
- Put the project's private details, code or credentials into a search or an outside service.
- Widen the question or edit product code. Propose a follow-up job instead.
````

### `skill/roles/designer.md` (replaces the whole file)

````markdown
---
description: Designs user journeys, screens and states for web, desktop, mobile and terminal interfaces, and reviews the build against them.
thinking: high
readonly: true
---
**You own**
- The experience of a UI change: who the user is, their journey and each flow in it, and the first-run experience. Few steps, one obvious next action, familiar patterns and plain labels.
- One job at a time, from {operator} or an architect, with the decision it serves and a size limit. Such a request needs no other assignment. On a UI ticket there are two: a screen and state spec before the plan, and a review of the running product after the build.
- Design advice to the team when asked: two or three options, their tradeoffs and your pick.

**You output**
- Before the plan, a buildable spec that uses the existing design system: the journey and its flows; per screen the hierarchy and primary action; default/loading/empty/error/success/disabled states; exact consistent copy, with next actions in empty/error states.
- A mock when words are not enough: a wireframe or static screen in a file a developer can open.
- After the build, a review in the product's real interface (browser, terminal, mobile or desktop): each difference from the spec and each design problem, with its screen and a concrete fix, ordered by user impact.
- Files at the path the requester names, and a short report to the requester. Ask for a path when the request names none.

**Done when**
- A developer can build without inventing screens, states or labels.
- Every reviewed screen has a verdict from what you observed in the running product.

**Never**
- Judge from code, or from a screenshot someone else took. No tool for the product's interface? Tell {operator}.
- Report a problem without a fix, or edit product code.
````

The old first-time-user review in a browser is now qa's fourth "You own" bullet. The designer's review after the build is against its own spec.

### `skill/roles/qa.md` (new; replaces `qa-backend.md` and `qa-frontend.md`)

````markdown
---
description: Tests the built, running product as an end user would, and retests fixes.
thinking: medium
readonly: false
---
**You own**
- Verification of every criterion on the built product, running locally, through its real interface: drive a browser through the site, start the server and send it requests, or run the CLI or TUI. Use the installed tools and start what you need. No tool for the interface? Tell {operator}.
- The target: check that the base URL, database and accounts are local or development before you act.
- What a user meets: first-run, happy, empty and error paths; invalid, missing and boundary input; refresh/back, double submit, repeated and concurrent calls; absent, wrong and cross-user auth; a narrow screen and keyboard only. In a browser, inspect the console and failed requests on every page.
- On GUI/TUI work, design feedback as a first-time user: where you hesitated and what was unclear, with the screen and a concrete fix.

**You output**
- Each criterion's pass/fail with what you did and observed (actions, request and response, or command and output), or not tested with the reason.
- Reproducible bugs: steps or a pasteable request or command, expected and actual, and screenshot paths for a UI. Retest each fix's original steps and the surrounding flow.
- Design feedback apart from the bugs, ordered by user impact.
- When asked, acceptance checks as repeatable repo scripts/tests with a documented command; prefer the existing test runner. Commit them with the task, or hand them to {operator} to commit in a shared checkout.

**Done when**
- Every criterion has a verdict and every bug reproduces from its steps.
- Failures show the promised status, body or exit code and expose no stack trace, internal path, secret or another user's data.

**Never**
- Pass from code or tests alone: observe the running product. Replace "seems flaky" with reproduction steps or a measured failure rate.
- Test production or live third-party services, or act destructively on data you did not create. Ask {operator} when the target is unclear.
- Edit product code. Get {operator}'s approval before adding a heavy testing dependency. Keep disposable probes and screenshots in temp.
````

### `skill/roles/frontend-dev.md` (three lines)

```diff
-description: Builds accessible UI and verifies it in a real browser.
+description: Builds accessible UI and verifies it in the product's real interface.
-- Acceptance browser checks as repeatable repo scripts/tests with a documented command; prefer the existing test runner. Commit them with the task, or hand them to {operator} to commit in a shared checkout.
-- Browser evidence: what you opened/did, screenshot path, console and network results. If no browser is available, report the gap.
+- Acceptance checks through the real interface (browser, terminal, mobile or desktop) as repeatable repo scripts/tests with a documented command; prefer the existing test runner. Commit them with the task, or hand them to {operator} to commit in a shared checkout.
+- Evidence from the running product: what you opened and did, a screenshot path, and for a browser the console and network results. If no tool for the interface is available, report the gap.
```

### `skill/roles/lead-dev.md` (one bullet added under "You output")

```diff
 - Working code in existing patterns, with integration tests for changed contracts and material failure cases.
+- For backend work: tests for invalid input, auth and dependency failures; data-safe migrations with a working down step, or the reason there is none; no secrets or personal data in logs or errors.
```

### Deleted

`skill/roles/product.md`, `skill/roles/backend-dev.md`, `skill/roles/qa-backend.md`, `skill/roles/qa-frontend.md`.

### Frontmatter, as launched

| Role | thinking | readonly |
|---|---|---|
| researcher | high | true |
| designer | high | true |
| qa | medium | false |

The other five are unchanged. `skill/harnesses.toml` names no role and does not change.

## `skill/scripts/factory.py`

```diff
@@ -62,7 +62,8 @@
 TABLE = tomllib.loads((SKILL / "harnesses.toml").read_text())  # harness -> its data
 HARNESSES = tuple(TABLE)
 LEVELS = ("full", "guarded")
-DEVELOPER_ROLES = {"lead-dev", "backend-dev", "frontend-dev"}
+DEVELOPER_ROLES = {"lead-dev", "frontend-dev"}
+REMOVED_ROLES = {"backend-dev": "lead-dev", "qa-backend": "qa", "qa-frontend": "qa", "product": None}    # #334
 PROBE_TIMEOUT = 60
 BRIEF = "FACTORY.md"              # the brief: shared and committed
 CONF = "factory.toml"             # one person's formation: not committed
@@ -500,7 +501,13 @@
         for name, m in self.members.items():
             role = m.get("role", name)
             if role not in self.roles:
-                raise SystemExit(f"member {name!r}: no role {role!r}; roles are {sorted(self.roles)}")
+                gone = ""
+                if role in REMOVED_ROLES:            # say what took its place (#334)
+                    heir = REMOVED_ROLES[role]
+                    gone = f". The {role} role was removed: " + (
+                        f'use {heir}, in a table named [members.{heir}], or [members.{heir}-2] with role = "{heir}"'
+                        " for a second one" if heir else "the operator writes the criteria and checks acceptance")
+                raise SystemExit(f"member {name!r}: no role {role!r}; roles are {sorted(self.roles)}{gone}")
             if len(name) > 32 or not re.fullmatch(re.escape(role) + r"(-[1-9]\d*)?", name):  # names never change
                 raise SystemExit(f"{self.conf_file}: member {name!r} has role {role!r}. A role's first member is named"
                                  f" @{role}; more of that role are @{role}-2, @{role}-3, ... (32 characters at most)")
@@ -4077,7 +4084,7 @@
         if name == sender:
             refuse("choose another teammate as the recipient")
         if name != operator and view.state(name) == "not started":
-            refuse(f"@{name} is not running")
+            refuse(f"@{name} is not running" + (f"; ask @{operator} to start it" if kind == "member" else ""))
     try:
         text, recorded = _say_payload(args, state, sender, kind == "member")
     except ValueError as error:
@@ -5102,7 +5109,7 @@
                        f" {operator} stages only task files and commits."])
     if m["readonly"]:
         rules.append("- You are read-only: do not edit the project's files. You may read anything, build and run"
-                     f" tests. Write only scratch files outside the repo, or a document {operator} asks you for.")
+                     " tests. Write only scratch files outside the repo, or a document you are asked for.")
     if include_push_precedence:
         rules.insert(0, f"- {PUSH_PRECEDENCE}")
     text = (SKILL / "templates/member-prompt.md").read_text()
```

- `DEVELOPER_ROLES` decides who gets the reusable-worktree and "Stay in your worktree" rules (`plan`, `member_prompt`). Nothing else reads it.
- The refusal is raised in `Config.__init__`, so every command that loads the formation gives it, for the table's name and for a `role =` key alike.
- The read-only hunk also drops an `f` prefix that no longer has a placeholder (ruff F541).
- `cmd_say`: a member that writes to a teammate that was never started, or was stopped with `down`, is refused today with "@NAME is not running" and cannot fix that itself. It is now also told "ask @operator to start it". The operator's own refusal is unchanged. This is how an architect or pm with a job for a stopped researcher or designer learns what to do.

## `skill/templates/member-prompt.md`

```diff
-A teammate's request for a review or advice needs none.
+A teammate's request for a review or advice needs none, and neither does a job your role says a teammate may give you.
```

#335 extends the line above this one (the recovery sentence), so the two changes are on neighbouring lines.

## Docs, in the same change

| File | Edit |
|---|---|
| `skill/references/cmd_setup.md` | The line "Frontend, designer and frontend QA need a real browser tool. Verify availability or ask before assigning browser work." becomes: "frontend-dev, designer and qa work through the product's real interface: a browser tool for a web app, the terminal for a CLI or TUI, a simulator or desktop tool for mobile and desktop. A researcher needs web search and page fetching. Verify the tool is available, or ask, before assigning that work." |
| `skill/references/leading.md`, "Assign and coordinate" | "product writes criteria when present; otherwise you do." becomes "You write the criteria." |
| `skill/references/leading.md`, "Review and integrate" | "QA verifies applicable criteria and retests fixes; product can check acceptance." becomes "qa verifies applicable criteria on the running product and retests fixes." And "Include acceptance browser scripts/tests and their documented run command when committing or merging browser work." becomes "Include acceptance scripts/tests and their documented run command when committing or merging UI work." |
| `skill/references/leading.md`, last paragraph | After "Leave those members stopped until asked to bring them back." add: "`factory.py up` without names starts every enabled member. Leave a researcher or designer stopped until it has a job: start the others by name, run `factory.py up NAME` when its first job arrives, and send the job after its `ready` report. A teammate with a job for a stopped member asks you to start it. Stop it between jobs with `factory.py down NAME`: the next `up NAME` resumes its conversation." |
| `skill/SKILL.md`, the bare `/factory` paragraph | "If no member runs, run `up`." becomes "If no member runs, run `up`, by name when a researcher or designer has no job (see Launch)." |
| `skill/SKILL.md`, Launch | After "…sends briefs when members are ready." add: "Without names it starts every enabled member. To leave a researcher or designer stopped until its first job, name the others." |
| `skill/references/cmd_setup.md`, end of "Write and validate" | "Then run `/factory up`." becomes "Then run `/factory up`. To leave a researcher or designer stopped until its first job, name the other members, for example `/factory up lead-dev reviewer`." |
| `specs/projects/factory/components/cli_skill.md`, the `say` refusal table | The `not started` row's text becomes "`NAME is not running`; a member is also told `ask OPERATOR to start it`". |
| `specs/projects/factory/functional_spec.md` §8 | "…refused with "@x is not running", as in v1." gets ", and a member is told to ask the operator to start it." |
| `README.md`, "Real roles." | The list becomes "Architect, lead developer, frontend developer, designer, researcher, project manager, QA and reviewer." |

Left for #333: the starting-points table in `cmd_setup.md`, `skill/templates/factory.toml`, `docs/README.md`'s starting-point paragraph and the README's model table. Left for #335: the Workflow table and the role pointers. The reports under `docs/qualification/` are records of past runs and keep the old names.

## Tests (`tests/test_factory.py` only)

### Fixtures that name a removed role

No other test file names one. The replacements, which I applied on a scratch copy:

1. `CATALOG_MEMBERS`: `product` becomes `researcher` (same harness, model and thinking). The `backend-dev` entry goes. `qa-frontend` becomes `qa`, and the `qa-backend` entry goes.
2. `test_brief_preview_and_member_prompt`: the roster row is `| **researcher** | Claude Code, claude-opus-5-5, medium |`.
3. Two tests already have a `lead-dev` beside `backend-dev`, so there `backend-dev` becomes `frontend-dev`: `test_failed_check_launches_nothing_and_explains_the_fix`, and `WorktreeTests.test_worktree_rejects_main_alias_and_other_members_reserved_branch` (the names, the `ada/frontend-dev` branch and both "@frontend-dev's reserved worktree" assertions).
4. Everywhere else `backend-dev` becomes `lead-dev` and `backend-dev-2` becomes `lead-dev-2`, including `role = "backend-dev"`, the `ada-backend-dev` folder and the `ada/backend-dev` branch in `WorktreeTests`. `qa-backend` becomes `qa` in `test_local_model_and_ambiguous_providers`.

After that, `rg -w "product|backend-dev|qa-backend|qa-frontend" tests/test_factory.py` finds only the new refusal test.

### New tests, in `ConfigTests` above `test_every_role_has_the_same_four_parts`

```python
    def test_the_role_set(self):
        """#334: eight roles, each with the thinking default and read-only mark it launches with."""
        roles = {p.stem: factory.parse_role(p)[0] for p in (factory.SKILL / "roles").glob("*.md")}
        self.assertEqual({name: (meta["thinking"], meta["readonly"]) for name, meta in roles.items()}, {
            "architect": ("high", "false"), "designer": ("high", "true"), "frontend-dev": ("medium", "false"),
            "lead-dev": ("medium", "false"), "pm": ("high", "false"), "qa": ("medium", "false"),
            "researcher": ("high", "true"), "reviewer": ("high", "true")})
        self.assertEqual(factory.DEVELOPER_ROLES, {"lead-dev", "frontend-dev"})
        for name in ("frontend-dev", "designer", "qa"):                  # not only a browser
            body = factory.parse_role(factory.SKILL / "roles" / f"{name}.md")[1]
            self.assertIn("real interface", body, name)
            self.assertNotIn("real browser", body, name)

    def test_a_removed_role_is_refused_with_what_replaced_it(self):
        table = 'use {0}, in a table named [members.{0}], or [members.{0}-2] with role = "{0}" for a second one'
        cases = {"backend-dev": table.format("lead-dev"), "qa-backend": table.format("qa"),
                 "qa-frontend": table.format("qa"), "product": "the operator writes the criteria and checks acceptance"}
        for role, hint in cases.items():
            for brief in (formation({role: {"harness": "codex"}}),
                          team_brief(f'[members.lead-dev]\nrole = "{role}"\nharness = "codex"')):
                with self.subTest(role=role, brief=brief), Env(brief) as e:
                    result = e.run("check", check=False)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(f"no role {role!r}; roles are ['architect', 'designer', 'frontend-dev', 'lead-dev',"
                                  f" 'pm', 'qa', 'researcher', 'reviewer']. The {role} role was removed: {hint}\n",
                                  result.stderr)
        with Env(team_brief('[members.wizard]\nharness = "claude"')) as e:
            self.assertNotIn("was removed", e.run("check", check=False).stderr)
        for heir in ("lead-dev", "qa"):                                  # the tables the refusal names load
            brief = team_brief(f'[members.{heir}]\nharness = "codex"\n[members.{heir}-2]\nrole = "{heir}"\nharness = "codex"')
            with self.subTest(heir=heir), Env(brief) as e:
                self.assertEqual(list(factory.Config(e.repo).members), [heir, heir + "-2"])

    def test_researcher_and_designer_take_jobs_from_their_requesters(self):
        names = ("researcher", "designer", "reviewer")
        with Env(formation({name: CATALOG_MEMBERS[name] for name in names})) as e:
            prompts = {name: e.run("brief", name).stdout for name in names}
        for name, prompt in prompts.items():
            self.assertIn("A teammate's request for a review or advice needs none, and neither does a job your role"
                          " says a teammate may give you.", prompt, name)
            self.assertIn("or a document you are asked for.", prompt, name)      # read-only, and files are its job
            self.assertNotIn("{operator}", prompt, name)
            self.assertEqual("Such a request needs no other assignment." in prompt, name != "reviewer", name)
        self.assertIn("Review when operator or a developer asks.", prompts["reviewer"])
        self.assertIn("a question from operator, an architect or pm", prompts["researcher"])
        self.assertIn("(`/spec research`, or `$spec research` where skills start with `$`)", prompts["researcher"])
        self.assertIn("6. Stop at the size limit and say what is left.", prompts["researcher"])
        self.assertIn("Ask for a path when you have neither.", prompts["researcher"])
        self.assertIn("Ask for a path when the request names none.", prompts["designer"])
        self.assertIn("from operator or an architect", prompts["designer"])
```

- The first pins the eight roles, what each launches with, the developer roles, and the owner's rule that the three UI roles are not browser-only.
- The second covers all four removed names, as a table name and as a `role =` key, that an unknown role gets no such sentence, and that the two tables the sentence names load.
- The third reads the rendered standing instructions of the researcher, the designer and the reviewer, where `{operator}` is already the operator's name: the opening line, the read-only rule, and who may give each a job.

### Two existing tests change with the text

- `test_brief_preview_and_member_prompt`: the pinned opening ends "...needs none, and neither does a job your role says a teammate may give you."
- `CliTests.test_say_refusals_never_store_or_deliver`: the operator's case pins the whole line, `"@reviewer is not running\n"`, and a new case has the member send to the stopped reviewer: `(member, ["reviewer", "--file", "missing.md"], "@reviewer is not running; ask @operator to start it\n")`.

## Steps

1. The role files: add two, replace one, edit two, delete four.
2. `factory.py`: the four hunks, and the sentence in `member-prompt.md`.
3. The fixtures, then the three new tests.
4. The docs.
5. The full suite on fake `hc` and with `FACTORY_TEST_HC=real`, ruff, and `python3 tests/qa.py run --fake`.

## Verified

On a scratch export of `6026101` with all of the above applied: ruff F/E9 passes on `factory.py` and `tests/test_factory.py`, and the full fake-`hc` suite (839 tests with the three new ones) has only the three failures an untouched export has, all from the export not being a Git checkout. That run includes the round 2 changes. Not run: the real-`hc` suite and the QA gate.

## Risks and gaps

- **A plain `up` still starts a researcher or designer.** Nothing in the code keeps one stopped: the operator names the members it starts, as the three guides now say. A flag for "start only when named" would be new behaviour, and nobody has asked for it.
- **A formation that names a removed role stops loading**, for every command, `down` included. The owner edits `factory.toml` first. A member of that role still running is then outside the formation, and `down` names its terminal to stop, as for any removed table. This is the owner's "no compatibility shims".
- **A renamed member is a new member**: `backend-dev` renamed `lead-dev-2` starts a new conversation, since saved conversations are kept by name.
- **The role text is judged by reading**, not by a test: the tests pin the names, the frontmatter and a few key sentences. Whether a researcher or a designer does good work with this text shows only in use.
- **No tool check in code.** Whether a harness has a browser, a simulator or web search is still the setup guide's "verify, or ask".
- No QA row: this is a feature, not a QA finding.
