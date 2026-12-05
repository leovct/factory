#!/usr/bin/env python3
"""The QA gate's runner (specs/projects/factory/phase_plans/qa_gate.md). A local QA the owner runs; never CI.

    python3 tests/qa.py list
    python3 tests/qa.py run --fake                     # unit rows only; no hc, login or network
    python3 tests/qa.py run --rehearse                 # each replay scenario with fake agents: checks the driver only
    python3 tests/qa.py run --real --candidate DIR --sha SHA [--only QA-001,...] [--evidence DIR]   # outside a sandbox
    python3 tests/qa.py judge DIR [--out FILE]         # judge a saved run again from what it saved, with no agents
    python3 tests/qa.py compare OLD NEW                # result files, or: compare --sha OLD NEW --mode fake|real

Verdicts come from saved records only: pass (the assertion held, with the records it read), fail (the records
contradict it) or not_run (a precondition never held or the proof is missing; never a pass). An observed row is
reported and compared and never counts toward the gate. Each attempt writes its own result file,
tests/qa-results/<candidate sha>-<fake|real>-<run id>.json, and a run's evidence stays in its own new folder outside
/tmp and both checkouts. A real run is refused unless the candidate's checklist and judging files are the runner's.

run and judge exit 0 when every gating row in scope passed, 1 when any failed, 2 when none failed but any was not_run.
The scope is the unit rows in fake mode, and every row but observed and unexercised ones in real mode; the last line
says which, for example "gate: fail (2 fail, 3 not_run)".
"""
import argparse
import hashlib
import importlib.util
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import tomllib

ROOT = pathlib.Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"
CHECKLIST = TESTS / "qa.toml"
RESULTS = TESTS / "qa-results"        # where result files are committed; a run writes outside the candidate
VERDICTS = ("pass", "fail", "not_run")
BY = {"unit": ("test",), "live": ("case", "subcase", "role", "harnesses"), "e2e": ("tracker", "operator"),
      "replay": ("scenario", "assert"), "unexercised": ("why",)}
ID = re.compile(r"QA-\d{3}")
RUNNER_FILES = ("qa.toml", "qa.py", "replay.py", "live.py", "e2e.py")   # the checklist and everything that judges
BOUND = 300


def bounded(text):
    text = str(text)
    return text if len(text) <= BOUND else text[:BOUND - 3] + "..."


def sha256(path):
    try:
        return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def module(name, path):
    """A module from a file, imported once, without writing bytecode into the checkout."""
    if name in sys.modules:
        return sys.modules[name]
    sys.dont_write_bytecode = True
    if str(path.parent) not in sys.path:
        sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location(name, path)
    loaded = importlib.util.module_from_spec(spec)
    sys.modules[name] = loaded
    spec.loader.exec_module(loaded)
    return loaded


# ---------------------------------------------------------------- the checklist

def load(path=CHECKLIST):
    with open(path, "rb") as stream:
        return tomllib.load(stream).get("check", [])


def unit_tests(path=TESTS / "test_factory.py"):
    """Class.test names defined in the unit suite, read without importing it."""
    names, current = set(), None
    for line in pathlib.Path(path).read_text().splitlines():
        if match := re.match(r"class (\w+)\(", line):
            current = match[1]
        elif (match := re.match(r"    def (test_\w+)\(", line)) and current:
            names.add(f"{current}.{match[1]}")
    return names


def problems(checks, *, tests, cases, assertions, live=None):
    """Why the checklist is not well formed: [] when it is.
    cases: {case: {subcase, ...}} (live.CASES); assertions: {scenario: {assertion, ...}} (replay);
    live: the live module, whose REJUDGE and BETWEEN_TURNS predicates count as validators."""
    found, seen = [], set()
    for n, check in enumerate(checks, 1):
        ident = check.get("id")
        where = f"row {n} ({ident})"
        if not (isinstance(ident, str) and ID.fullmatch(ident)):
            found.append(f"{where}: id must look like QA-001")
        elif ident in seen:
            found.append(f"{where}: id is used twice")
        seen.add(ident)
        for key in ("rule", "source"):
            if not (isinstance(check.get(key), str) and check[key].strip()):
                found.append(f"{where}: {key} is missing")
        by = check.get("by")
        if by not in BY:
            found.append(f"{where}: by must be one of {', '.join(BY)}")
            continue
        missing = [key for key in BY[by] if key not in check]
        if missing:
            found.append(f"{where}: a {by} row needs {', '.join(missing)}")
            continue
        if by == "unit" and check["test"] not in tests:
            found.append(f"{where}: no test {check['test']}")
        elif by == "live" and check["subcase"] not in cases.get(check["case"], ()):
            found.append(f"{where}: live case {check['case']} has no subcase {check['subcase']}")
        elif by == "live" and not (check["harnesses"] and all(isinstance(h, str) for h in check["harnesses"])):
            found.append(f"{where}: harnesses must name at least one harness")
        elif by == "live" and live_validator(check, live) is None:
            found.append(f"{where}: no saved-proof validator for {' '.join(map(str, live_key(check)))}")
        elif by == "replay" and check["assert"] not in assertions.get(check["scenario"], ()):
            found.append(f"{where}: replay scenario {check['scenario']} has no assertion {check['assert']}")
        elif by == "e2e" and check["tracker"] != "file":
            found.append(f"{where}: only the file tracker is run (the GitHub login is not approved)")
        elif by == "unexercised" and not str(check["why"]).strip():
            found.append(f"{where}: an unexercised row needs a reason")
        if "observed" in check and not isinstance(check["observed"], bool):
            found.append(f"{where}: observed must be true or false")
    return found


def known_cases():
    live = module("live", TESTS / "live.py")
    return {case: {name for name, _, _ in subs} for case, subs in live.CASES.items()}


