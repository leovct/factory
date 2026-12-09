# AGENTS.md

## How to test

- **Unit suite:** `python3 tests/test_factory.py`, on a fake `hc`. Run it with `FACTORY_TEST_HC=real` too, which adds the tests against a private real `hc` core. CI runs both, and `python3 tests/test_scheduler.py`, the scheduler engine's tests, which need no `hc`. Nothing below runs in CI.
- **QA gate:** a local check the owner runs, against the checklist `tests/qa.toml`, with the runner `tests/qa.py`.
  - `python3 tests/qa.py list` prints the checklist.
  - `python3 tests/qa.py run --fake` runs every `unit` row; the other rows are `not_run` ("real mode only"). It needs no `hc`, no login and no network.
  - `python3 tests/qa.py run --rehearse` runs each replay scenario with fake agents on a private `hc` core with rodeo. It checks the driver and its assertions, and it decides no row.
  - `python3 tests/qa.py run --real --candidate DIR --sha SHA` also runs the live cases, the file-tracker e2e run and the replay scenarios the rows need.
    - A person starts it, outside any agent sandbox.
    - The candidate is a clean detached checkout at that SHA, and only its `skill/scripts/factory.py` is used, by absolute path. Its checklist and judging files must match the runner's, or the run is refused.
    - Each run uses a private `hc` core and rodeo, never the owner's sessions.
    - It needs each harness the live rows name on `PATH` and logged in: Claude Code, Codex and omp. A row whose harness is missing is `not_run`.
    - Set `FACTORY_QA_MODEL_<HARNESS>` (uppercase harness name) to select the model for a live profile, for example `FACTORY_QA_MODEL_OMP=openai-codex/gpt-6-luna`. Before the omp cases, the runner resolves its model and sends one short test prompt. It marks the rows `not_run` if the model is unavailable or the check fails.
    - Evidence goes to a new, empty `--evidence` folder (default `~/.local/state/factory-qa/<run id>`, mode 700), never `/tmp` and never inside either checkout.
    - No harness transcript is copied: each is recorded by path and SHA-256.
  - `python3 tests/qa.py judge DIR` judges a saved run again from what it saved, with no agents. If the checklist or a judging file has changed since that run, every row is `not_run`.
  - `run` and `judge` exit 0 when every gating row in scope passed, 1 when any failed, and 2 when none failed but some were `not_run`. The scope is the unit rows in fake mode, and every row except observed and unexercised ones in real mode.
  - `python3 tests/qa.py compare OLD NEW` takes two result files, or two candidate SHAs with `--sha --mode fake|real`. It prints only the rows whose verdict changed, and exits 1 when a gate row left `pass`.
- **Results:** each attempt writes `<sha>-<fake|real>-<run id>.json` to `~/.local/state/factory-qa/results` (under `XDG_STATE_HOME` when it's set), beside the default evidence folders, and never overwrites another. `compare --sha` reads the same folder, and `--results` overrides both. A baseline is a result file copied into `tests/qa-results/` and committed; `compare` takes it by path. `not_run` is never a pass, and an `observed` row never counts toward the gate.
- **Growth rule:** a QA finding is not closed until it has a row in `tests/qa.toml`. Its fix adds the unit test, and a replay assertion only when a real harness is needed. A rule nobody can exercise yet gets an `unexercised` row.
