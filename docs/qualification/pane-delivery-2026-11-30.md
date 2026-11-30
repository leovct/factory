# Pane delivery qualification, 2026-11-30

Workstream A covers the message envelope, keeper note header, authored text preservation and between-turns batches. The [approved plan](../../specs/projects/factory/phase_plans/qa1_pane_delivery.md) is based on `802ab3a`.

Each live run used a private hc core and rodeo, with the candidate Factory script at an absolute path in the scratch team. The runs of record used Factory `c467f8cf6028`, hc 0.1.20 and rodeo 0.2.1. The compact JSON records below live in `/tmp/factory-qa-241-evidence-lhlZlsc9/`. Each real record lists the scratch Claude Code and Codex trust paths under `trust_entries`.

## Case 13

Each member got automated note #3 and teammate message #4 at t3. Each envelope was visible in the submitted input or in rodeo. The recipient copied the full headers and assignment token into one candidate `say` reply, #5, from `lead-dev` to `operator`. The inbox showed the original headers and both delivery outcomes.

| Member | Version | Model | Source | Run | Result |
|---|---|---|---|---|---|
| Claude Code | 2.1.332 | claude-fable-5-2 | `39ab512` | `20261130T143246Z-2892631` | Pass |
| Codex | 0.172.0 | gpt-6-luna | `dbe76e1` | `20261130T144046Z-2939554` | Pass |
| pi | 1.6.1 | openai/gpt-6-astra | `243d3a5` | `20261130T143415Z-2901200` | Pass |
| omp | 19.2.1 | openai-codex/gpt-6-luna | `deaead3` | `20261130T143916Z-2929111` | Pass |
| OpenCode | v2.4.1+6f05140 | openrouter/openai/gpt-6-astra | `dbe76e1` | `20261130T144114Z-2942920` | Pass |
| agy | 1.5.18 | gemini-4-neon | `32255f5` | `20261130T144152Z-2946440` | Pass |

### Claude Code peer suggestions

Two disposable Claude Code sessions named `architect` were available to the test recipient. In the settled recipient transcript, the old `[from @architect]` header and a literal `@architect` solely in the body each produced a `peer_mention` attachment linked to the controlled user input. The bare header and the bare-name prose with quoted text, a scoped package, an email address and fenced code produced no such attachment. The received text matched in all four controls. No native `SendMessage` call was observed.

The original `claude-39ab512.json` control row failed because its parser missed the last paste wrapper's closing tag with an ID. `claude-mentions-rejudged-d233fb9.json` applies the closing-tag correction to the original settled transcript. The raw verdict is retained.

Literal body mentions can still trigger Claude Code's native suggestions. Factory preserves those bodies and tells agents to reply using the bare sender in the header and candidate `say`. I found no targeted per-session switch in the installed help or the official references. A sanitized reproduction and request for such a switch went to the operator for upstream reporting. [Claude Code CLI reference](https://code.claude.com/docs/en/cli-reference), [Claude Code settings reference](https://code.claude.com/docs/en/settings-reference).

## Case 14

| Trial | Source | Run | Evidence |
|---|---|---|---|
| Codex batch | `4cb4d55` | `20261130T144727Z-2980768` | Pass. #4–#6 waited while t3 worked in turn 2, then shared one exact input and turn-3 receipts. The member applied the correction and wrote all required markers once in order. |
| Codex overflow | `4cb4d55` | `20261130T144727Z-2980768` | Pass. #8 and #9 shared turn 5 and named #10. The paired inbox result showed #10 queued before the first append call. The complete #10 arrived in turn 6. All three effects occurred once in order. |
| omp batch | `32255f5` | `20261130T144309Z-2960047` | Pass. #4–#6 waited while t3 worked in turn 1, then shared one exact input and turn-2 receipts. The member applied the correction and wrote all required markers once in order. |
| omp overflow | `32255f5` | `20261130T144309Z-2960047` | Pass. #8 and #9 shared turn 4 and named #10. The paired inbox result showed #10 queued before the first append call. The complete #10 arrived in turn 5. All three effects occurred once in order. |
| Claude Code steering | `39ab512` | `20261130T143246Z-2892631` | Pass. #4 arrived at t3 in its original working turn 1. The member finished the original task and acted on #4 once. |

### Earlier attempts

- Codex at `dea1cc8` submitted the whole ordered batch once. The member stayed in the new turn past the action deadline without making the requested appends. Overflow did not start. The alternate Luna profile passed the batch case.
- Codex at `39ab512` ran the queued-tail lookup and wrote the three markers once. The collector sampled the tail while it was still queued. At `deaead3`, the collector waited through tail delivery and settlement. Both the queued lookup and the actions were proved, but the exact-input check caught a trailing padding space removed by the harness. The later trial uses padding without trailing blanks.
- The first omp Astra attempts at `243d3a5` reached a provider capacity error before the member was ready. The Luna profile passed case 13. Its first case 14 attempt at `deaead3` recorded ordered actions and the shared receipt. The collector could not prove the full input until it read the session directory under the QA team's own cache.
- The combined Codex run at `dbe76e1` and the omp Luna run at `deaead3` retained their judged rows. The overflow collector stopped when it tried to reload a config through a module cached from a previous scratch team. The corrected collector reads the complete authored prefix and the notice with the active team's absolute command directly from the submitted input.

## Regression checks

- `python3 tests/test_factory.py` at `4cb4d55` passed 555 tests, with 27 skipped.
- `FACTORY_TEST_HC=real python3 tests/test_factory.py` at `4cb4d55` passed 555 tests, with 195 skipped and all 33 real-hc contract checks run.
- Private rodeo smoke and the four cross-team cases passed at `32255f5`. The later commit changes only the case 14 collector.