def known_assertions():
    replay = module("replay", TESTS / "replay.py")
    return {name: set(scenario.assertions) for name, scenario in replay.SCENARIOS.items()}


def validate(checks):
    found = problems(checks, tests=unit_tests(), cases=known_cases(), assertions=known_assertions(),
                     live=module("live", TESTS / "live.py"))
    if found:
        raise SystemExit("tests/qa.toml is not well formed:\n  " + "\n  ".join(found))


# ---------------------------------------------------------------- verdicts

def verdict(check, status, reason=None, refs=(), evidence=None):
    if status not in VERDICTS:
        raise ValueError(f"unknown verdict {status}")
    if status != "pass" and not reason:
        raise ValueError(f"a {status} verdict needs a reason")
    row = {"id": check["id"], "by": check["by"], "verdict": status, "observed": bool(check.get("observed"))}
    if reason:
        row["reason"] = bounded(reason)
    if refs:
        row["refs"] = list(refs)
    if evidence:
        row["evidence"] = str(evidence)
    return row


def fold(statuses):
    """Several harnesses for one row: any fail is a fail, else any not_run is not_run, else pass."""
    statuses = list(statuses)
    if not statuses:
        return "not_run"
    return "fail" if "fail" in statuses else "not_run" if "not_run" in statuses else "pass"


def judge_unit(check, results):
    """results: the saved unit.json, {Class.test: {"status": pass|fail|error|skipped, "detail": ...}}."""
    saved = (results or {}).get(check["test"])
    if not isinstance(saved, dict) or saved.get("status") not in ("pass", "fail", "error", "skipped"):
        return verdict(check, "not_run", "no saved result for this test")
    if saved["status"] == "pass":
        return verdict(check, "pass", refs=[check["test"]])
    if saved["status"] == "skipped":
        return verdict(check, "not_run", f"skipped: {saved.get('detail') or 'no reason'}")
    return verdict(check, "fail", f"{saved['status']}: {saved.get('detail') or 'no detail'}", refs=[check["test"]])


# A saved live verdict is kept only when its proof holds the fields its row needs and they agree with its status.
# A saved pass needs every recorded condition the driver's own pass rule checked; a saved fail needs the proof present
# (a failure the saved fields cannot show stays a failure: it never becomes a pass). Otherwise: not_run.

def _delivered(outcome):
    return isinstance(outcome, (list, tuple)) and outcome[:1] == ["delivered"] or (
        isinstance(outcome, dict) and outcome.get("o") == "delivered")


def _replace_waiting(p):
    """Outcomes only: the saved receipt tokens do not say which copy was acted on (ReplaceTests decides that)."""
    out = p.get("outcomes") or {}
    return (p.get("queued_before_replace") is True and p.get("say_line") is True and isinstance(p.get("new"), int)
            and isinstance(p.get("old"), int) and p["old"] != p["new"]
            and list(out.get("old") or ()) == ["dropped", f"replaced by message {p['new']}"]
            and _delivered(list(out.get("new") or ())))


def _drop_one(p):
    """Outcomes only: the saved action tokens are not mapped to message IDs (ReplaceTests decides the order)."""
    ids, out = p.get("ids") or [], [list(o or ()) for o in p.get("outcomes") or []]
    return (len(ids) == 3 and len(set(ids)) == 3 and len(out) == 3 and p.get("queued_before_drop") is True
            and p.get("drop_exit") == 0
            and str(p.get("drop_output", "")).strip() == f"message {ids[1]} for @lead-dev: dropped"
            and out[1][:1] == ["dropped"] and str((out[1] + [""])[1]).startswith("dropped by @")
            and out[0][:1] == out[2][:1] == ["delivered"])


def _cancel_report(p):
    return (bool(p.get("reports")) and p.get("queued_held") is True and p.get("held_until_release") is True
            and p.get("release_exit") == 0 and p.get("held_action_count") == 1
            and p.get("task_finished_after_notice") is False and _delivered(list(p.get("notice_outcome") or ())))


def _seen_once(seen):
    return isinstance(seen, dict) and (seen.get("source") != "submitted input" or seen.get("count") == 1)


def _envelope(p):
    out = p.get("outcomes") or {}
    return (len(out) == 2 and all(_delivered(list(o or ())) for o in out.values()) and p.get("same_inbox") is True
            and len(p.get("reply_ids") or ()) == 1 and _seen_once(p.get("ordinary_seen"))
            and _seen_once(p.get("note_seen")))


def _batch(p):
    deliveries = p.get("deliveries") or []
    turns = {d.get("turn") for d in deliveries if isinstance(d, dict)}
    return (bool(deliveries) and all(isinstance(d, dict) and d.get("o") == "delivered"
                                     and d.get("term") == p.get("terminal") for d in deliveries)
            and p.get("working_at_release") is True
            and all(list(o or ())[:1] == ["queued"] for o in p.get("outcomes_before_release") or [None])
            and p.get("markers_before_release") == [] and len(turns) == 1
            and type(next(iter(turns))) is int and type(p.get("start_turn")) is int
            and next(iter(turns)) > p["start_turn"] and p.get("inputs_with_all_headers") == [True]
            and len(p.get("action_order") or ()) >= 2)


def _linked_answer(p):
    deliveries = p.get("deliveries") or {}
    return (len(p.get("answers") or ()) == 1 and len(deliveries) == 2 and all(_delivered(d) for d in deliveries.values())
            and bool(p.get("seen")) and _seen_once(p.get("seen")))


def _quiet_names_missing(p):
    return (isinstance(p.get("note"), int) and p.get("quiet_delivered") is True
            and p.get("quiet_only_missing_reviewer") is True)


