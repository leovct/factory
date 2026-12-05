# Rename the skill from `factory2` back to `factory` (#228)

The owner's go (2026-12-05) covers the rename only. Out of scope until the owner says so: the v2 tag, the skills-sync pin (`~/.nix-config`, the owner's file) and any change to an installed skill.

Base: master after the lint PR merges (written against `338d99c`). Suggested branch: `peter/228-rename-factory`. Tests: the unit suite and the fake QA gate. No real-agent or e2e run.

## Decision

Undo #229's rename in the skill, the docs, the script's hint and the text checks. Change nothing else: no behaviour, no state path, no QA runner file.

- The skill's name and every invocation become `factory`: `/factory`, `$factory`, `/skill:factory`, `@factory`, and the install folders `skills/factory`.
- The text checks turn round. `/factory` is the skill's own invocation again, and `factory2` anywhere in the published pages now fails.
- **The QA runner keeps looking for both folder names.** `tests/live.py` is not changed. See "The QA runner".
- **Recorded evidence keeps its recorded names**, with one sentence that says so.

## Every place the name appears

`git grep -n -i factory2` at `338d99c` finds 53 lines in 13 files.

| File | Lines | What happens |
|---|---|---|
| `skill/SKILL.md` | 2, 6, 45 | `name: factory`; `/factory` in the description and in "Bare `/factory` starts setup". |
| `skill/references/cmd_setup.md` | 51 | `/factory up`. |
| `skill/references/leading.md` | 129 | `/factory up`. |
| `skill/scripts/factory.py` | 460 | The hint for a project without its files says "Run `/factory setup`". |
| `skill/scripts/factory.py` | 52 | Comment in `factory_command`: "…and with two copies installed side by side it can name the other)." |
| `README.md` | 59, 60 | `/factory setup`, `/factory up`. |
| `docs/README.md` | 39 to 48 | The ten command rows; the `cancel` row has the name twice. |
| `docs/getting-started.md` | 26 to 31, 37, 65, 75, 95, 97 | Install folders and invocations for the six harnesses, the `cp -R` line and the walkthrough. |
| `tests/test_factory.py` | 11972, 11975 to 11982, 14741 to 14742, 14761 to 14763, 14779 | The text checks: see "Tests". |
| `tests/test_factory.py` | 11317 | **Stays.** The scan test's `skills/factory2` folder: see "The QA runner". |
| `tests/live.py` | 184, 189 | **Stays.** `INSTALLED_NAMES` and its docstring: see "The QA runner". |
| `docs/qualification/release-candidate.md` | 32, 33, 66, 67 | **Stays**, with one added sentence: see "Recorded evidence". |
| `notes/discussions/20261127-030000-overnight-owner-decisions.md` | 35, 37, 39, 41 | **Stays.** A dated record of decisions. |
| `specs/projects/factory/phase_plans/bringup_no_new_work.md`, `qa1_pane_delivery.md` | 9, 22, 26; 70 | **Stays.** Plans of finished work. |

In the six published files (`README.md`, `docs/README.md`, `docs/getting-started.md`, `skill/SKILL.md`, `cmd_setup.md`, `leading.md`) the change is exactly: every `factory2` becomes `factory`. That is 42 replacements. One more change, in `docs/getting-started.md`, is under "The install example".

## The install example

@reviewer on `1e9de4e`: `cp -R skill ~/.claude/skills/factory` onto a folder that already exists copies `skill` inside it. The old `SKILL.md` stays at the top, so `/factory` keeps running the old skill. The same happens when a copied install is refreshed.

In `docs/getting-started.md`, the example's second line gets a guard, and one paragraph follows the block:

```bash
mkdir -p ~/.claude/skills
test ! -e ~/.claude/skills/factory && cp -R skill ~/.claude/skills/factory
```

> The copy needs a path that does not exist yet, and the second line does nothing when it does. Copying onto an existing folder would put `skill/` inside it and leave the old skill as the one that runs. If the folder is already there, decide that you want to replace it, move it away, and run the line again. If another tool installed it, change it with that tool.

The paragraph names no release: the owner decided (2026-12-05) that the older release needs no caveats, and the guard is right for any existing folder. The paragraph that follows ("You can symlink the skill directory instead…") stays.

## The README banner

@operator's decision (2026-12-05), after @reviewer raised it at `7a9f12c`: this Factory ships under the name `factory` with this rename, and the owner has dropped the older release. So the banner goes in this PR.

- **`README.md`:** delete line 3, the quoted line that starts "**This checkout is Factory for herdr-core.**", and the blank line after it. `# Factory` is then followed by `## What's new in v2`. Nothing else on the page changes: I read it for wording that is plainly false once the banner is gone and found none.
- **`SkillTextTests.test_no_removed_commands_or_stale_instructions`:** delete the `banner` string and the two lines that skip it (`if page == … and line == banner:` and `continue`). The older release's name is then forbidden in every published page, the README included.

## State paths

Nothing changes, and nothing needs moving.

