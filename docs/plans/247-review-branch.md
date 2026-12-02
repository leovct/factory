---
status: draft
---

# #247 Warn when the local review branch moves

A sender can attach a local branch and full commit to an ordinary review request. The keeper compares them when preparing each recipient’s delivery. A warning accompanies the original message even when reviewing an older commit was intentional. The repository is the team checkout (`cfg.root`), which shares local heads with its linked worktrees.

## Interface and storage

1. In `skill/scripts/factory.py`, add `--review-branch BRANCH` and `--review-commit OID` to the existing `say` options. Example: `factory.py say reviewer --review-branch peter/247 --review-commit "$full_commit" --file review.md`. Accept both together. BRANCH is a literal short local branch name: reject empty names, control characters, a leading dash and a `refs/` prefix. OID is exactly 40 or 64 ASCII hex digits, normalized to lowercase. Reject a lone flag and a combination with `--no-wake` (the recipient of a deferred update gets an index entry). Keep text/file selection, multiple recipients, replacements and linked replies as today. Refuse invalid input before storage and keep the sender’s draft.
2. Add optional `review_branch` and `review_commit` keyword arguments to `Log.add`; write both keys only for an annotated `say`. Share the pair/format checks with `_record_problem`; replay validates syntax without running Git. In `cmd_say`, include annotated sends in the existing `require_current_keeper` path. Earlier records and ordinary sends require no migration or Git lookup.

## Delivery

3. In `Keeper._claim`, extend the existing `lead(msg)` used by `batch_prefix` and `pane_message`. Lazily read each encountered annotated branch once per claim attempt, outside the log lock, and reuse that value for sizing, the update index budget and the actual wire text. Use argv `git -C <cfg.root> show-ref --verify --hash refs/heads/<branch>`, capture stdout as bytes, accept only one complete hex OID and bound the subprocess to one second. As in `_codex_checkout_paths`, remove every inherited `GIT_*` variable from the subprocess environment, then set `GIT_NO_LAZY_FETCH=1`. Test a conflicting `GIT_DIR`/`GIT_COMMON_DIR` pointing to a second repo with a different tip and assert the child receives the lazy-fetch guard. Use the exact head ref so a same-named tag, remote branch or revision expression cannot substitute. Limit cumulative Git wait per claim attempt to one second by sharing a monotonic deadline; exhaustion gives the same unavailable result. Each later dispatch attempt samples again, including after a definite refusal or keeper restart.
4. Matching OID adds no line. A different OID adds `Review warning: local branch <branch> now points to <actual>; requested <expected>.` A missing branch, unavailable Git, timeout or invalid output adds `Review warning: couldn't check local branch <branch> against <expected>.` Keep the existing delivery claim, receipts, ordering and intact-first-envelope budget rule. The warning belongs to this delivery; the stored body stays verbatim. A ref may move after sampling. A squash merge can leave the ticket branch unchanged, so this check cannot detect that merge. Reviewers still name the exact reviewed commit and the operator checks it before merge. Review completion stays with the operator and tracker.

## Prove and document

5. In `tests/test_factory.py`, exercise `say` with inline text and a file, old/new log records, rejected combinations, a preserved draft and a stale keeper. Feed a real temporary Git repo through the keeper’s normal send path. Queue at A, move to B, then inspect the typed envelope for both full IDs and the original body. Cover an unchanged branch after a real squash merge, deletion with a same-named tag, Git error/timeout and a plain message containing a hash. Test successive recipients or retries sampling different heads and one near-limit batch with an indexed update. Confirm a single sample feeds the byte count and sent text.
6. Update `skill/SKILL.md`, the review guidance in `skill/references/leading.md`, functional spec §§5.2/8 and the CLI, log and keeper component descriptions. Give one flagged request and the squash-merge limit. The design uses local ref reads only; fetching, polling branches mid-review or tracking a “finished” state would change the operator’s workflow.