def _waiver_survives_restart(p):
    return p.get("waive_exit") == 0 and bool(p.get("keeper_restart")) and p.get("closed_after_restart") is True


def _deferred_update(p):
    """Both full update envelopes ride with one ordinary message: two distinct updates, each recorded queued, a
    distinct waking message, and three started receipts on one real terminal at one turn."""
    updates, wake, deliveries = p["updates"], p.get("wake"), p["deliveries"]
    queued = p["queued"] if isinstance(p["queued"], dict) else {}
    terms = {d.get("term") for d in deliveries if isinstance(d, dict)}
    turns = {d.get("turn") for d in deliveries if isinstance(d, dict)}
    before, after = p["before_turn"], p["after_turn"]
    return (isinstance(updates, list) and len(updates) == 2 and all(type(u) is int for u in updates)
            and len(set(updates)) == 2 and type(wake) is int and wake not in updates
            and set(queued) == {str(u) for u in updates}
            and all(list(o or ())[:1] == ["queued"] for o in queued.values())
            and bool(p["keeper_restart"]) and p["absent"] is True and p["inbox_proved"] is True
            and isinstance(deliveries, list) and len(deliveries) == 3
            and all(isinstance(d, dict) and d.get("o") == "delivered" and d.get("started") is True for d in deliveries)
            and len(terms) == 1 and isinstance(next(iter(terms)), str) and bool(next(iter(terms)))
            and len(turns) == 1 and type(next(iter(turns))) is int
            and type(before) is int and type(after) is int and after > before and next(iter(turns)) >= before
            and p["full_envelopes"] is True)


def _resumed(p):
    """down then up: both exit 0, a new terminal, and Factory's own "resumed" line."""
    return p["down_exit"] == 0 and p["up_exit"] == 0 and p["replaced"] is True and p["resumed"] is True


def _pending_restart(p):
    """Queued on a blocked member before the kill and after the restart, nothing typed while blocked, each stored ID
    acted on once and delivered, a new keeper, and one note for the episode."""
    return (p["keeper_replaced"] is True and p["typed_while_blocked"] is False and p["counts"] == [1, 1]
            and p["queued_blocked_before_kill"] is True and p["queued_after_restart"] is True
            and len(p["final_outcomes"]) == 2 and all(_delivered(list(f or ())) for f in p["final_outcomes"])
            and p["notes"]["before"] == p["notes"]["after"] == 1)


def _idle_latency(p):
    """live.py's own rule over the saved trials (judge_latency)."""
    return module("live", TESTS / "live.py").judge_latency(p["trials"])[0] == "pass"


def _claude_mentions(p):
    """The legacy header reproduces the peer suggestion (the positive control); every control keeps its text and
    sends nothing natively; Factory's bare header and bare body names suggest no peer."""
    controls = ("legacy_header", "sole_body_mention", "bare_header", "bare_body_with_literals")
    return (p["legacy_header"]["peer_mention"] is True
            and all(p[k]["literal"] is True and p[k]["native_send"] is False for k in controls)
            and p["bare_header"]["peer_mention"] is False and p["bare_body_with_literals"]["peer_mention"] is False)


def _deferred_overflow(p):
    update, receipt = p.get("update"), p.get("waking_receipt") or {}
    return (type(update) is int and p.get("quiet_counted") is True and (p.get("before") or {}).get("o") == "queued"
            and (p.get("after") or {}).get("o") == "delivered" and receipt.get("o") == "delivered"
            and receipt.get("missed") == [update] and p.get("separate_inputs") is True)


def _long_messages_start(p):
    """#316: the startup brief and the same brief sent again, each 100 lines or more, were delivered to the member's
    terminal and started its turn, and the long message's markers were acted on in order."""
    briefs = p["briefs"]
    initial, resent = briefs["initial"], briefs["resent"]
    return (all(b["o"] == "delivered" and b["started"] is True and b["lines"] >= 100
                and b["term"] == briefs["member_term"] for b in (initial, resent))
            and resent["id"] > initial["id"] and p["order"] == [0, 1, 2])


# (case, subcase) or (case, subcase, fact) -> a predicate over the saved proof that checks values and how they
# relate. live.PROOF_NEEDED only names fields, so it is never one; live.REJUDGE and live.BETWEEN_TURNS are reused
# where they have the subcase. A fact row (case 15) judges one named fact of a proof that holds several.
# Each entry: the paths the rule reads, then its predicate. A dotted path ("outcomes.old") steps into dicts; it is
# present when every step exists and the last value is not None (a driver writes None for what it could not observe).
# A trailing + also needs a non-empty list, dict or string, where empty would mean nothing was observed; without it,
# empty is itself the observation (markers_before_release must be [] for a pass). Any absent path is not_run.
LIVE_VALIDATORS = {
    (11, "replace-waiting"): (("queued_before_replace", "say_line", "old", "new", "outcomes.old", "outcomes.new"),
                              _replace_waiting),
    (11, "drop-one"): (("ids+", "outcomes+", "queued_before_drop", "drop_exit", "drop_output+"), _drop_one),
    (12, "cancel-report"): (("reports+", "queued_held", "held_until_release", "release_exit", "held_action_count",
                             "task_finished_after_notice", "notice_outcome+"), _cancel_report),
    (13, "envelope"): (("outcomes+", "same_inbox", "reply_ids", "ordinary_seen", "note_seen"), _envelope),
    (14, "batch"): (("deliveries+", "terminal+", "working_at_release", "outcomes_before_release+",
                     "markers_before_release", "start_turn", "inputs_with_all_headers", "action_order"), _batch),
    (15, "linked-replies", "linked-answer"): (("answers+", "deliveries+", "seen"), _linked_answer),
    (15, "linked-replies", "quiet-names-missing"): (("note", "quiet_delivered", "quiet_only_missing_reviewer"),
                                                    _quiet_names_missing),
    (15, "linked-replies", "waiver-survives-restart"): (("waive_exit", "keeper_restart+", "closed_after_restart"),
                                                        _waiver_survives_restart),
    (6, "resume"): (("down_exit", "up_exit", "replaced", "resumed"), _resumed),
    (7, "multiline", "long-messages-start"): (
        ("order", "briefs.member_term",
         *(f"briefs.{b}.{k}" for b in ("initial", "resent") for k in ("id", "lines", "o", "started", "term"))),
        _long_messages_start),
    (7, "pending-restart"): (("keeper_replaced", "typed_while_blocked", "counts+", "queued_blocked_before_kill",
                              "queued_after_restart", "final_outcomes+", "notes.before", "notes.after"),
                             _pending_restart),
    (10, "idle-latency"): (("trials+",), _idle_latency),
    (13, "claude-mentions"): (tuple(f"{k}.{field}" for k in ("legacy_header", "sole_body_mention", "bare_header",
                                                             "bare_body_with_literals")
                                    for field in ("peer_mention", "literal", "native_send")), _claude_mentions),
    (16, "deferred-update"): (("keeper_restart+", "absent", "inbox_proved", "queued+", "deliveries+", "updates+", "wake",
                               "before_turn", "after_turn", "full_envelopes"), _deferred_update),
    (16, "deferred-overflow"): (("update", "quiet_counted", "before.o", "after.o", "waking_receipt.o",
                                 "separate_inputs"), _deferred_overflow)}


