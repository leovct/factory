---
status: draft
---

# Final simplification pass over `factory.py` (#202)

Base: master `e44276b`. Planned by architect; plan checked by reviewer; built by lead-dev with lead-dev-2 following; lead-dev-2 runs the real QA compare. Line numbers are `skill/scripts/factory.py` at the base.

For this plan I read the whole file, and ran the unit suite once with line tracing to look for code that never runs. The file holds little to remove: 19 small changes, listed below. Eighteen remove a duplicate or an unused piece, and one removes a dead path.

## Decision

- The pass makes the 19 changes listed below and no others. Each was checked against the code and against how the tests use it.
- Only `skill/scripts/factory.py` changes. No file under `tests/` changes, so the unchanged suite is the proof that behaviour held.
- Three small pull requests by area go into an integration branch, `peter/202-simplify`. One final pull request takes that work to master from `peter/202-qa-result`, and the real QA run gates it.

The integration branch is there because the real run happens once, at the end. If the area pull requests merged to master one by one, a gate row that left `pass` would be found after the merges it should have blocked.

Rejected:

- **Area pull requests straight to master, with the real run after the last.** See above.
- **A real run for each area pull request.** Three runs of tens of minutes of model time each, for changes this small.
- **Splitting the long functions** (`_up` 5877, `cmd_say` 3996, `_cancel` 5402, `Hc.call` 147). None holds a duplicate or a dead path. Splitting them moves lines, removes none, and puts their ordered error handling at risk.
- **Moving or reordering sections.** architecture.md §4 lists them in file order, and a moved block hides real changes in the diff.

## Out of bounds

- **Stored formats:** the records of `log.jsonl`, `log.check`, `team.json`, `sessions.jsonl` and `keeper.beat`; file names and modes; the order of writes and syncs in `Log._append` and `Log.add`; which lock is taken where.
- **The command line:** commands, options, exit codes, and every line printed to stdout or stderr.
- **Text an agent reads:** the message header and leads, notices, Factory notes, briefs and standing instructions; `SKILL.md`, `roles/`, `references/`, `templates/` and `harnesses.toml`.
- **`hc`:** the methods, parameters and labels Factory uses, and the reply handling in `Hc.call`.
- **The keeper's rules:** the order of `decide`'s rows, the timing constants, and what is recorded when.
- **Tests and QA files:** everything under `tests/`, including `qa.toml` and the drivers.
- **Style:** no renames, re-wrapped lines, reworded comments or added type hints beyond the lines a listed change touches.

## Rules for every change

1. **No test is edited.** If a listed change cannot be made without editing a test, drop that change and say so in the pull request.
2. **No new text.** Every string that reaches a screen, a pane or a file stays byte for byte. The check under Proof lists each string constant the head has and the base lacks.
3. **Names stay.** No name that a test, a QA driver or a spec uses is renamed or removed. The names removed below (`READ_QUEUE_REASONS`, `Keeper._held_waiting`) have no such use.
4. **Nothing is added to the list while building.** A further candidate goes to @operator with its call sites; without agreement it becomes a follow-up ticket.

## Pull request 1: message log and team state (`peter/202-log-state`)

| # | Where | Change |
|---|---|---|
| 1.1 | 612, 745 | Delete the alias `READ_QUEUE_REASONS`; line 745 uses `QUEUE_REASONS`. |
| 1.2 | 715–717, 726–727, 761–763 | `_record_problem` tests "a non-empty list of distinct positive integers" three times. Add `_id_list(value)` above it and use it for `replaces`, `reply_to` and `missed`. It checks types before it builds the set, as now. The three messages stay. |
| 1.3 | 1369–1371, 1376–1378 | `Log.add` removes repeats from `replaces` and `reply_to` with the same three lines. Add `_distinct(numbers)` beside `_id_list`: a list or tuple of integers without its repeats, anything else unchanged (it is refused just below). |
| 1.4 | 1946–1948, 1964–1966, 2044–2046 | `mark_stopped`, `set_held` and `settle_refusal` each read `team.json` and raise "no team.json". Call `_require_team_file(log.state, directory)` (2027), which does exactly that. |
| 1.5 | 2133–2135, 2629–2631, 3352–3354 | `resolve_team`, `Keeper._read_team` and `ensure_keeper` each call `read_team` and raise the same "no team.json". Add `require_team(state)` after `read_team` (1885) and use it at the three places. It calls `read_team` by its module name, so a test that patches `read_team` still reaches it. |
| 1.6 | 2196–2199 | `pending_lines` repeats the body of `_age` (2428). Use `_age(now - …)`. |

## Pull request 2: keeper and delivery (`peter/202-keeper`)

