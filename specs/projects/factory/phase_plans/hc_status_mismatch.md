# #184 · Make the real-core guard conformance test deterministic

Base `cb1faf8` (v2.0.2). Change only `HcBackendTests.test_real_replies_conform` in `tests/test_factory.py`. Use the existing `works_forever` fake agent. Check both guard directions at points where this terminal cannot change state on its own.

## Why the current test flakes

The existing `terminal.send("hello")` submits one input. The subsequent `terminal.keys(["enter"])` submits an empty input. The default `reports` agent emits `working` and then `idle` for each. `self.state(term, "idle")` can therefore observe the gap between turns. By the time hc evaluates the following `terminal.send(if="working")`, the second input can have put the agent back into `working`. Success is the correct hc response in that sequence.

I reproduced this interleaving on a private hc 0.1.20 core at the base commit. In a scratch copy, I paused the fake just before it reported working for the empty input. Its input log held `["hello", ""]`, and hc reported idle at turn 1. Releasing it produced working at turn 1, and the guarded send succeeded with `started: true`. The pause only controlled scheduling. The CI failures did not record a state trace of their own.

## Implementation

1. Launch the fake with `term, _ = self.launch("works_forever")`. The existing real-core launch helper waits for startup and initial idle. At the existing position immediately before the checked `terminal.send("hello")`, use `self.assert_hc_error("status_mismatch", hc.call, "terminal.send", {**target, "text": "x", "if": "working"})`. No input has been submitted on this terminal yet. This preserves the original idle-target guard check from the wire contract.
2. Keep the successful send, separate Enter, read, label, keep and invalid-parameter calls. `works_forever` reports working on a submission and stays working on any later submission. Replace the old late idle wait with `self.state(term, "working")`. At that point require the same exact error kind for a send guarded with `"if": "idle"`. Keep the remaining error and cleanup checks as written.

A sleep or extra idle sample still lets the second turn start after the check. Dropping the Enter would remove the real `terminal.keys` reply from the conformance test. There is no need to change the OSC agent, the fake core, Factory's RPC client or the recorded schema.

## Verification

- On a private real core, repeat the revised method at least 30 times and run the full `HcBackendTests` class. A scratch implementation passed those 45 test executions on hc 0.1.20.
- Run the normal fake and private real suites on the implementation head. Keep the existing checks for unknown guard words, `blocked`, `finished` and reply shapes intact.
- This repairs the timing of an existing protocol test. Its decisive check runs in real-core CI. The owner runs the combined real QA after all three tickets merge.