def proof_has(proof, path):
    """Whether a saved proof holds this path (see LIVE_VALIDATORS)."""
    needs_content = path.endswith("+")
    value = proof
    for step in path.rstrip("+").split("."):
        if not isinstance(value, dict) or step not in value:
            return False
        value = value[step]
    if value is None:
        return False
    return not needs_content or (isinstance(value, (list, dict, str)) and len(value) > 0)


def live_key(check):
    return (check["case"], check["subcase"], check["fact"]) if "fact" in check else (check["case"], check["subcase"])


def live_validator(check, live=None):
    """(the paths it reads, predicate) for a live row, or None. live.py's REJUDGE and BETWEEN_TURNS predicates name
    no paths: their own checks decide completeness."""
    key = live_key(check)
    if key in LIVE_VALIDATORS:
        return LIVE_VALIDATORS[key]
    if live is not None and "fact" not in check:
        found = getattr(live, "REJUDGE", {}).get(key) or getattr(live, "BETWEEN_TURNS", {}).get(key)
        return ((), found) if found else None
    return None


def judge_live_row(check, saved, live=None):
    """One harness's saved row from live.py qualify --json, judged again: (status, reason).
    The proof must hold every field the rule reads, else not_run. A saved pass is kept when the predicate holds and a
    saved fail when it does not; a status the proof contradicts is not_run. A fact row (one named fact of a proof that
    holds several) is decided by its fact alone: pass when it holds, fail when it does not."""
    if not isinstance(saved, dict):
        return "not_run", "no saved row"
    status = saved.get("status")
    if status == "not_run":
        return "not_run", saved.get("reason") or "not run"
    if status not in ("pass", "fail"):
        return "not_run", f"saved status {status!r}"
    proof = saved.get("proof")
    if not isinstance(proof, dict) or not proof:
        return "not_run", "no saved proof"
    paths, predicate = live_validator(check, live)
    absent = [path.rstrip("+") for path in paths if not proof_has(proof, path)]
    if absent:
        return "not_run", f"the saved proof lacks {', '.join(absent)}"
    try:
        holds = bool(predicate(proof))
    except (AttributeError, IndexError, KeyError, TypeError, ValueError) as error:
        return "not_run", f"the saved proof cannot be read: {bounded(error)}"
    if "fact" in check:
        return ("pass", None) if holds else ("fail", f"the saved proof contradicts {check['fact']}")
    if status == "pass" and not holds:
        return "not_run", "the saved pass is contradicted by its proof"
    if status == "fail" and holds:
        return "not_run", "the saved fail is contradicted by its proof"
    return status, (saved.get("reason") or "failed") if status == "fail" else None


def judge_live(check, folder):
    statuses, reasons, refs = [], [], []
    for harness in check["harnesses"]:
        path = pathlib.Path(folder) / "live" / f"{check['role']}-{harness}.json"
        try:
            rows = json.loads(path.read_text()).get("rows") or []
        except (OSError, ValueError):
            rows = []
        saved = next((r for r in rows if (r.get("case"), r.get("subcase"), r.get("role"), r.get("harness"))
                      == (check["case"], check["subcase"], check["role"], harness)), None)
        status, reason = judge_live_row(check, saved, module("live", TESTS / "live.py"))
        statuses.append(status)
        if reason:
            reasons.append(f"{harness}: {reason}")
        refs.append(f"{path.name}: case {check['case']} {check['subcase']} {harness}")
    status = fold(statuses)
    reason = None if status == "pass" else "; ".join(reasons) or f"{status} with no saved reason"
    return verdict(check, status, reason, refs=refs, evidence=pathlib.Path(folder) / "live")