- Team state is at `~/.cache/factory-skill/<team key>/<core>` (`state_dir`). `factory-skill` is a fixed string and the team key comes from the checkout's path. Neither comes from the skill's name. A running team keeps its log, its saved sessions and its messages folder across the rename.
- `hc` labels (`factory.team`, `factory.kind`, `factory.member`, `factory.dir`) and the QA folders under `~/.local/state/factory-qa` do not hold the name either.
- `VERSION` is a hash of `factory.py`, so it changes with this edit as with any other. A team started from the new copy restarts its keeper once, as after every update.
- The older Factory for herdr keeps its state in the same `~/.cache/factory-skill/<team key>/` folder: `inbox-<session>.*`, `sessions.jsonl` and a folder per herdr session. This Factory writes only inside its `<core>` folder there. The two have shared that parent since this Factory first ran, with no file in common, and the rename does not change it (@lead-dev checked `origin/v1` too).

## The older install with the same name

On this machine today (read, not changed): `~/.nix-config/extras/skills.toml` has `[factory]` at `ref = "v1"` and `[factory2]` at `ref = "master"`, both with `path = "skill"`. The skills folders I looked at (`~/.claude/skills`, `~/.agents/skills`, `~/.codex/skills`) each have both links.

- **This PR installs nothing and touches neither entry.** After it merges, the two names in the repository's text are one name, and the two installed copies are still two folders.
- **What the owner should know before the next skills-sync.** The `[factory2]` entry follows master. After this merge it installs a folder still called `factory2` whose `SKILL.md` says `name: factory`, beside the older skill that is also `factory`. How each harness then lists the two is not established: by folder, by the `name` line, or both under one name. Owner: the owner. My recommendation is to make the pin change the next step after this merge: point `[factory]` at the release and remove `[factory2]` in one edit, or hold `[factory2]` at the commit before this merge until then.
- **A person who follows the docs after this merge** installs to `skills/factory`. Where the older Factory is already at that path, the documented copy now does nothing, and the docs say why and what to decide: see "The install example". Nothing in this PR replaces an installed skill.
- **The hint in `factory.py`** ("Run `/factory setup`") was changed in #229 because `/factory` then ran the older skill. Until the pin changes, that is true again on this machine. It is right for everyone who installs from the docs.

## The QA runner

The issue allows removing the `factory2` handling "only if safe `factory` coverage remains". It does not remain, so the handling stays.

- `live.installed_factory_skills` is the one source for Codex's per-path `skills_off` and for the after-the-fact check that fails a run which used an installed copy. It finds folders named `factory` or `factory2` (@lead-dev confirmed the one source).
- The owner's machine still has `skills/factory2` in every harness, and will until the pin changes. Dropping the name would leave those copies unseen, against the owner's rule that no QA run may use an installed copy.
- The comment there, "v1, and v2 installed beside it until the tag (the owner)", is still true.
- `tests/live.py` is one of `qa.py`'s `RUNNER_FILES`, but that is not a reason here. `qa.py judge` already gives `not_run` for the saved real runs, because `qa.toml` changed after them (#295, #306), and #308 changes `live.py` itself (@lead-dev-2). `compare` and the committed result files are not affected either way.

Follow-up for @pm, not for this PR: after the owner has removed the `factory2` installs, drop `"factory2"` from `INSTALLED_NAMES`, its docstring and the scan test's folder.

## Recorded evidence

`docs/qualification/release-candidate.md` records what was typed and seen at `e7c2f26` and `a3b3bec`: `/skill:factory2 status`, `$factory2 status`, and an installer that "found one skill, `factory2`". Those lines stay as recorded. Add one sentence at the end of the paragraph that starts "The candidate SHA was `e7c2f26` for both passes." (line 39):

> At these commits, and in the install check below, the skill was named `factory2`; #228 renamed it to `factory`.

## Tests

All in `tests/test_factory.py`. Line numbers are at `338d99c`; the lint PR may move them by a line.

1. `test_published_text_has_no_earlier_names` (11972): assert `"name: factory\n"`, and drop the trailing comment.
2. `test_a_project_without_its_files_is_told_the_v2_invocation` (11975): rename it `test_a_project_without_its_files_is_told_to_run_setup`. Docstring: "The hint names the skill's own invocation, /factory since #228, and never its earlier name." Assert that the message has "Run `/factory setup`" and does not have `factory2`.
3. `SkillTextTests.examples` (14741): the pattern's second alternative becomes `/factory`, and the comment line under it goes.
4. `test_no_removed_commands_or_stale_instructions` (14761 to 14763): `/factory2?` becomes `/factory`, and the last alternative, which forbade a bare `/factory`, is replaced:

```python
        removed = re.compile(
            r"\bherdr\b(?!-(?:core|app)\b)|\bHERDR_\w+|(?<!\w)(?:factory\.py|/factory)\s+(?:wait|prompt|continue)\b"
            r"|(?<!\w)--(?:seen|restart|no-brief)\b|\bv1\b"
            r"|factory2", re.IGNORECASE)                    # the name the skill had beside v1, until #228
```