| # | Where | Change |
|---|---|---|
| 2.1 | 2814–2817, 2847–2850, 2907–2910, 3095–3099, 3225–3229, 2973 | Five places store a Factory note for the operator and refresh the box with the same two lines, and six places format the pane's time the same way. Add `Keeper._store_note(text, meta)`, which does `self.log.add("factory", [operator], text, kind="note", meta=meta)`, then `self.log.refresh(self.box)`, and returns the ID. Add `Keeper._stamp(wall=None)` for the time; it reads the clock only when `wall` is `None`, so a sampled time of zero is used as given. At each of the five places the two store lines become one call, and `stamp = time.strftime(…)` becomes `stamp = self._stamp()` on the same line as now; `_quiet` passes its `wall`. The `emit` line of each place is not touched. So every step keeps its present position: `_held_notes` still clears `held_seen` after the refresh and before the clock is read, and `_unstarted_notes` still removes the case from `live` there. `_emit_outcome` uses `_stamp()`. Remove a local `operator` that this leaves unused. `_episode` is not touched: a test calls it on a stand-in keeper. |
| 2.2 | 5355, 3069, 2500, 6403 | "The ordinary copies waiting for a held member" is written four times. Keep `held_waiting(box, name)` and move it up beside `passes_hold` (2016). Delete `Keeper._held_waiting`; `_held_notes` (3082), `quiet_text` and `held_lines` use `held_waiting`, the last two through `len`. |
| 2.3 | 2424, 3214–3215, 6282 | "The harness in a terminal: the one its live `status.app` names, else the formation's" is written three times. Add `status_harness(status, formed)` after `harness_for_app` (2366) and use it in `delivers_between_turns`, `_unstarted_notes` and `operator_unstarted`. |
| 2.4 | 2443, 2780, 2790, 2940, 6377 | architecture.md §3 defines the operator as reachable when `view.operator` exists and its status is not null; five places spell that out. Add the property `View.operator_reachable` and use it there. Line 2755 asks a different question (present with no status) and stays. |
| 2.5 | 3150 | `Keeper._send` chooses between `hc.send(term, wire, cond)` and `hc.send(term, wire)`. `Hc.send` already treats no condition as none (296), and every keeper in the tests gets a real `Hc`. Always pass `cond`. |
| 2.6 | 73, 2682; 2694, 3388 | The build's version and the keeper's command line are each written twice. Add `script_version()` above `VERSION` and `keeper_argv(state)` above `ensure_keeper`; `VERSION` stays a constant set from the first. |
| 2.7 | 2856, 2839 | `Keeper._ready(q, view, now)` never reads `view`. Drop the parameter. |
| 2.8 | 5361, 2312, 3091, 5346 | `_ids` joins IDs as `#1, #2`; three places write the same join out. Move `_ids` up beside `_id_span` (2161) and use it in `replace_lead`, `_held_notes` and `cancel_text`. |

## Pull request 3: commands (`peter/202-commands`)

| # | Where | Change |
|---|---|---|
| 3.1 | 6115–6125 | `cmd_down` opens with the body of `_team_command` (5376). Call `_team_command(args, "down")`. |
| 3.2 | 3845–3856, 4001–4012 | `cmd_drop` and `cmd_say` open with the same twelve lines: the `HC_TERMINAL_ID` test, `Hc()`, `resolve_team` with its three refusals, and the caller's labels. Add `_pane_team(args, refuse)` returning `(hc, cfg, state, me, labels)`. Each command keeps its own `refuse`, so the prefixes "nothing dropped" and "nothing sent" stay. |
| 3.3 | 4341–4342 | `Checker.check` refuses a harness that is not in the table. `Config` refuses it first (496), on every path that builds a plan. Remove the two lines. |
| 3.4 | 5562, 5548 | `_release_dropping` never reads `cfg`. Drop the parameter. |
| 3.5 | 5307 | Delete the empty section heading "output helpers". |

## Looked at and left alone

- **The "unknown Claude" clause in `cmd_harnesses`** (5241): no text in factory.py matches it, but `run_probe` (552) puts a harness's own error line into the problem, so a harness can still produce it (@architect-2 showed it with a fixture `pi`).
- **`Log`'s damage messages written twice** (1147 and 1191; 1149 and 1226): one copy is for a missing state directory, the other for a missing file.
- **The partial-box refusal in `_refresh` and `_check_out`** (1419, 1435): merging them changes which error a wrong call gets first.
- **The guard steps in `Log.add`, `Log.drop_queued` and `set_held`:** they differ in when the box is refreshed.
- **`Box`'s four newest-first loops** (964–1005): each tests something else; one loop with a function argument is no simpler.
- **`getattr(cfg, "members", {})` in `decide`** (2407): the tests pass a formation without members.
- **Layout** (3427–3736): `where`, `blocks`, `_tab_terminals` and `name_operator_tab` each need another shape of the same walk (a test, a map, a set, an ordered list with empty panes).
- **`_codex_checkout_paths`** (4485–4490) beside `repo_git`: `repo_git` adds `GIT_NO_LAZY_FETCH`, so the call would change.
- **`_wait_for_beat`'s last screen line** (3340) beside `_last_line`: they differ when `hc` fails.
- **The openings of `_brief_send` and `_down`:** each differs from `_team_command` or `_operator_pane` in one error text or one value it needs.
- **Unused parameters of `check_operator` and `mark_operator`:** launch_layout.md gives their signatures. Those of `model_*` and `argv_*` are the `CODE` table's common interface.
- **`lifecycle_lock` with `try`/`finally` at five commands:** a context manager would save three lines at each, and a test uses the descriptor it returns.
- **Short repeated expressions** (the "run up" fix, `team.get("held") or {}`, `view.terminal(n) or view.finished(n)`): clear as they are.