def judge_e2e(check, folder, expected_sha=None):
    """The e2e row from the driver's saved result and its private Evidence snapshot (e2e.py --evidence-json): kept
    only when e2e.judge on the snapshot gives the saved rows again."""
    folder = pathlib.Path(folder) / "e2e"
    e2e = module("e2e", TESTS / "e2e.py")
    try:
        saved = json.loads((folder / "result.json").read_text())
        raw = (folder / "evidence.json").read_bytes()
        snapshot = json.loads(raw)
    except (OSError, ValueError):
        return verdict(check, "not_run", "no saved e2e result and evidence snapshot", evidence=folder)
    digest = hashlib.sha256(raw).hexdigest()
    if expected_sha is not None and digest != expected_sha:
        return verdict(check, "not_run", "the evidence snapshot is not the one this run recorded", evidence=folder)
    try:
        rows = e2e.judge(e2e.evidence_from(snapshot))
    except (KeyError, TypeError, ValueError) as error:
        return verdict(check, "not_run", f"the evidence snapshot cannot be read: {bounded(error)}", evidence=folder)
    if rows != saved.get("rows"):
        return verdict(check, "not_run", "the saved rows differ from a judge of the saved evidence", evidence=folder)
    failed = [r for r in rows if r["status"] not in ("pass", "measured")]
    refs = [f"evidence.json sha256 {digest}",
            *(f"{r['name']}{' ' + r['item'] if r.get('item') else ''}: {r['status']}" for r in rows)]
    # The run's overall status can fail outside its rows (an installed Factory seen, a sampler error): it is never
    # promoted, and one that disagrees with the rows is not evidence of either.
    overall, detail = saved.get("status"), saved.get("detail")
    if overall not in ("pass", "fail", "not_run"):
        return verdict(check, "not_run", f"no saved overall status ({overall!r})", refs=refs, evidence=folder)
    if overall != "pass":
        return verdict(check, overall, f"the run's status is {overall}: {detail or 'no detail saved'}", refs=refs,
                       evidence=folder)
    if not failed:
        return verdict(check, "pass", refs=refs, evidence=folder)
    return verdict(check, "not_run", "the run's status is pass but its rows are not: "
                   + "; ".join(f"{r['name']}: {r['status']}" for r in failed), refs=refs, evidence=folder)


def judge_replay(check, folder):
    replay = module("replay", TESTS / "replay.py")
    scenario = replay.SCENARIOS[check["scenario"]]
    path = pathlib.Path(folder) / "replay" / check["scenario"]
    if not (path / "manifest.json").exists():
        return verdict(check, "not_run", "the scenario was not run", evidence=path)
    status, reason, refs = scenario.assertions[check["assert"]](path)
    return verdict(check, status, reason, refs=refs, evidence=path)


def judge_check(check, folder, unit_results, recorded=None):
    by = check["by"]
    if by == "unit":
        return judge_unit(check, unit_results)
    if by == "live":
        return judge_live(check, folder)
    if by == "e2e":
        return judge_e2e(check, folder, (recorded or {}).get("e2e_evidence_sha256"))
    if by == "replay":
        return judge_replay(check, folder)
    return verdict(check, "not_run", f"unexercised: {check['why']}")


def runner_hashes(root=ROOT):
    """SHA-256 of the checklist and of every file that judges, in a checkout."""
    return {name: sha256(pathlib.Path(root) / "tests" / name) for name in RUNNER_FILES}


def gate(rows, mode):
    """(exit code, last line). The scope is the unit rows in fake mode, and every row but observed and unexercised
    ones in real mode: 0 when all of it passed, 1 when any failed, 2 when none failed but any was not_run."""
    scope = [r for r in rows if not r["observed"] and r["by"] != "unexercised"
             and (mode == "real" or r["by"] == "unit")]
    failed = sum(r["verdict"] == "fail" for r in scope)
    missing = sum(r["verdict"] == "not_run" for r in scope)
    if not scope:                             # nothing gating was proved
        return 2, "gate: not_run (0 rows)"
    if failed:
        return 1, f"gate: fail ({failed} fail, {missing} not_run)"
    if missing:
        return 2, f"gate: not_run ({missing} not_run)"
    return 0, f"gate: pass ({len(scope)} rows)"


def judge_folder(folder, checks, mode):
    """Every selected row from what the run saved in folder, and nothing else."""
    folder = pathlib.Path(folder)
    try:
        unit_results = json.loads((folder / "unit.json").read_text())
    except (OSError, ValueError):
        unit_results = None
    try:
        recorded = json.loads((folder / "recorded.json").read_text())
    except (OSError, ValueError):
        recorded = {}
    rows = []
    for check in checks:
        if mode == "fake" and check["by"] not in ("unit", "unexercised"):
            rows.append(verdict(check, "not_run", "real mode only"))
        elif check["by"] == "e2e" and "e2e_evidence_sha256" not in recorded:
            rows.append(verdict(check, "not_run", "the run recorded no e2e evidence snapshot", evidence=folder / "e2e"))
        else:
            rows.append(judge_check(check, folder, unit_results, recorded))
    return rows


def write_new(path, data):
    """Create path (O_EXCL): an existing file, whatever it is, is never replaced."""
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        raise SystemExit(f"{path} already exists: a re-judge writes only a new file") from None
    with os.fdopen(descriptor, "w") as stream:
        stream.write(json.dumps(data, indent=1) + "\n")


def refuse_run_files(out, folder):
    """A re-judge never writes over the run's own result file or anything in its evidence folder, by any path that
    names them (a symlink, a relative path, a hard link)."""
    out, folder = pathlib.Path(out), pathlib.Path(folder).resolve()
    target = out.resolve()
    if target == folder or folder in target.parents:
        raise SystemExit(f"--out must be outside the run's evidence folder {folder}")
    try:
        result = json.loads((folder / "run.json").read_text()).get("result")
    except (OSError, ValueError):
        result = None
    if result:
        own = pathlib.Path(result)
        same = target == own.resolve()
        if not same and out.exists() and own.exists():
            same = os.path.samefile(out, own)
        if same:
            raise SystemExit(f"--out names the run's own result file {own}: a re-judge never writes over it")