5. `test_commands_named_in_the_text_exist` (14779): `invocation == "/factory"`.

6. A new test in `SkillTextTests`, which pins the two documented lines and then runs them with a scratch `HOME`, so no real install is touched:

```python
    def test_the_install_example_never_copies_into_an_existing_skill(self):
        """@reviewer on #228: cp -R onto an existing folder puts skill/ inside it, and the old skill keeps running. The
        documented lines are pinned, then run with a scratch HOME."""
        root = factory.SKILL.parent
        page = (root / "docs" / "getting-started.md").read_text()
        first = "mkdir -p ~/.claude/skills\n"
        block = page.split("```bash\n" + first, 1)[1].split("```", 1)[0]
        self.assertEqual(block, "test ! -e ~/.claude/skills/factory && cp -R skill ~/.claude/skills/factory\n")
        self.assertIn("leave the old skill as the one that runs", page)
        self.assertIn("decide that you want to replace it", page)
        home = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        installed = home / ".claude/skills/factory"

        def run():
            return subprocess.run(["sh", "-c", first + block], cwd=root, capture_output=True, text=True,
                                  env={"HOME": str(home), "PATH": os.environ["PATH"]}).returncode

        self.assertEqual(run(), 0)
        self.assertIn("name: factory\n", (installed / "SKILL.md").read_text())
        (installed / "SKILL.md").write_text("an older skill\n")
        self.assertNotEqual(run(), 0)
        self.assertEqual((installed / "SKILL.md").read_text(), "an older skill\n")
        self.assertFalse((installed / "skill").exists())
```

Item 4 is the guard against a `factory2` left behind or put back: it reads `README.md`, `docs/*.md` and every `.md` and `.toml` under `skill/`. `InstalledCopyTests` reads the name from `SKILL.md` and needs no change. No row of `tests/qa.toml` names a changed test, and no row is added: this is not a QA finding.

## Rejected

- **Dropping `factory2` from the QA scan now.** See "The QA runner".
- **Rewriting the recorded commands in `release-candidate.md`.** They are evidence of runs at named commits.
- **Editing the notes and the finished plans.** They are dated records.
- **A second name or alias in `SKILL.md`.** One skill, one name.
- **Moving or renaming `~/.cache/factory-skill`.** It does not hold the skill's name, and a move would strand running teams' state.

## Steps

1. Create the branch from master after the lint PR and cherry-pick this plan.
2. Make the five test edits and add the new test (test items 1 to 6). `python3 tests/test_factory.py SkillTextTests ConfigTests` fails on the name, the hint and the pages.
3. Replace `factory2` with `factory` in the six published files. Make the two edits in `factory.py`. Change the install example as "The install example" says. The tests pass.
4. Add the sentence to `release-candidate.md`.
5. `git grep -n -i factory2` now finds only the "Stays" rows of the table, the guards in test items 2 and 4, and this plan.
6. Run `python3 tests/test_factory.py`, `FACTORY_TEST_HC=real python3 tests/test_factory.py` and `python3 tests/qa.py run --fake`. The fake gate passes its 39 rows.
7. Remove the README banner and its allowance in the test, as "The README banner" says.
8. `git diff --stat` against the base names this plan and nine files: the six published files, `skill/scripts/factory.py`, `tests/test_factory.py` and `docs/qualification/release-candidate.md`. `tests/live.py`, `tests/qa.py`, `tests/replay.py`, `tests/e2e.py` and `tests/qa.toml` are not in it.

## What I checked

I applied steps 2 and 3 to a scratch clone at `338d99c`:

- 42 replacements in the six published files: 2, 11, 23, 4, 1 and 1.
- `SkillTextTests`, `ConfigTests` and `InstalledCopyTests`, with the install example and its test added: 43 tests pass. The new test fails on the unguarded line and passes on the guarded one.
- The full fake-`hc` unit suite, before the install example was added: 814 tests pass, 29 skipped. The install example changes one docs page and adds one test, which is in the 43 above.
- After the edits, `git grep -i factory2` outside `notes/` and `specs/` finds only `release-candidate.md` (4), `tests/live.py` (2), the scan test's folder and the two guards.
- The older Factory's state layout, from `origin/v1`'s `factory.py`, and this team's own state folder, which holds both layouts side by side.
- The banner removal on a clone at `7a9f12c`: with the allowance dropped and the banner still in the README, `test_no_removed_commands_or_stale_instructions` fails. With the banner removed, the 43 tests pass.

## Risks and open points

- **The next skills-sync after the merge**, as above. Owner: the owner, with @operator to raise it.
- **Not verified:** how any harness lists a folder `factory2` whose `SKILL.md` says `name: factory`. No test here can show it, and installed skills are out of scope.
- **Not run by me:** the real-`hc` unit suite and `qa.py run --fake` (my sandbox cannot write its results folder). Both are step 6.