## Build order

1. @lead-dev creates `peter/202-simplify` from `e44276b`, with this plan as its first commit, and pushes it.
2. Each area branch starts from the head of `peter/202-simplify`, in the order 1, 2, 3, the next after the one before has merged. Its pull request targets `peter/202-simplify`. @reviewer gives the exact-head verdict, CI runs as for any pull request, and @operator squash-merges it into the integration branch.
3. After the real run, @lead-dev-2 cuts `peter/202-qa-result` from the approved head of `peter/202-simplify` and commits only the run's result file there. The final pull request is that branch to master. It adds no code.

## Proof

Each area pull request, by the builder and again by the follower:

1. `git diff --stat` against its base names only `skill/scripts/factory.py`.
2. `python3 tests/test_factory.py` and `FACTORY_TEST_HC=real python3 tests/test_factory.py` pass, with the test counts of the base (802 on the fake `hc` at `e44276b`).
3. `python3 tests/qa.py run --fake` exits 0.
4. The string check below prints nothing. Run it from the checkout's root with the base commit as its argument.
5. After pull request 2: `python3 tests/qa.py run --rehearse` completes, since it drives the keeper with fake agents on a private `hc` core.

```python
import ast, subprocess, sys

def texts(source):
    tree, docs, found = ast.parse(source), set(), set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef)) and ast.get_docstring(node) is not None:
            docs.add(id(node.body[0].value))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
            found.add(node.value)
    return found

path = "skill/scripts/factory.py"
old = texts(subprocess.run(["git", "show", f"{sys.argv[1]}:{path}"], capture_output=True, text=True, check=True).stdout)
for text in sorted(texts(open(path).read()) - old):
    print("new text:", repr(text))
```

The final pull request, by @lead-dev-2:

1. `git diff` between the approved head of pull request 3 and `peter/202-simplify` is empty. That head is the candidate.
2. `python3 tests/qa.py run --real --candidate DIR --sha SHA`, with DIR a clean detached checkout of that head.
3. `python3 tests/qa.py compare tests/qa-results/97b0f64e9b669b39bb4545d5a1295462446fbb6e-real-20261203T205647Z-903079889-3436945.json NEW` exits 0. An exit of 1 means a gate row left `pass`, and that blocks the merge.
4. The result file is committed under `tests/qa-results/` on `peter/202-qa-result`. It names the candidate's SHA, not the commit that adds it, as in #297. `git diff --stat` between `peter/202-simplify` and the final head names only that file.

`compare` will print changes that come from the QA tuning in #298 and not from this pass: QA-034 from `not_run` to `pass`, QA-038 to `absent`, and the new QA-082 from `absent`. QA-059 may stay `not_run`. Observed rows may change and never gate.

If a gate row leaves `pass`, the merge is blocked. Running that row once more on the same candidate with `--only` is extra evidence: both attempts are reported, as qa_gate.md rules, and a passing rerun does not clear the block. @operator takes that case to the owner. Running the row with `--only` at each area's merge commit on the integration branch names the area.

## Risks and gaps

- **A real run is not deterministic.** A row can leave `pass` because an agent behaved differently. A rerun helps tell that from a regression, but the block stands until the owner decides.
- **The trace was partial.** It covered the unit suite on the fake `hc`, and not a keeper that `hc` starts with a clean environment. I used it only to find candidates. The one dead path (3.3) was confirmed by reading: `Config` checks every member's harness whenever it is built, and `Checker.check` only ever gets plans made from a `Config`.
- **QA-082 is new.** Its first real verdict comes from this run, so a `not_run` there says nothing about this pass.
- **Order inside the keeper is not pinned by a test.** 2.1 keeps each place's steps where they are: store, refresh, the place's own bookkeeping, read the clock, print. The reviewer checks that by reading the five places.

## Decided by @operator (2026-12-04)

- The shape: the three area pull requests target `peter/202-simplify`, and only the final pull request reaches master.
- The result file: @lead-dev-2 commits it on `peter/202-qa-result`, and the final pull request goes from that branch.
- A gate row that leaves `pass` blocks the merge. A rerun is extra evidence and does not clear the block; that case goes to the owner.