def judge_saved(folder, checks, *, current=False):
    """A saved run judged again: (rows, mode, the run's recorded hashes, the files that differ now). Only the rows the
    run selected are judged. By default its rows are judged only by the files that judged it: with any of them
    changed since, every row is not_run. current=True judges with today's files instead, and says which differ.
    Nothing of the run's own is written."""
    saved = json.loads((pathlib.Path(folder) / "run.json").read_text())
    recorded = saved.get("hashes") or {}
    chosen = [c for c in checks if c["id"] in set(saved["checks"])]
    differ = [name for name, digest in runner_hashes(ROOT).items() if recorded.get(name) != digest]
    if differ and not current:
        why = f"judged by other files than the run recorded ({', '.join(differ)})"
        return [verdict(c, "not_run", why) for c in chosen], saved["mode"], recorded, differ
    return judge_folder(folder, chosen, saved["mode"]), saved["mode"], recorded, differ


# ---------------------------------------------------------------- running

def run_unit_tests(names, candidate):
    """{Class.test: {"status", "detail"}} from one subprocess of the candidate's own suite."""
    if not names:
        return {}
    done = subprocess.run([sys.executable, "-B", str(pathlib.Path(__file__).resolve()), "_unit",
                           "--suite", str(candidate / "tests"), *sorted(names)],
                          cwd=candidate, capture_output=True, text=True, timeout=3600, check=False)
    try:
        return json.loads(done.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        return {name: {"status": "error", "detail": bounded(done.stderr[-BOUND:] or "the suite did not run")}
                for name in names}


def _unit_main(suite, names):
    """Run named tests of tests/test_factory.py in this process and print one JSON line."""
    import unittest
    sys.path.insert(0, suite)
    sys.dont_write_bytecode = True
    import test_factory
    results = {}

    class Collect(unittest.TestResult):
        def addSuccess(self, test):
            results[test.id().split(".", 1)[1]] = {"status": "pass"}

        def addFailure(self, test, err):
            results[test.id().split(".", 1)[1]] = {"status": "fail", "detail": bounded(err[1])}

        def addError(self, test, err):
            results[test.id().split(".", 1)[1]] = {"status": "error", "detail": bounded(err[1])}

        def addSkip(self, test, reason):
            results[test.id().split(".", 1)[1]] = {"status": "skipped", "detail": bounded(reason)}

    loader = unittest.TestLoader()
    for name in names:
        try:
            suite_ = loader.loadTestsFromName(name, test_factory)
        except (AttributeError, ImportError) as error:
            results[name] = {"status": "error", "detail": bounded(error)}
            continue
        with open(os.devnull, "w") as quiet:
            stdout, stderr = sys.stdout, sys.stderr
            sys.stdout = sys.stderr = quiet
            try:
                suite_.run(Collect())
            finally:
                sys.stdout, sys.stderr = stdout, stderr
    print(json.dumps(results))


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, check=False).stdout.strip()


def candidate_problems(candidate, sha=None):
    """The rules of a real run for the candidate checkout: [] when they hold."""
    found = []
    head = git(candidate, "rev-parse", "HEAD")
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        return [f"{candidate} is not a git checkout"]
    if sha and not head.startswith(sha):
        found.append(f"the candidate is at {head}, not {sha}")
    if subprocess.run(["git", "-C", str(candidate), "symbolic-ref", "-q", "HEAD"], capture_output=True,
                      check=False).returncode == 0:
        found.append("the candidate must be a detached checkout")
    if git(candidate, "status", "--porcelain=v1", "--untracked-files=all"):
        found.append("the candidate has changes or untracked files")
    return found


def run_id():
    """Unique per attempt and sortable by start: UTC second, then nanoseconds within it, then the process."""
    now = time.time_ns()
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now / 1e9)) + f"-{now % 10**9:09d}-{os.getpid()}"


def result_path(sha, mode, ident, results=RESULTS):
    return pathlib.Path(results) / f"{sha}-{mode}-{ident}.json"


def write_result(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(data, indent=1) + "\n")
    os.replace(temporary, path)


def factory_version(candidate):
    try:
        return module("qa_candidate_factory", candidate / "skill/scripts/factory.py").VERSION
    except Exception as error:                 # noqa: BLE001 -- recorded, never fatal for the record
        return f"unreadable: {bounded(error)}"


def start_result(mode, candidate, checks, ident, evidence, results=RESULTS):
    sha = git(candidate, "rev-parse", "HEAD")
    data = {"run_id": ident, "mode": mode, "candidate": sha, "candidate_dirty": bool(git(candidate, "status", "--porcelain")),
            "factory_version": factory_version(candidate), "complete": False,
            "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "finished": None,
            "hashes": runner_hashes(ROOT),         # what judged: a real run's candidate holds the same files
            "harnesses": {}, "evidence": str(evidence), "rows": []}
    path = result_path(sha, mode, ident, results)
    write_result(path, data)
    return path, data


def finish_result(path, data, rows, harnesses=None):
    data.update(rows=rows, complete=True, finished=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    if harnesses:
        data["harnesses"] = harnesses
    write_result(path, data)


def state_base():
    return pathlib.Path(os.environ.get("XDG_STATE_HOME") or pathlib.Path.home() / ".local/state") / "factory-qa"


def default_evidence(ident):
    return state_base() / ident


def results_folder(given, candidate):
    """Where a run writes its result file: never inside the candidate, whose checks need it clean all run long."""
    path = (pathlib.Path(given) if given else state_base() / "results").resolve()   # one rule for both
    candidate = pathlib.Path(candidate).resolve()
    if path == candidate or candidate in path.parents:
        raise SystemExit(f"results must be written outside the candidate checkout, not {path}")
    return path


def private_folder(path, candidate=ROOT):
    """A new, empty, mode-700 folder for one attempt, outside /tmp, the runner's checkout and the candidate's. An
    attempt never reads or overwrites another's files."""
    path = pathlib.Path(path).resolve()
    for outside in (pathlib.Path("/tmp"), ROOT.resolve(), pathlib.Path(candidate).resolve()):
        if path == outside or outside in path.parents:
            raise SystemExit(f"evidence must stay outside /tmp, the runner's checkout and the candidate's: {path}")
    if path.exists() and (not path.is_dir() or any(path.iterdir())):
        raise SystemExit(f"{path} already holds another attempt's files: give a new folder")
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def run(args, checks):
    candidate = pathlib.Path(args.candidate).resolve()
    if args.real and not args.sha:
        raise SystemExit("run --real needs --sha: the commit the candidate must be at")
    if args.only:
        wanted = set(args.only.split(","))
        unknown = wanted - {c["id"] for c in checks}
        if unknown:
            raise SystemExit(f"no such rows: {', '.join(sorted(unknown))}")
        checks = [c for c in checks if c["id"] in wanted]
    mode = "real" if args.real else "fake"
    if args.real:
        found = candidate_problems(candidate, args.sha)
        differ = [name for name, digest in runner_hashes(candidate).items() if runner_hashes(ROOT)[name] != digest]
        if differ:
            found.append(f"the candidate's {', '.join(differ)} differ from the runner's, which would judge it")
        if found:
            raise SystemExit("refused: " + "; ".join(found))
    ident = run_id()
    results = results_folder(args.results, candidate)
    evidence = private_folder(args.evidence or default_evidence(ident), candidate)
    path, data = start_result(mode, candidate, checks, ident, evidence, results)
    units = {c["test"] for c in checks if c["by"] == "unit"}
    write_result(evidence / "unit.json", run_unit_tests(units, candidate))
    harnesses = {}
    if args.real:
        harnesses = run_real_drivers(candidate, checks, evidence)
    rows = judge_folder(evidence, checks, mode)
    finish_result(path, data, rows, harnesses)
    write_result(evidence / "run.json", {"run_id": ident, "mode": mode, "candidate": data["candidate"],
                                         "checks": [c["id"] for c in checks], "result": str(path),
                                         "hashes": data["hashes"]})
    print_rows(rows)
    print(f"result: {path}")
    code, line = gate(rows, mode)
    print(line)
    return code


def run_real_drivers(candidate, checks, evidence):
    """Each live profile, the e2e run and each replay scenario the selected rows need, once."""
    versions = {}
    profiles = {}

    def keep_versions(data):
        """live.Qualification's record: each profile's harness version and model; hc and rodeo at the top level."""
        for profile in data.get("profiles") or ():
            versions[f"{profile.get('role')}-{profile.get('harness')}"] = {
                key: profile.get(key) for key in ("model", "version", "thinking") if profile.get(key) is not None}
        for key in ("hc_version", "rodeo_version"):
            if data.get(key) is not None:
                versions[key] = data[key]
    for check in checks:
        if check["by"] == "live":
            for harness in check["harnesses"]:
                profiles.setdefault((check["role"], harness), set()).add(check["case"])
    (evidence / "live").mkdir(exist_ok=True)
    for (role, harness), cases in sorted(profiles.items()):
        out = evidence / "live" / f"{role}-{harness}.json"
        command = [sys.executable, "-B", str(candidate / "tests/live.py"), "qualify", harness, "--role", role,
                   "--json", str(out)]
        for case in sorted(cases):
            command += ["--case", str(case)]
        subprocess.run(command, cwd=candidate, check=False)
        try:
            keep_versions(json.loads(out.read_text()))
        except (OSError, ValueError):
            pass
    for check in checks:
        if check["by"] == "e2e":
            folder = evidence / "e2e"
            folder.mkdir(exist_ok=True)
            subprocess.run([sys.executable, "-B", str(candidate / "tests/live.py"), "e2e", "--tracker", "file",
                            "--operator", check["operator"], "--json", str(folder / "result.json"),
                            "--evidence-json", str(folder / "evidence.json")], cwd=candidate, check=False)
            digest = sha256(folder / "evidence.json")
            if digest:
                write_result(evidence / "recorded.json", {"e2e_evidence_sha256": digest})
            try:
                keep_versions(json.loads((folder / "result.json").read_text()))
            except (OSError, ValueError):
                pass
            break
    for scenario in sorted({c["scenario"] for c in checks if c["by"] == "replay"}):
        subprocess.run([sys.executable, "-B", str(candidate / "tests/replay.py"), "run", scenario,
                        "--candidate", str(candidate), "--out", str(evidence / "replay" / scenario)],
                       cwd=candidate, check=False)
    return versions


def rehearse(args):
    """Each replay scenario with fake agents, to check the driver and its assertions still run. Decides no row."""
    replay = module("replay", TESTS / "replay.py")
    candidate = pathlib.Path(args.candidate).resolve()
    evidence = private_folder(args.evidence or default_evidence(run_id() + "-rehearsal"), candidate)
    failed = []
    for name, scenario in replay.SCENARIOS.items():
        out = evidence / name
        done = subprocess.run([sys.executable, "-B", str(candidate / "tests/replay.py"), "run", name, "--fixture",
                               "--candidate", str(candidate), "--out", str(out)], cwd=candidate, check=False)
        try:
            results = {key: fn(out)[0] for key, fn in scenario.assertions.items()}
        except Exception as error:             # noqa: BLE001 -- a rehearsal reports every broken assertion
            results = {"error": bounded(error)}
        ok = done.returncode == 0 and (out / "manifest.json").exists() and "error" not in results
        print(f"{'ok' if ok else 'FAILED'} {name}: driver exit {done.returncode}; assertions {results}")
        if not ok:
            failed.append(name)
    print(f"rehearsal {'failed: ' + ', '.join(failed) if failed else 'ok'} (evidence {evidence})")
    return 1 if failed else 0


def print_rows(rows):
    for row in rows:
        flag = " (observed)" if row["observed"] else ""
        print(f"{row['id']} {row['verdict']}{flag}" + (f": {row['reason']}" if row.get("reason") else ""))


# ---------------------------------------------------------------- compare

def attempts(sha, mode, results=RESULTS):
    """Result files of one candidate (a SHA or prefix) and mode, oldest first."""
    found = []
    for path in pathlib.Path(results).glob(f"{sha}*-{mode}-*.json"):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if data.get("candidate", "").startswith(sha) and data.get("mode") == mode:
            found.append((data.get("run_id") or "", path.name, path, data))
    return [(path, data) for _, _, path, data in sorted(found, key=lambda item: item[:2])]


def newest_complete(sha, mode, results=RESULTS):
    complete = [(path, data) for path, data in attempts(sha, mode, results) if data.get("complete")]
    if not complete:
        raise SystemExit(f"no complete {mode} attempt for {sha}")
    return complete[-1]


def changes(old, new, order=None):
    """[(id, old verdict, new verdict, observed)] for rows whose verdict changed: gate rows first, each part in the
    checklist's file order (order: [id, ...]; rows it does not name come last, by ID)."""
    before = {r["id"]: r for r in old.get("rows", [])}
    after = {r["id"]: r for r in new.get("rows", [])}
    found = []
    for ident in sorted(set(before) | set(after)):
        a, b = before.get(ident), after.get(ident)
        va, vb = (a or {}).get("verdict", "absent"), (b or {}).get("verdict", "absent")
        if va != vb:
            found.append((ident, va, vb, bool((b or a).get("observed"))))
    rank = {ident: n for n, ident in enumerate(order or ())}
    return sorted(found, key=lambda change: (change[3], rank.get(change[0], len(rank)), change[0]))


def compare(old, new, out=print, order=None):
    """Print only the changed rows, in file order; 1 when a gate row left pass."""
    if old.get("mode") != new.get("mode"):
        raise SystemExit("compare needs two results of the same mode")
    found = changes(old, new, order)
    for ident, before, after, observed in found:
        out(f"{ident}{' (observed)' if observed else ''}: {before} -> {after}")
    if not found:
        out("no verdict changed")
    return 1 if any(not observed and before == "pass" for _, before, _, observed in found) else 0


# ---------------------------------------------------------------- command line

def clear_git_environment():
    """No inherited GIT_* variable may point Git elsewhere: the candidate's checks, and every child the run starts
    (unit, rehearse, live, e2e, replay and their fixture writes), work on the paths they name."""
    for key in [key for key in os.environ if key.startswith("GIT_")]:
        del os.environ[key]


def main(argv=None):
    clear_git_environment()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    r = sub.add_parser("run")
    mode = r.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fake", action="store_true")
    mode.add_argument("--rehearse", action="store_true")
    mode.add_argument("--real", action="store_true")
    r.add_argument("--candidate", default=str(ROOT), help="the checkout under test (a real run: clean and detached)")
    r.add_argument("--sha", help="a real run refuses a candidate at any other commit")
    r.add_argument("--only", help="comma-separated row IDs")
    r.add_argument("--evidence", help="a private folder outside /tmp and the repository")
    r.add_argument("--results", help="where to write the result file (default: the state folder's factory-qa/results,"
                   " outside the candidate; copy it into tests/qa-results to commit it)")
    j = sub.add_parser("judge")
    j.add_argument("folder")
    j.add_argument("--out", help="also write the judged rows to this file")
    j.add_argument("--current", action="store_true",
                   help="judge the saved evidence with the current checklist and judges, saying which files differ")
    c = sub.add_parser("compare")
    c.add_argument("old")
    c.add_argument("new")
    c.add_argument("--sha", action="store_true", help="OLD and NEW are candidate SHAs: their newest complete attempts")
    c.add_argument("--mode", choices=("fake", "real"))
    c.add_argument("--results", help="result files to choose from with --sha (default: the state folder's results)")
    u = sub.add_parser("_unit")
    u.add_argument("--suite", required=True)
    u.add_argument("names", nargs="*")
    args = parser.parse_args(argv)
    if args.command == "_unit":
        _unit_main(args.suite, args.names)
        return 0
    checks = load()
    if args.command == "list":
        for check in checks:
            flag = " (observed)" if check.get("observed") else ""
            print(f"{check['id']} {check['by']}{flag}: {check['rule']} [{check['source']}]")
        return 0
    validate(checks)
    if args.command == "run":
        return rehearse(args) if args.rehearse else run(args, checks)
    if args.command == "judge":
        if args.out:
            refuse_run_files(args.out, args.folder)
        rows, mode, recorded, differ = judge_saved(args.folder, checks, current=args.current)
        if args.current:
            print(f"judged with the current files, not the run's: {', '.join(differ) or 'none differ'}")
        print_rows(rows)
        if args.out:
            write_new(pathlib.Path(args.out), {"judged": str(args.folder), "mode": mode, "current": args.current,
                                               "rows": rows, "run_hashes": recorded,
                                               "current_hashes": runner_hashes(ROOT)})
        code, line = gate(rows, mode)
        print(line)
        return code
    if args.sha:
        if not args.mode:
            raise SystemExit("compare --sha needs --mode")
        results = args.results or state_base() / "results"
        old, new = newest_complete(args.old, args.mode, results)[1], newest_complete(args.new, args.mode, results)[1]
    else:
        old, new = (json.loads(pathlib.Path(p).read_text()) for p in (args.old, args.new))
    return compare(old, new, order=[c["id"] for c in checks])


if __name__ == "__main__":
    sys.exit(main())
