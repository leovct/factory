"""Factory tests with fake harnesses and a fake or private real hc core."""
import argparse
import importlib.util
import concurrent.futures
import contextlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import datetime
import errno
import fcntl
import hashlib
import inspect
import io
import json
import os
import pathlib
import random
import re
import shlex
import shutil
import stat
import subprocess
import signal
import sys
import tempfile
import textwrap
import tomllib
import threading
import time
import types
import unittest
import uuid
from urllib.parse import unquote, urlsplit
from unittest.mock import call, patch

if __package__:
    from . import e2e, fake_hc, live, qa, replay
else:
    import e2e
    import fake_hc
    import live
    import qa
    import replay

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "skill/scripts/factory.py"
spec = importlib.util.spec_from_file_location("factory", SCRIPT)
factory = importlib.util.module_from_spec(spec)
spec.loader.exec_module(factory)
CMD = factory.factory_command    # a runnable command as Factory prints it: python3 and the script's absolute path
os.environ["LOGNAME"] = "ada"  # whose team the tests run as: the first part of worktree branches
# Fixtures are written as `+++ settings +++ prose`; Env.write_brief puts them on disk as factory.toml and FACTORY.md.
TEMPLATE = ("+++\n" + (factory.SKILL / "templates/factory.toml").read_text().strip() + "\n+++\n"
            + (factory.SKILL / "templates/FACTORY.md").read_text())
GIT = shutil.which("git")
HC_FIXTURES = json.loads(pathlib.Path(__file__).with_name("hc_fixtures.json").read_text())
REAL_HC = os.environ.get("FACTORY_TEST_HC") == "real"
fake_only = unittest.skipIf(REAL_HC, "scripts the fake hc")
real_only = unittest.skipUnless(REAL_HC, "requires a real hc PTY")
REAL_CORE = None
REAL_CASES = set()


def setUpModule():
    global REAL_CORE
    if REAL_HC:
        REAL_CORE = live.Core("unit", extra_env={"HC_SETTLE_MS": "0"})


def tearDownModule():
    if REAL_CORE is not None:
        REAL_CORE.stop()
        print(f"Ran {len(REAL_CASES)} hc tests against the real core", file=sys.stderr)


def conforms(value, spec, named_types, path="$"):
    kind = spec.get("type")
    if kind == "any" or (value is None and spec.get("nullable")):
        return []
    if "ref" in spec:
        if not isinstance(value, dict):
            return [f"{path}: expected {spec['ref']} object"]
        fields = named_types[spec["ref"]]
        missing = [f"{path}.{key}: required" for key in fields if fields[key].get("required") and key not in value]
        unknown = [f"{path}.{key}: unknown" for key in value if key not in fields]
        return missing + unknown + [problem for key in value.keys() & fields.keys()
                                    for problem in conforms(value[key], fields[key], named_types, f"{path}.{key}")]
    valid_types = {"string": (str,), "integer": (int,), "number": (int, float), "boolean": (bool,),
                   "array": (list,), "object": (dict,)}
    if type(value) not in valid_types[kind]:
        return [f"{path}: expected {kind}"]
    if kind == "array":
        return [problem for i, item in enumerate(value)
                for problem in conforms(item, spec["items"], named_types, f"{path}[{i}]")]
    if "values" in spec:
        return [problem for key, item in value.items()
                for problem in conforms(item, spec["values"], named_types, f"{path}.{key}")]
    return []


RPC_ERROR_TYPES = {
    "Error": {"code": {"type": "integer", "required": True}, "message": {"type": "string", "required": True},
              "data": {"ref": "ErrorData", "required": True}},
    "ErrorData": {"kind": {"type": "string", "required": True}, "hint": {"type": "string"}},
}


class HcAssertions:
    @staticmethod
    def check_result(method, value):
        schema = HC_FIXTURES["schema"]
        return conforms(value, {"ref": schema["results"][method]}, schema["types"])

    def checked_call(self, hc, method, params):
        result = hc.call(method, params)
        self.assertEqual(self.check_result(method, result), [])
        return result

    def assert_hc_error(self, kind, fn, *args):
        with self.assertRaises(factory.HcError) as raised:
            fn(*args)
        self.assertEqual(raised.exception.kind, kind)

    def assert_error_payload(self, kind, error):
        self.assertEqual(conforms(error, {"ref": "Error"}, RPC_ERROR_TYPES), [])
        self.assertEqual(error["data"]["kind"], kind)


class HcContract(HcAssertions, unittest.TestCase):
    def test_recorded_replies_conform(self):
        for name, example in HC_FIXTURES["replies"].items():
            with self.subTest(name=name):
                self.assertEqual(self.check_result(example["method"], example["result"]), [])
        for kind, example in HC_FIXTURES["errors"].items():
            with self.subTest(kind=kind):
                self.assert_error_payload(kind, example["error"])

    def test_validator_rejects(self):
        hello = HC_FIXTURES["replies"]["hello"]["result"]
        terminal = HC_FIXTURES["replies"]["terminal.get.live"]["result"]
        for method, value in (
            ("hello", {k: v for k, v in hello.items() if k != "version"}),
            ("hello", {**hello, "extra": True}),
            ("hello", {**hello, "version": None}),
            ("hello", {**hello, "generation": True}),
            ("terminal.get", {**terminal, "labels": {"team": 42}}),
            ("terminal.get", {**terminal, "records": {"agent": {"state": 42}}}),
        ):
            with self.subTest(method=method, value=value):
                self.assertTrue(self.check_result(method, value))

    def test_any_accepts_null(self):
        self.assertEqual(self.check_result("doc.get", {"value": None, "version": 0}), [])

    def test_wire_exceptions_are_applied(self):
        for rule in HC_FIXTURES["wire_exceptions"]:
            with self.subTest(type=rule["type"], field=rule["field"]):
                self.assertEqual(rule["version"], HC_FIXTURES["hc_version"])
                field = HC_FIXTURES["schema"]["types"][rule["type"]][rule["field"]]
                self.assertEqual(field["required"], rule["applied"]["required"])
        result = HC_FIXTURES["replies"]["terminal.list.all"]["result"]
        self.assertNotIn("machines", result)
        self.assertEqual(self.check_result("terminal.list", result), [])
        self.assertEqual(self.check_result("terminal.list", {**result, "machines": []}), [])
        self.assertTrue(self.check_result("terminal.list", {**result, "machines": [False]}))

    @fake_only
    def test_fake_replies_conform(self):
        with FakeHc() as fake:
            hc = factory.Hc()
            fake.on_run("worker", "idle")
            params = {"argv": ["probe"], "labels": {"factory.member": "worker"}}
            term = self.checked_call(hc, "terminal.run", params)["address"]
            target = {"terminal": term}
            self.checked_call(hc, "terminal.list", {"all": True})
            self.checked_call(hc, "terminal.get", target)
            self.checked_call(hc, "terminal.send", {**target, "text": "hello"})
            self.checked_call(hc, "terminal.keys", {**target, "keys": ["enter"]})
            self.checked_call(hc, "terminal.read", {**target, "lines": 0})
            self.checked_call(hc, "terminal.label", {**target, "labels": {"extra": "one"}})
            self.checked_call(hc, "terminal.keep", {**target, "keep": False})
            missing = {"terminal": "t999"}
            self.assert_hc_error("not_found", hc.get, "t999")
            self.assert_hc_error("invalid_params", hc.call, "terminal.send", target)
            self.assert_hc_error("live", hc.rm, term)
            self.assert_hc_error("status_mismatch", hc.call, "terminal.send",
                                 {**target, "text": "x", "if": "working"})
            fake.set_status(term, "blocked", kind="permission")
            self.assert_hc_error("blocked", hc.send, term, "x")
            self.checked_call(hc, "terminal.kill", target)
            self.assert_hc_error("finished", hc.send, term, "x")
            self.checked_call(hc, "terminal.rm", target)
            self.assert_hc_error("not_found", hc.call, "terminal.get", missing)
            fake.on_run("worker", error="spawn_failed")
            self.assert_hc_error("spawn_failed", hc.call, "terminal.run", params)
            self.checked_call(hc, "doc.get", {"name": "herdr-app"})
            layout = {"name": "herdr-app", "value": {}, "version": 0}
            self.checked_call(hc, "doc.set", layout)
            self.assert_hc_error("conflict", hc.call, "doc.set", layout)

class FakeHc:
    def __enter__(self):
        self.stack = contextlib.ExitStack()
        self.directory = self.stack.enter_context(tempfile.TemporaryDirectory(prefix="fake-hc-"))
        self.stack.enter_context(patch.dict(os.environ, {"FAKE_HC_DIR": self.directory}, clear=False))
        self.stack.enter_context(patch.object(factory, "HC", str(pathlib.Path(fake_hc.__file__))))
        return self

    def __exit__(self, *error):
        self.stack.close()

    def state(self):
        return fake_hc.state_at(self.directory)

    def received(self):
        with self.state() as state:
            return state["received"]

    def calls(self, method):
        with self.state() as state:
            return [request for request in state["calls"] if request["method"] == method]

    def rule(self, phase, **options):
        with self.state() as state:
            state["rules"][phase] = options

    def add(self, labels, status="idle", **fields):
        with self.state() as state:
            address = f"t{state['next']}"
            state["next"] += 1
            record = fake_hc.example("terminal.get.live")
            record.update(address=address, labels=labels, turn=0, created_ms=fake_hc.timestamp(),
                          status_ms=fake_hc.timestamp() if status else None,
                          status={"state": status, "app": "fake"} if status else None, reported=status is not None)
            record.update(fields)
            state["terminals"][address] = record
            return address

    def on_send(self, term, **options):
        with self.state() as state:
            state["rules"].setdefault("send", {})[term] = options

    def release(self, term):
        with self.state() as state:
            state["rules"]["send"][term]["hold"] = False

    def on_run(self, member, status=None, screen="", then=None, *, error=None):
        with self.state() as state:
            state["rules"].setdefault("run", {})[member] = {
                "status": status, "screen": screen, "then": then, "error": error,
            }

    def set_status(self, term, state, kind=None, msg=None, app="fake"):
        with self.state() as data:
            fake_hc.set_status(data["terminals"][term], state, kind, msg, app)

    def finish(self, term, reason="exited", exit_code=0):
        with self.state() as state:
            fake_hc.finish(state["terminals"][term], reason, exit_code)

    def remove(self, term):
        with self.state() as state:
            del state["terminals"][term]
            state["screens"].pop(term, None)

    def screen(self, term, text):
        with self.state() as state:
            state["screens"][term] = text

    def reply_in_chunks(self, sizes, delay):
        self.rule("reply", chunks=sizes, chunk_delay=delay)

    def hello(self, version="0.1.20", core=None):
        envelope = fake_hc.example("hello")
        with self.state() as state:
            envelope["core"]["id"] = state["core"] if core is None else core
        envelope["version"] = version
        self.rule("hello", reply={"jsonrpc": "2.0", "id": 0, "result": envelope})

    def doc_conflicts(self, count):
        with self.state() as state:
            state["rules"]["doc_conflicts"] = count

    def stop(self):
        with self.state() as state:
            state["rules"]["offline"] = True

    def sent(self, term):
        with self.state() as state:
            return state["sent"].get(term, [])


@fake_only
class FakeHcTests(unittest.TestCase):
    def setUp(self):
        self.fake = self.enterContext(FakeHc())
        self.hc = factory.Hc(timeout=2)

    def test_hold_and_release(self):
        term = self.fake.add({})
        self.fake.on_send(term, hold=True)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.hc.send, term, "report")
            try:
                deadline = time.monotonic() + 3
                while not self.fake.calls("terminal.send"):
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
                self.assertFalse(pending.done())
                self.assertEqual(self.fake.sent(term), [])
            finally:
                self.fake.release(term)
            self.assertTrue(pending.result(timeout=3)["started"])
        self.assertEqual(self.fake.sent(term), ["report"])

    def test_die_gives_no_reply(self):
        term = self.fake.add({})
        self.fake.on_send(term, die=True)
        with self.assertRaises(factory.HcDown) as raised:
            self.hc.send(term, "report")
        self.assertTrue(raised.exception.sent)
        self.assertEqual(self.fake.sent(term), [])

    def test_on_run_status_after_polls(self):
        self.fake.on_run("worker", screen="starting", then=(2, "idle"))
        record = self.hc.run(["probe"], "/tmp", {}, {"factory.member": "worker"})
        self.assertIsNone(record["status"])
        self.assertIsNone(self.hc.get(record["address"])["status"])
        self.assertEqual(self.hc.get(record["address"])["status"]["state"], "idle")
        self.assertEqual(self.hc.read(record["address"]), "starting")

    def test_display_text_is_only_in_read(self):
        self.fake.on_run("worker", screen="Trust this folder?")
        labels = {"factory.team": "test-team", "factory.member": "worker"}
        record = self.hc.run(["probe"], "/tmp", {}, labels)
        target = record["address"]
        self.assertEqual(self.hc.read(target), "Trust this folder?")
        for reply in (record, self.hc.get(target), self.hc.list("test-team")[0]):
            self.assertIn(reply["screen"], ("exact", "inexact"))
            self.assertNotIn("Trust this folder?", json.dumps(reply))

    def test_interrupted_write_preserves_snapshot(self):
        term = self.fake.add({})
        self.hc.send(term, "already typed")
        with patch.object(fake_hc.os, "replace", side_effect=InterruptedError("before commit")):
            with self.assertRaises(InterruptedError):
                with self.fake.state() as state:
                    state["sent"][term].append("interrupted")
        self.assertEqual(self.fake.sent(term), ["already typed"])
        self.hc.send(term, "later")
        self.assertEqual(self.fake.sent(term), ["already typed", "later"])

    def test_doc_conflicts_rule(self):
        self.fake.doc_conflicts(1)
        with self.assertRaises(factory.HcError) as raised:
            self.hc.doc_set({}, 0)
        self.assertEqual(raised.exception.kind, "conflict")
        self.assertEqual(self.hc.doc_set({}, 0), 1)
        self.assertEqual(self.hc.doc_get(), ({}, 1))

    def test_calls_sent_and_received(self):
        term = self.fake.add({})
        self.hc.send(term, "hello")
        self.assertEqual([req["method"] for req in self.fake.received()], ["hello", "terminal.send"])
        self.assertEqual(len(self.fake.calls("terminal.send")), 1)
        self.assertEqual(self.fake.sent(term), ["hello"])

    def test_unknown_method_is_invalid_params(self):
        with self.assertRaises(factory.HcError) as raised:
            self.hc.call("unknown")
        self.assertEqual(raised.exception.kind, "invalid_params")

    def test_stopped_core_refuses_connect(self):
        self.fake.stop()
        with self.assertRaises(factory.HcDown) as raised:
            self.hc.list("team")
        self.assertFalse(raised.exception.sent)


@fake_only
class HcClientTests(unittest.TestCase):
    def setUp(self):
        self.fake = self.enterContext(FakeHc())
        self.hc = factory.Hc(timeout=2)

    def check_failure(self, *, sent, timeout=False, method="terminal.list", params=None, client=None):
        client = client or self.hc
        with self.assertRaises(factory.HcDown) as raised:
            client.call(method, params)
        self.assertEqual((raised.exception.sent, raised.exception.timeout), (sent, timeout))
        self.assertFalse(client.children)
        return raised.exception

    def test_call_returns_result(self):
        self.assertEqual(self.hc.list("team"), [])
        self.assertEqual(self.hc.version, (0, 1, 20))
        self.assertEqual(self.hc.core, "fakecore00000000")
        self.assertFalse(self.hc.children)

    def test_call_maps_error_kind(self):
        with self.assertRaises(factory.HcError) as raised:
            self.hc.get("t999")
        error = raised.exception
        self.assertEqual(error.kind, "not_found")
        self.assertIn("t999", error.message)
        self.assertTrue(error.hint)
        self.assertFalse(self.hc.children)

    def test_old_hc_refused_before_request(self):
        with patch.dict(os.environ, {"FAKE_HC_VERSION": "0.1.19"}):
            self.check_failure(sent=False)
        self.assertEqual([r["method"] for r in self.fake.received()], ["hello"])

    def test_version_suffixes_use_numeric_floor(self):
        for version, expected in (("0.2.0-rc.1", (0, 2, 0)), ("0.1.21+nix", (0, 1, 21))):
            with self.subTest(version=version):
                self.fake.hello(version)
                self.assertEqual(self.hc.list("team"), [])
                self.assertEqual(self.hc.version, expected)
        self.fake.hello("0.1.19-dev")
        self.check_failure(sent=False)

    def test_version_requires_numeric_prefix(self):
        self.fake.hello("dev-0.1.20")
        self.assertIn("unrecognised hc version", self.check_failure(sent=False).detail)
        self.assertEqual([r["method"] for r in self.fake.received()], ["hello"])

    def test_wrong_core_refused_before_request(self):
        self.check_failure(sent=False, client=factory.Hc(expect_core="wrong-core"))
        self.assertEqual([r["method"] for r in self.fake.received()], ["hello"])

    def test_missing_binary(self):
        error = self.check_failure(sent=False, client=factory.Hc(bin=str(pathlib.Path(self.fake.directory) / "missing")))
        self.assertEqual(error.detail, "hc not found")

    def test_hello_timeout_is_unsent(self):
        self.fake.rule("hello", stall=True)
        self.check_failure(sent=False, timeout=True, client=factory.Hc(timeout=0.3))

    def test_send_handshake_is_bounded(self):
        self.fake.rule("hello", stall=True)
        client = factory.Hc(timeout=0.3)
        with self.assertRaises(factory.HcDown) as raised:
            client.send("t1", "hello")
        self.assertEqual((raised.exception.sent, raised.exception.timeout), (False, True))
        self.assertFalse(client.children)

    def test_send_reply_outlives_setup_timeout(self):
        self.fake.rule("reply", delay=0.6)
        term = self.fake.add({})
        self.assertTrue(factory.Hc(timeout=0.3).send(term, "hello")["started"])

    def test_nullable_error_hint_is_optional(self):
        self.fake.rule("reply", reply={"jsonrpc": "2.0", "id": 1, "error": {
            "code": -32000, "message": "oops", "data": {"kind": "blocked", "hint": None},
        }})
        with self.assertRaises(factory.HcError) as raised:
            self.hc.get("t1")
        self.assertEqual((raised.exception.kind, raised.exception.hint), ("blocked", ""))

    def test_hello_eof_is_unsent(self):
        self.fake.rule("hello", eof=True)
        self.check_failure(sent=False)

    def test_malformed_hello_is_unsent(self):
        info = HC_FIXTURES["replies"]["hello"]["result"]
        hello = {"jsonrpc": "2.0", "id": 0, "result": info}
        for rule in (
            {"wire": "not JSON\n"}, {"reply": []}, {"reply": {**hello, "id": 1}},
            {"reply": {**hello, "error": {}}}, {"reply": {**hello, "result": {**info, "framed": True}}},
            {"reply": {**hello, "result": {**info, "generation": 2}}},
            {"reply": {**hello, "result": {k: v for k, v in info.items() if k not in ("generation", "version")}}},
            {"reply": {**hello, "result": {**info, "version": 20}}},
            {"reply": {**hello, "result": {**info, "core": {}}}},
        ):
            with self.subTest(rule=rule):
                prior = len(self.fake.received())
                self.fake.rule("hello", **rule)
                self.check_failure(sent=False)
                self.assertEqual([r["method"] for r in self.fake.received()[prior:]], ["hello"])

    def test_request_write_failures_use_actual_byte_count(self):
        raw_write = os.write
        for partial in (False, True):
            with self.subTest(partial=partial):
                writes = 0

                def fail_request(fd, data):
                    nonlocal writes
                    if b'"method": "hello"' in data.tobytes():
                        return raw_write(fd, data)
                    writes += 1
                    if partial and writes == 1:
                        return raw_write(fd, data[:5])
                    raise BrokenPipeError("injected")

                with patch.object(factory.os, "write", side_effect=fail_request):
                    self.check_failure(sent=partial)
                self.assertEqual(writes, 2 if partial else 1)

    def test_blocked_write_hits_the_deadline(self):
        self.fake.rule("hello", stop_reading=True)
        self.check_failure(sent=True, timeout=True, params={"large": "x" * (200 * 1024)},
                           client=factory.Hc(timeout=0.6))

    def test_request_deadline_before_any_byte_is_unsent_timeout(self):
        select = factory.selectors.PollSelector.select
        writes = 0

        def wait(poller, timeout):
            nonlocal writes
            if any(key.events == factory.selectors.EVENT_WRITE for key in poller.get_map().values()):
                writes += 1
                if writes == 2:
                    return []
            return select(poller, timeout)

        with patch.object(factory.selectors.PollSelector, "select", wait):
            self.check_failure(sent=False, timeout=True)
        self.assertEqual([r["method"] for r in self.fake.received()], ["hello"])

    def test_stderr_flood_does_not_block(self):
        term = self.fake.add({}, "idle")
        self.fake.rule("reply", stderr=1024 * 1024)
        self.assertTrue(self.hc.send(term, "hello")["started"])
        self.fake.rule("reply", stderr=1024 * 1024, wire="wrong JSON\n")
        detail = self.check_failure(sent=True).detail
        self.assertTrue(detail.endswith("stderr-tail"))
        self.assertLess(len(detail), 2200)

    def test_reply_timeout_is_sent_and_kills_connect(self):
        self.fake.rule("reply", stall=True)
        process = subprocess.Popen
        children = []

        def start(*args, **kwargs):
            child = process(*args, **kwargs)
            children.append(child)
            return child

        with patch.object(factory.subprocess, "Popen", side_effect=start):
            self.check_failure(sent=True, timeout=True, client=factory.Hc(timeout=0.3))
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].returncode)

    def test_reply_eof_is_sent(self):
        self.fake.rule("reply", eof=True)
        self.check_failure(sent=True)

    def test_malformed_reply_is_sent(self):
        envelope = {"jsonrpc": "2.0", "id": 1}
        for rule in (
            {"wire": "not JSON\n"}, {"reply": {**envelope, "id": 0, "result": {}}},
            {"reply": envelope}, {"reply": {**envelope, "error": []}},
            {"reply": {**envelope, "error": {"data": "wrong", "message": "oops"}}},
        ):
            with self.subTest(rule=rule):
                self.fake.rule("reply", **rule)
                self.check_failure(sent=True)

    def test_malformed_error_code_is_not_authoritative(self):
        error = {"message": "oops", "data": {"kind": "not_found"}}
        for fields in ({}, {"code": "invalid"}, {"code": True}, {"code": 1.5}):
            with self.subTest(fields=fields):
                self.fake.rule("reply", reply={"jsonrpc": "2.0", "id": 1, "error": {**error, **fields}})
                self.check_failure(sent=True, method="terminal.get", params={"terminal": "t999"})

    def test_fragmented_and_coalesced_replies(self):
        self.fake.rule("hello", fragment=True)
        self.fake.rule("reply", after='{"unused":true}\n')
        self.assertEqual(self.hc.list("team"), [])

    def test_one_deadline_covers_hello_and_reply(self):
        self.fake.rule("hello", delay=0.35)
        self.fake.rule("reply", delay=0.45)
        self.check_failure(sent=True, timeout=True, client=factory.Hc(timeout=0.68))

    def test_kill_children_ends_held_send(self):
        term = self.fake.add({})
        self.fake.on_send(term, hold=True)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.hc.send, term, "held")
            try:
                deadline = time.monotonic() + 3
                while not self.fake.calls("terminal.send"):
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
            finally:
                self.hc.kill_children()
            with self.assertRaises(factory.HcDown) as raised:
                future.result(timeout=3)
        self.assertTrue(raised.exception.sent)
        self.assertFalse(raised.exception.timeout)
        self.assertFalse(self.fake.sent(term))
        self.assertFalse(self.hc.children)

    def test_no_call_after_kill_children(self):
        self.hc.kill_children()
        self.check_failure(sent=False)
        self.assertEqual(self.fake.received(), [])

    def test_kill_during_hello_is_unsent(self):
        self.fake.rule("hello", stall=True)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.hc.list, "team")
            try:
                deadline = time.monotonic() + 2
                while not self.fake.received():
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
            finally:
                self.hc.kill_children()
            with self.assertRaises(factory.HcDown) as raised:
                pending.result(timeout=3)
        self.assertFalse(raised.exception.sent)
        self.assertFalse(raised.exception.timeout)
        self.assertFalse(self.hc.children)

    def test_kill_children_sees_a_child_being_started(self):
        starting, release = threading.Event(), threading.Event()
        popen = subprocess.Popen

        def start(*args, **kwargs):
            child = popen(*args, **kwargs)
            starting.set()
            if not release.wait(3):
                child.kill()
                child.wait()
                raise RuntimeError("test did not release child")
            return child

        self.fake.rule("hello", stall=True)
        with patch.object(factory.subprocess, "Popen", side_effect=start), ThreadPoolExecutor(2) as pool:
            call_future = pool.submit(self.hc.list, "team")
            self.assertTrue(starting.wait(3))
            kill_future = pool.submit(self.hc.kill_children)
            release.set()
            kill_future.result(timeout=3)
            with self.assertRaises(factory.HcDown) as raised:
                call_future.result(timeout=3)
        self.assertFalse(raised.exception.sent)
        self.assertFalse(raised.exception.timeout)
        self.assertFalse(self.hc.children)

    def test_wrapper_requests(self):
        with patch.object(self.hc, "call", return_value={"terminals": [], "text": "", "value": None, "version": 0}) as rpc:
            self.hc.list("team")
            self.hc.get("t1")
            self.hc.run(["python"], "/tmp", {"X": "Y"}, {"team": "one"})
            self.hc.send("t1", "hello")
            self.hc.keys("t1", ["enter"])
            self.hc.read("t1")
            self.hc.label("t1", {"x": "y"})
            self.hc.keep_off("t1")
            self.hc.kill("t1")
            self.hc.rm("t1")
            self.hc.doc_get()
            self.hc.doc_set({}, 7)
        self.assertEqual(rpc.call_args_list, [
            call("terminal.list", {"all": True, "labels": {"factory.team": "team"}}),
            call("terminal.get", {"terminal": "t1"}),
            call("terminal.run", {"argv": ["python"], "cwd": "/tmp", "env": {"X": "Y"},
                                  "labels": {"team": "one"}, "no_parent": True, "no_notify": True}),
            call("terminal.send", {"terminal": "t1", "text": "hello"}, timeout=None),
            call("terminal.keys", {"terminal": "t1", "keys": ["enter"]}),
            call("terminal.read", {"terminal": "t1", "lines": 0}),
            call("terminal.label", {"terminal": "t1", "labels": {"x": "y"}}),
            call("terminal.keep", {"terminal": "t1", "keep": False}),
            call("terminal.kill", {"terminal": "t1"}),
            call("terminal.rm", {"terminal": "t1"}),
            call("doc.get", {"name": "herdr-app"}),
            call("doc.set", {"name": "herdr-app", "value": {}, "version": 7}),
        ])


@fake_only
class ViewTests(unittest.TestCase):
    def setUp(self):
        self.fake = self.enterContext(FakeHc())
        self.hc = factory.Hc()

    def add(self, name, status="idle", team="team", kind="member", **record):
        labels = {"factory.team": team, "factory.kind": kind}
        if name is not None:
            labels["factory.member"] = name
        return self.fake.add(labels, status, **record)

    def view(self):
        return factory.team_view(self.hc, "team")

    def test_view_states(self):
        self.add("starting", None)
        term = self.add("no-reported-field", None)
        with self.fake.state() as state:
            del state["terminals"][term]["reported"]
        self.add("shell", None, reported=True)
        self.fake.finish(self.add("exited"))
        words = ("idle", "working", "done", "blocked", "error")
        for word in words:
            self.add(word, word)
        view = self.view()
        expected = {"missing": "not started", "starting": "starting", "no-reported-field": "starting",
                    "shell": "gone", "exited": "gone",
                    **{word: word for word in words}}
        self.assertEqual({name: view.state(name) for name in expected}, expected)

    def test_view_ignores_other_team(self):
        own = self.add("worker")
        self.add("worker", "working", team="other", created_ms=30)
        self.add("other", team="other")
        view = self.view()
        self.assertEqual(view.terminal("worker")["address"], own)
        self.assertIsNone(view.terminal("other"))
        self.assertEqual(len(self.fake.calls("terminal.list")), 1)

    def test_view_newest_live_wins(self):
        old = self.add("worker", created_ms=1)
        fresh = self.add("worker", "working", created_ms=2)
        view = self.view()
        self.assertEqual(view.terminal("worker")["address"], fresh)
        self.assertEqual(view.state("worker"), "working")
        self.assertEqual([record["address"] for record in view.strays], [old])

    def test_view_down_record_is_not_gone(self):
        term = self.add("worker")
        self.hc.label(term, {"factory.down": "1"})
        self.fake.finish(term)
        self.assertEqual(self.view().state("worker"), "not started")

    def test_view_operator_keeper_and_lost(self):
        previous = self.add("boss", kind="operator-lost")
        active = self.add("boss", kind="operator")
        keeper = self.add(None, None, kind="keeper")
        view = self.view()
        self.assertEqual(view.operator["address"], active)
        self.assertEqual(view.operator_lost["address"], previous)
        self.assertEqual(view.keeper["address"], keeper)
        self.assertEqual(view.terminal("boss")["address"], active)
        self.assertFalse(view.strays)


class HcBackend:
    def setUp(self):
        self.team = "t-" + uuid.uuid4().hex[:8]
        if REAL_HC:
            self.use_real_core(REAL_CORE)
        else:
            self.fake = self.enterContext(FakeHc())
            self.hc = factory.Hc()

    def use_real_core(self, core):
        self.enterContext(patch.dict(os.environ, core.env, clear=True))
        self.hc = factory.Hc(bin=live.HC, expect_core=core.id)
        self.directory = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory(dir=core.dir)))
        REAL_CASES.add(self.id())

    def launch(self, script="reports", *, name="worker", **env):
        labels = {"factory.team": self.team, "factory.kind": "member", "factory.member": name}
        if not REAL_HC:
            return self.fake.add(labels, None if script == "silent" else env.get("FAKE_DIALOG_STATE", "idle")), None
        log = self.directory / f"{name}.jsonl"
        agent = pathlib.Path(__file__).resolve().with_name("fake_agent.py")
        term = self.hc.run([sys.executable, str(agent), script], str(self.directory),
                           {"FAKE_LOG": str(log), **env}, labels)["address"]
        self.addCleanup(self.remove, term)
        self.until(lambda: "fake agent ready" in self.hc.read(term), "agent startup")
        if script not in ("silent", "dialog"):
            self.state(term, "idle")
        return term, log

    def remove(self, term):
        try:
            if self.hc.get(term)["state"] == "live":
                self.hc.kill(term)
            self.hc.rm(term)
        except factory.HcError as error:
            if error.kind != "not_found":
                raise

    def until(self, predicate, detail):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = predicate()
            if result:
                return result
            time.sleep(0.025)
        self.fail(f"timed out waiting for {detail}")

    def state(self, term, expected):
        def record_matching():
            record = self.hc.get(term)
            return record if (record["status"] or {}).get("state") == expected else None

        return self.until(record_matching, f"{term} to report {expected}")

    def inputs(self, term, log):
        if not REAL_HC:
            return self.fake.sent(term)
        return [json.loads(line)["text"] for line in log.read_text().splitlines()] if log.exists() else []


class HcBackendTests(HcBackend, HcAssertions, unittest.TestCase):
    def test_call_returns_result(self):
        self.assertEqual(self.hc.list(self.team), [])
        self.assertGreaterEqual(self.hc.version, factory.HC_MIN)
        self.assertEqual(self.hc.core, REAL_CORE.id if REAL_HC else "fakecore00000000")
        self.assertFalse(self.hc.children)

    def test_call_maps_error_kind(self):
        with self.assertRaises(factory.HcError) as raised:
            self.hc.get("t999")
        self.assertEqual(raised.exception.kind, "not_found")
        self.assertIn("t999", raised.exception.message)
        self.assertTrue(raised.exception.hint)

    def test_send_types_into_statusless_terminal(self):
        term, log = self.launch("silent")
        self.assertIsNone(self.hc.send(term, "hello")["started"])
        self.until(lambda: self.inputs(term, log) == ["hello"], "statusless input")

    def test_send_to_blocked_is_refused(self):
        term, log = self.launch("dialog", FAKE_DIALOG_STATE="blocked")
        self.state(term, "blocked")
        self.assert_hc_error("blocked", self.hc.send, term, "refused")
        self.assertEqual(self.inputs(term, log), [])

    def test_turn_goes_up_on_leaving_working(self):
        term, _ = self.launch("forgets", FAKE_WORK="0.8")
        initial = self.state(term, "idle")["turn"]
        if REAL_HC:
            self.hc.send(term, "work")
        else:
            self.fake.set_status(term, "working")
        self.assertEqual(self.state(term, "working")["turn"], initial)
        if not REAL_HC:
            self.fake.set_status(term, "idle")
        self.assertEqual(self.state(term, "idle")["turn"], initial + 1)

    def test_kill_then_rm(self):
        term, _ = self.launch()
        killed = self.hc.kill(term)
        self.assertEqual((killed["state"], killed["reason"], killed["status"]), ("finished", "killed", None))
        self.hc.rm(term)
        self.assert_hc_error("not_found", self.hc.get, term)

    def test_rm_live_is_refused(self):
        term, _ = self.launch()
        self.assert_hc_error("live", self.hc.rm, term)

    def test_label_on_finished_record_and_empty_removes(self):
        term, _ = self.launch()
        self.hc.kill(term)
        self.assertEqual(self.hc.label(term, {"test": "1"})["labels"]["test"], "1")
        self.assertNotIn("test", self.hc.label(term, {"test": ""})["labels"])

    def test_doc_set_stale_version_conflicts(self):
        previous, version = self.hc.doc_get()
        written = self.hc.doc_set({"spaces": []}, version)
        self.addCleanup(self.hc.doc_set, previous, written)
        self.assert_hc_error("conflict", self.hc.doc_set, {"spaces": []}, version)
        self.assertEqual(self.hc.doc_get(), ({"spaces": []}, written))

    def test_error_envelopes_conform(self):
        active, _ = self.launch()
        blocked, _ = self.launch("dialog", name="blocked", FAKE_DIALOG_STATE="blocked")
        self.state(blocked, "blocked")
        finished, _ = self.launch(name="finished")
        self.hc.kill(finished)
        if not REAL_HC:
            self.fake.on_run("missing", error="spawn_failed")
        previous, version = self.hc.doc_get()
        written = self.hc.doc_set({"spaces": []}, version)
        self.addCleanup(self.hc.doc_set, previous, written)
        cases = (
            ("not_found", "terminal.send", {"terminal": "t999", "text": "x"}),
            ("finished", "terminal.send", {"terminal": finished, "text": "x"}),
            ("blocked", "terminal.send", {"terminal": blocked, "text": "x"}),
            ("invalid_params", "terminal.send", {"terminal": active}),
            ("status_mismatch", "terminal.send", {"terminal": active, "text": "x", "if": "working"}),
            ("spawn_failed", "terminal.run", {"argv": ["/nonexistent/factory-agent"],
                                             "labels": {"factory.member": "missing"}}),
            ("live", "terminal.rm", {"terminal": active}),
            ("conflict", "doc.set", {"name": "herdr-app", "value": {}, "version": version}),
        )
        self.assertEqual({kind for kind, _, _ in cases}, set(HC_FIXTURES["errors"]))
        with patch.object(live, "HC", self.hc.bin or factory.HC):
            for kind, method, params in cases:
                with self.subTest(kind=kind), contextlib.closing(live.Conn(os.environ, self.hc.core)) as conn:
                    conn.request(method, params)
                    reply = conn.message()
                    self.assertEqual(set(reply), {"id", "jsonrpc", "error"})
                    self.assertIs(type(reply["id"]), int)
                    self.assertEqual((reply["id"], reply["jsonrpc"]), (1, "2.0"))
                    self.assert_error_payload(kind, reply["error"])

    @real_only
    def test_version_and_core_refusals_do_not_dispatch(self):
        args = ([sys.executable, "-c", "print('must not start')"], str(self.directory), {}, {"factory.team": self.team})
        wrong_core = factory.Hc(bin=live.HC, expect_core="wrong-core")
        with self.assertRaises(factory.HcDown) as raised:
            wrong_core.run(*args)
        self.assertFalse(raised.exception.sent)
        with patch.object(factory, "HC_MIN", (99,)):
            with self.assertRaises(factory.HcDown) as raised:
                self.hc.run(*args)
        self.assertFalse(raised.exception.sent)
        self.assertEqual(self.hc.list(self.team), [])

    @real_only
    def test_wire_exceptions_still_hold(self):
        result = self.checked_call(self.hc, "terminal.list", {"all": True})
        self.assertNotIn("machines", result, "hc now includes machines: recheck the wire exception")

    @real_only
    def test_real_replies_conform(self):
        hc = self.hc
        self.assertEqual(self.check_result("hello", REAL_CORE.hello()), [])
        self.checked_call(hc, "server.status", {})
        plain = self.checked_call(hc, "terminal.run", {
            "argv": [sys.executable, "-c", "import time; time.sleep(60)"],
            "cwd": str(self.directory), "labels": {"factory.team": self.team}, "no_parent": True, "no_notify": True,
        })["address"]
        self.addCleanup(self.remove, plain)
        self.checked_call(hc, "terminal.send", {"terminal": plain, "text": "hello"})
        term, _ = self.launch("works_forever")      # idle until its first input, then working for good (#184)
        target = {"terminal": term}
        self.checked_call(hc, "terminal.list", {"all": True, "labels": {"factory.team": self.team}})
        self.checked_call(hc, "terminal.get", target)
        self.assert_hc_error("status_mismatch", hc.call, "terminal.send", {**target, "text": "x", "if": "working"})
        self.checked_call(hc, "terminal.send", {**target, "text": "hello"})
        self.checked_call(hc, "terminal.keys", {**target, "keys": ["enter"]})
        self.checked_call(hc, "terminal.read", {**target, "lines": 0})
        self.checked_call(hc, "terminal.label", {**target, "labels": {"extra": "one"}})
        self.checked_call(hc, "terminal.keep", {**target, "keep": False})
        self.assert_hc_error("invalid_params", hc.call, "terminal.send", target)
        self.state(term, "working")
        self.assert_hc_error("status_mismatch", hc.call, "terminal.send", {**target, "text": "x", "if": "idle"})
        for word in ("done", "error", "blocked"):      # if takes idle or working only (@architect-2 on hc 0.1.20)
            with self.subTest(guard=word):
                self.assert_hc_error("invalid_params", hc.call, "terminal.send", {**target, "text": "x", "if": word})
        self.checked_call(hc, "terminal.kill", target)
        self.assert_hc_error("finished", hc.send, term, "x")
        self.checked_call(hc, "terminal.rm", target)
        self.assert_hc_error("spawn_failed", hc.run, ["/nonexistent/factory-agent"], str(self.directory), {}, {})
        doc = self.checked_call(hc, "doc.get", {"name": "herdr-app"})
        result = self.checked_call(hc, "doc.set", {"name": "herdr-app", **doc})
        self.assertEqual(hc.doc_get()[0], doc["value"])
        self.assertGreater(result["version"], doc["version"])

    @real_only
    def test_view_states_with_fake_agents(self):
        self.launch("silent", name="silent")
        self.launch(name="idle")
        blocked, _ = self.launch("dialog", name="blocked")
        self.state(blocked, "blocked")
        finished, _ = self.launch(name="exited")
        self.hc.kill(finished)
        view = factory.team_view(self.hc, self.team)
        self.assertEqual([view.state(name) for name in ("silent", "idle", "blocked", "exited")],
                         ["starting", "idle", "blocked", "gone"])

    @real_only
    def test_view_gone_after_core_restart(self):
        core = self.enterContext(live.Core("restart"))
        self.use_real_core(core)
        term, _ = self.launch()
        reply = core.server_stop()
        if reply is not None:
            self.assertEqual(self.check_result("server.stop", reply["result"]), [])
        self.until(lambda: core.listening() is False, "private core to stop")
        core.start()
        view = factory.team_view(self.hc, self.team)
        self.assertEqual(view.state("worker"), "gone")
        record = view.finished("worker")
        self.assertEqual((record["address"], record["reason"], record["labels"]["factory.team"]),
                         (term, "server_stop", self.team))


class FakeAgentInputTests(unittest.TestCase):
    """The fake agent's input parser, read boundaries aside (@reviewer)."""

    def lines(self, *chunks):
        spec = importlib.util.spec_from_file_location("fake_agent_parser",
                                                      pathlib.Path(__file__).resolve().with_name("fake_agent.py"))
        agent = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(agent)
        feed = iter(chunks)
        with patch.object(agent, "read_input", lambda: next(feed, b"")):
            return list(agent.submitted_lines())

    def test_ctrl_d_quits_wherever_the_read_ends_but_not_inside_a_paste(self):
        self.assertEqual(self.lines(b"abc\x04"), ["\x04"])
        self.assertEqual(self.lines(b"ab", b"c\x04"), ["\x04"])
        self.assertEqual(self.lines(b"\x1b[200~a\x04b\x1b[201~\r"), ["a\x04b"])
        self.assertEqual(self.lines(b"ab\x7fc\r"), ["ac"])


@real_only
class FakeAgentTests(HcBackend, unittest.TestCase):
    def launch_with_reply(self, script):
        reply = self.directory / "reply"
        command = [sys.executable, "-c", "from pathlib import Path; import sys; "
                   "Path(sys.argv[1]).write_text(sys.stdin.read())", str(reply)]
        term, log = self.launch(script, FAKE_REPLY_CMD=json.dumps(command))
        return term, log, reply

    def test_reports(self):
        term, _, reply = self.launch_with_reply("reports")
        self.hc.send(term, "first\nsecond")
        self.until(reply.exists, "reply command")
        self.state(term, "idle")
        self.assertEqual(reply.read_text(), "first\n")

    def test_forgets(self):
        term, _, reply = self.launch_with_reply("forgets")
        initial = self.hc.get(term)["turn"]
        self.hc.send(term, "forgettable")
        self.until(lambda: self.hc.get(term)["turn"] > initial, "completed turn")
        self.assertFalse(reply.exists())

    def test_works_forever(self):
        term, _ = self.launch("works_forever")
        self.hc.send(term, "stay busy")
        self.state(term, "working")
        self.assertEqual(self.hc.get(term)["status"]["state"], "working")

    def test_blocks(self):
        term, _ = self.launch("blocks")
        self.hc.send(term, "ask")
        self.assertEqual(self.state(term, "blocked")["status"]["kind"], "permission")
        self.hc.keys(term, ["enter"])
        self.state(term, "idle")

    def test_crashes(self):
        term, _ = self.launch("crashes")
        try:
            self.hc.send(term, "crash")
        except factory.HcError as error:
            self.assertEqual(error.kind, "finished")
        self.until(lambda: self.hc.get(term)["state"] == "finished", "process exit")
        self.assertEqual(self.hc.get(term)["exit_code"], 1)

    def test_silent(self):
        term, log = self.launch("silent")
        self.hc.send(term, "silent input")
        self.until(lambda: self.inputs(term, log) == ["silent input"], "silent input")
        self.assertFalse(self.hc.get(term)["reported"])

    def test_dialog(self):
        term, _ = self.launch("dialog", FAKE_DIALOG="Trust this folder?", FAKE_DIALOG_KEYS="y")
        self.state(term, "blocked")
        self.assertIn("Trust this folder?", self.hc.read(term))
        self.hc.keys(term, ["y", "enter"])
        self.state(term, "idle")

    def test_fake_line_switches_script(self):
        term, _ = self.launch()
        self.hc.send(term, "first line\nFAKE: blocks")
        self.state(term, "blocked")

    def test_act_lines_append_and_run(self):
        receipt = self.directory / "receipt.txt"
        term, _ = self.launch("reports")
        self.hc.send(term, f"[from @x]\nACT append {receipt} tok-1\nACT run {receipt} exit 3")
        self.until(lambda: receipt.exists() and receipt.read_text() == "tok-1\nexit 3\n", "both actions")

    def test_log_has_every_input(self):
        term, log = self.launch("silent")
        self.hc.send(term, "first\nsecond")
        self.hc.keys(term, ["enter"])
        self.hc.send(term, "third")
        self.until(lambda: self.inputs(term, log) == ["first\nsecond", "", "third"], "all input")
        self.assertTrue(all(entry["at"] > 0 for entry in map(json.loads, log.read_text().splitlines())))


# pi prints a table of configured models, filtered by the query like pi does.
FAKE_PI = textwrap.dedent(r'''
    #!/usr/bin/env python3
    import os, sys
    rows = [l.split() for l in os.environ.get("FAKE_MODELS", "").splitlines() if l.strip()]
    q = sys.argv[-1].lower()
    hits = [r for r in rows if q in r[1].lower()]
    if not hits:
        print(f'No models matching "{q}"'); sys.exit(0)
    print("provider    model    context  max-out  thinking  images")
    for p, m in hits:
        print(f"{p}  {m}  1M  64K  yes  no")
''').lstrip()

# omp prints one box table per provider.
FAKE_OMP = textwrap.dedent(r'''
    #!/usr/bin/env python3
    import collections, os, sys
    rows = [l.split() for l in os.environ.get("FAKE_MODELS", "").splitlines() if l.strip()]
    q = sys.argv[-1].lower()
    by = collections.defaultdict(list)
    for p, m in rows:
        if q in m.lower():
            by[p].append(m)
    if not by:
        print(f'No models matching "{q}"'); sys.exit(0)
    for p, ms in by.items():
        print(f"{p} ({len(ms)})\n┌───┬───┐\n│ model │ context │\n├───┼───┤")
        for m in ms:
            print(f"│ {m} │ 1M │")
        print("└───┴───┘")
''').lstrip()

FAKE_OPENCODE = textwrap.dedent(r'''
    #!/usr/bin/env python3
    import os, sys
    if sys.argv[1:] == ["models", "--standalone"]:
        for l in os.environ.get("FAKE_MODELS", "").splitlines():
            if l.strip():
                p, m = l.split(); print(f"{p}/{m}")
''').lstrip()

FAKE_AGY = textwrap.dedent(r'''
    #!/usr/bin/env python3
    import sys
    if sys.argv[1:] != ["models"]:
        sys.exit(2)
    print("Fetching available models...")
    print("gemini-4-neon-high\tGemini 4 Neon (High)")
    print("gemini-4-neon-low\tGemini 4 Neon (Low)")
    print("gemini-pro-orchestrator-neon\tOrchestrator (Neon)")
''').lstrip()

MODELS = """\
openrouter z-ai/glm-5.3
openrouter z-ai/glm-5.3-flash
openrouter deepseek/deepseek-v4.1-flash-1017
openrouter openai/gpt-6-astra
pax-vllm nvidia/Qwen3.8-Flash-Next-NVFP4
"""

LEVELS = ["low", "medium", "high", "xhigh", "max"]
READY = "Send operator one line saying `ready` with the say command in your standing instructions, then wait for your task."
CODEX_CACHE = {"models": [
    {"slug": "gpt-6.2-astra", "visibility": "list", "supported_reasoning_levels": [{"effort": e} for e in LEVELS + ["ultra"]]},
    {"slug": "gpt-6.2-sol", "visibility": "list", "supported_reasoning_levels": [{"effort": e} for e in LEVELS + ["ultra"]]},
    {"slug": "gpt-6-luna", "visibility": "list", "supported_reasoning_levels": [{"effort": e} for e in LEVELS]},
    {"slug": "gpt-6-astra", "visibility": "list", "supported_reasoning_levels": [{"effort": e} for e in LEVELS + ["ultra"]]},
    {"slug": "gpt-6.1-sol", "visibility": "list", "supported_reasoning_levels": [{"effort": e} for e in LEVELS + ["ultra"]]},
    {"slug": "gpt-6-sol", "visibility": "list", "supported_reasoning_levels": [{"effort": e} for e in LEVELS]},
    {"slug": "gpt-reserve", "visibility": "hide", "supported_reasoning_levels": [{"effort": e} for e in LEVELS]},
]}


def team_brief(settings, body="## Workflow\n\n1. @operator hands out work.\n"):
    return "+++\n" + textwrap.dedent(settings).strip() + "\n+++\n" + body


def formation(members, **tables):
    """Ordinary fixture tables; syntax/error tests use literal TOML instead."""
    sections = {**tables, **{f"members.{name}": fields for name, fields in members.items()}}
    return team_brief("\n".join(f"[{name}]\n" + "\n".join(f"{k} = {json.dumps(v)}" for k, v in fields.items())
                                for name, fields in sections.items()))


def assert_todo_items(case, text):
    """Check ticket numbers, item spacing, and indentation of details and nested lists."""
    lines = text.splitlines()
    checkbox = ("- [ ]", "- [x]")
    numbers = set()
    in_item = False
    for i, line in enumerate(lines):
        if line.startswith("## "):
            in_item = False
        elif line.startswith(checkbox):
            match = re.match(r"^- \[[ x]\] \(([1-9][0-9]*)\) \S", line)
            case.assertIsNotNone(match, f"expected a numbered TODO item in {line!r}")
            number = match[1]
            case.assertNotIn(number, numbers, f"duplicate TODO number ({number})")
            numbers.add(number)
            if in_item:
                case.assertEqual(lines[i - 1], "", f"missing blank line before {line}")
                case.assertTrue(lines[i - 2].strip(), f"extra blank line before {line}")
            in_item = True
        elif in_item and line.strip():
            case.assertTrue(lines[i - 1].strip(), f"blank line inside item before {line}")
            if lines[i - 1].startswith(checkbox):
                case.assertRegex(line, r"^    \* \S")
            elif re.match(r"\s*(?:[-+*]|\d+[.)])(?:\s|$)", line):
                case.assertRegex(line, r"^(?:    \*|        (?:[-+*]|\d+[.)])) \S")
    case.assertTrue(numbers, "expected a TODO checkbox item")


CATALOG_MEMBERS = {
    "architect": {"harness": "claude", "model": "claude-fable-5-2", "thinking": "high"},
    "researcher": {"harness": "claude", "model": "claude-opus-5-5", "thinking": "medium"},
    "lead-dev": {"harness": "codex", "model": "gpt-6-astra", "thinking": "high"},
    "frontend-dev": {"harness": "claude", "model": "claude-opus-5-5", "thinking": "medium"},
    "designer": {"harness": "claude", "model": "claude-sonnet-5-5", "thinking": "high"},
    "reviewer": {"harness": "codex", "model": "gpt-6-luna", "thinking": "high"},
    "pm": {"harness": "pi", "model": "deepseek/deepseek-v4.1-flash-1017", "thinking": "low"},
    "scheduler": {"harness": "claude", "model": "claude-haiku-5-5", "thinking": "low"},
    "qa": {"harness": "claude", "model": "claude-sonnet-5-5", "thinking": "medium"},
}
CATALOG = formation(CATALOG_MEMBERS)
UI = formation({n: CATALOG_MEMBERS[n] for n in ("lead-dev", "frontend-dev", "reviewer", "pm")})


class Env:
    """A temporary repo with a fixture brief, fake hc and harness binaries, and a Codex model cache."""

    def __init__(self, brief=CATALOG, harnesses=factory.HARNESSES, models=MODELS, git=False):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        (self.home / ".codex").mkdir(parents=True)
        (self.home / ".codex/models_cache.json").write_text(json.dumps(CODEX_CACHE))
        self.repo = self.root / "repo"
        (self.repo / "sub").mkdir(parents=True)
        if brief is not None:
            self.write_brief(brief)
        bin_ = self.root / "bin"
        bin_.mkdir()
        (bin_ / "python3").symlink_to(sys.executable)
        scripts = {"pi": FAKE_PI, "omp": FAKE_OMP, "opencode": FAKE_OPENCODE, "agy": FAKE_AGY,
                   "claude": "#!/bin/sh\n", "codex": "#!/bin/sh\n"}
        for name, body in scripts.items():
            if name in harnesses:
                (bin_ / name).write_text(body)
                (bin_ / name).chmod(0o755)
        hc_dir = self.root / "hc"
        hc_dir.mkdir()
        self.env = {**{key: value for key, value in os.environ.items() if not key.startswith("HC_")},
                    "HC_BIN": str(pathlib.Path(fake_hc.__file__).resolve()), "FAKE_HC_DIR": str(hc_dir),
                    "PATH": str(bin_), "HOME": str(self.home), "XDG_CACHE_HOME": str(self.root / "cache"),
                    "FAKE_MODELS": models}
        self.env.pop("CODEX_HOME", None)
        if git:  # a real repo with one commit, for worktrees
            (bin_ / "git").symlink_to(GIT)
            for cmd in (["init", "-q", "-b", "main"], ["add", "-A"],
                        ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "init"]):
                subprocess.run([GIT, "-C", str(self.repo), *cmd], check=True, capture_output=True,
                               env={**self.env, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})

    def write_brief(self, text):
        """A fixture's settings become factory.toml and its prose FACTORY.md."""
        head, _, body = text.removeprefix("+++\n").partition("\n+++\n")
        (self.repo / "factory.toml").write_text(head + "\n")
        (self.repo / "FACTORY.md").write_text(body)

    def run(self, *args, check=True, cwd=None, **env):
        command = list(args)
        command[1:1] = ["--cwd", str(cwd or self.repo)]
        p = subprocess.run([sys.executable, str(SCRIPT), *command],
                           capture_output=True, text=True, env={**self.env, **env})
        if check and p.returncode:
            raise AssertionError(p.stderr + p.stdout)
        return p

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.tmp.cleanup()


def flag(args, name):
    return args[args.index(name) + 1]


class UpTests(unittest.TestCase):
    def launches(self, e, *names):
        """{name: (argv, env)}: the checked plans' native launch arguments, as up passes them."""
        with patch.dict(os.environ, e.env, clear=True):
            cfg = factory.Config(e.repo)
            plans = factory.checked(cfg, [factory.plan(cfg, n) for n in names or cfg.members])
            return {m["name"]: factory.launch_argv(m, pathlib.Path("/p.md")) for m in plans}


    def test_failed_check_launches_nothing_and_explains_the_fix(self):
        with Env(team_brief('''
            [members.frontend-dev]
            harness = "pi"
            model = "z-ai/glm-9"
            [members.lead-dev]
            harness = "codex"
            model = "gpt-6-luna"
        ''')) as e:
            p = e.run("check", check=False)
            self.assertEqual(p.returncode, 2)
            self.assertIn("Cannot launch: 1 member(s)", p.stdout)
            self.assertIn("pi has no model z-ai/glm-9 configured", p.stdout)
            self.assertIn("OpenRouter key", p.stdout)


    def test_thinking_levels_are_guarded(self):
        cases = [
            ("claude", "claude-opus-5-5", "max", "not allowed"),
            ("codex", "gpt-6-astra", "ultra", "not allowed"),
            ("codex", "gpt-6.2-astra", "xhigh", None),
            ("codex", "gpt-6.2-sol", "xhigh", None),
            ("codex", "gpt-6-luna", "xhigh", None),
            ("pi", "z-ai/glm-5.3", "max", None),
            ("pi", "z-ai/glm-5.3", "turbo", "has no thinking level"),
        ]
        for harness, model, thinking, error in cases:
            with self.subTest(harness=harness, thinking=thinking), Env(formation({
                "lead-dev": {"harness": harness, "model": model, "thinking": thinking},
            })) as e:
                result = e.run("check", "lead-dev", check=False)
                self.assertEqual(result.returncode, 2 if error else 0)
                if error:
                    self.assertIn(error, result.stdout)

    def test_model_availability_and_missing_model(self):
        with Env(formation({
            'lead-dev': {'harness': 'codex', 'model': 'gpt-7-nova'},
            'frontend-dev': {'harness': 'claude', 'model': 'z-ai/glm-5.3'},
            'designer': {'harness': 'claude', 'model': 'claude-opus-9'},
            'pm': {'harness': 'claude'},
        })) as e:
            result = e.run("check", "lead-dev", "frontend-dev", "designer", "pm", check=False)
            out = result.stdout
            self.assertIn("Codex does not offer gpt-7-nova", out)
            self.assertNotIn("gpt-reserve", out)  # hidden Codex models are not offered
            self.assertIn("z-ai/glm-5.3 is not a Claude model", out)
            self.assertIn("claude-opus-9 is not among", result.stderr)
            self.assertIn("no model set", out)

    def test_on_start_step_leads_every_closing_of_its_role_only(self):
        # The scheduler answered the closing's ready or pickup line and skipped its timer setup (agents#16).
        with Env(formation({n: CATALOG_MEMBERS[n] for n in ("lead-dev", "scheduler")})) as e:
            with patch.dict(os.environ, e.env, clear=True):
                cfg = factory.Config(e.repo)
                scheduler, lead = factory.plan(cfg, "scheduler"), factory.plan(cfg, "lead-dev")
            self.assertTrue(scheduler["on_start"].startswith("set up your timers"))
            self.assertEqual(lead["on_start"], "")
            step = f"Before the report below, {scheduler['on_start']}. Put the result in that report. "
            for closing in factory.closings("operator"):            # ready, pickup and new conversation
                self.assertEqual(factory.role_closing(scheduler, closing), step + closing)
                self.assertEqual(factory.role_closing(lead, closing), closing)

    def test_unknown_claude_model_warns_without_blocking(self):
        with Env(formation({"reviewer": {"harness": "claude", "model": "claude-future-9"}})) as e:
            result = e.run("check", "reviewer")
            self.assertIn("claude-future-9 is not among", result.stderr)
            with contextlib.redirect_stderr(io.StringIO()):
                argv = self.launches(e, "reviewer")["reviewer"][0]
            self.assertEqual(flag(argv, "--model"), "claude-future-9")

    def test_harness_not_installed(self):
        with Env(harnesses=("claude", "pi")) as e:
            out = e.run("check", "lead-dev", check=False).stdout
            self.assertIn("codex is not installed", out)
            self.assertIn("npm i -g @openai/codex", out)

    def test_local_model_and_ambiguous_providers(self):
        with Env(formation({
            'pm': {'harness': 'omp', 'model': 'nvidia/Qwen3.8-Flash-Next-NVFP4'},
            'lead-dev': {'harness': 'pi', 'model': 'z-ai/glm-5.3'},
            'qa': {'harness': 'omp', 'model': 'z-ai/glm-5.3'},
        }), models=MODELS + "ollama z-ai/glm-5.3\n") as e:
            out = e.run("check", "pm", "lead-dev", "qa", check=False).stdout
            self.assertIn("pax-vllm/nvidia/Qwen3.8-Flash-Next-NVFP4", out)  # omp's box table keeps the provider
            self.assertIn("pi serves z-ai/glm-5.3 from several providers: ollama/z-ai/glm-5.3, openrouter/z-ai/glm-5.3", out)
            self.assertIn("omp serves z-ai/glm-5.3 from several providers", out)

    def test_opencode_member_uses_its_config_and_standalone_server(self):
        with Env(formation({
            'reviewer': {'harness': 'opencode', 'model': 'z-ai/glm-5.3', 'thinking': 'high'},
        })) as e:
            argv, env = self.launches(e, "reviewer")["reviewer"]
            self.assertEqual(argv, ["--standalone", "--auto"])
            self.assertEqual(json.loads(env["OPENCODE_CONFIG_CONTENT"]), {"model": "openrouter/z-ai/glm-5.3#high"})
            cfg = factory.Config(e.repo)
            m = factory.plan(cfg, "reviewer")
            text = factory.message_for(cfg, m, [m], "operator", "ready")
            self.assertIn("You are reviewer", text)  # OpenCode gets its instructions as a message
            self.assertIn("# Team brief", text)


    def test_agy_trusted_merges_into_the_settings_it_already_passes(self):
        self.assertEqual(factory.agy_trusted(["--mode", "x", "--settings", '{"a":1}'], "/w"),
                         ["--mode", "x", "--settings", '{"a":1,"trustedWorkspaces":["/w"]}'])
        self.assertEqual(factory.agy_trusted(["--mode", "x"], "/w"),
                         ["--mode", "x", "--settings", '{"trustedWorkspaces":["/w"]}'])

    def test_agy_model_variants_and_guarded_permissions(self):
        cases = {"pm": ("gemini-4-neon", "low", "gemini-4-neon-low"),
                 "reviewer": ("gemini-4-neon-low", None, "gemini-4-neon-low"),
                 "designer": ("gemini-pro-orchestrator-neon", None, "gemini-pro-orchestrator-neon")}
        members = {name: {"harness": "agy", "model": model, "permissions": "guarded",
                          **({"thinking": level} if level else {})} for name, (model, level, _) in cases.items()}
        with Env(formation(members)) as e:
            launches = self.launches(e)
            with patch.dict(os.environ, e.env, clear=True):
                cfg = factory.Config(e.repo)
                dirs = {m["name"]: m["dir"] for m in factory.checked(cfg, [factory.plan(cfg, n) for n in cfg.members])}
            for name, (_, _, wanted) in cases.items():
                argv = launches[name][0]
                self.assertEqual(argv[:5], ["--model", wanted, "--mode", "accept-edits", "--settings"])
                # LC-7: the member's own folder is trusted for this launch only, in the session-only settings
                self.assertEqual(json.loads(argv[5]), {"toolPermission": "always-proceed",
                                                       "trustedWorkspaces": [str(dirs[name])]})
                self.assertEqual(argv.count("--settings"), 1)
            brief = e.run("brief").stdout
            self.assertIn("gemini-4-neon-low, low", brief)
            self.assertIn("gemini-pro-orchestrator-neon, default", brief)
            self.assertIn("agy offers: gemini-4-neon-high, gemini-4-neon-low, gemini-pro-orchestrator-neon",
                          e.run("harnesses").stdout)

    def test_agy_preflight_rejects_missing_models_and_conflicting_levels(self):
        with Env(formation({
            "pm": {"harness": "agy", "model": "gemini-4-neon-low", "thinking": "high"},
            "reviewer": {"harness": "agy", "model": "gemini-4-neon", "thinking": "max"},
            "designer": {"harness": "agy", "model": "Gemini 4 Neon (High)"},
        })) as e:
            result = e.run("check", check=False)
            self.assertEqual(result.returncode, 2)
            self.assertIn("gemini-4-neon-low has no thinking level 'high'", result.stdout)
            self.assertIn("Use one of: low.", result.stdout)
            self.assertIn("gemini-4-neon has no thinking level 'max'", result.stdout)
            self.assertIn("agy does not offer Gemini 4 Neon (High)", result.stdout)
        with Env(formation({"pm": {"harness": "agy"}}), harnesses=("claude",)) as e:
            self.assertIn("agy is not installed", e.run("check", check=False).stdout)

    def test_permissions_and_extra_args_come_from_the_brief(self):
        with Env(team_brief('''
            permissions = "guarded"
            [members.lead-dev]
            harness = "codex"
            model = "gpt-6-luna"
            args = ["--search"]
            [members.frontend-dev]
            harness = "claude"
            model = "claude-opus-5-5"
            [members.reviewer]
            harness = "codex"
            model = "gpt-6-astra"
            permissions = "full"
            [members.pm]
            harness = "omp"
            model = "z-ai/glm-5.3"
        ''')) as e:
            launches = self.launches(e, "lead-dev", "frontend-dev", "reviewer", "pm")
            starts = {n: argv for n, (argv, _) in launches.items()}
            self.assertEqual(starts["lead-dev"][-4:], ["--approve-for-me", "-c", "sandbox_workspace_write.network_access=true", "--search"])
            self.assertNotIn("-s", starts["lead-dev"])  # --approve-for-me cannot be combined with -s
            self.assertEqual(flag(starts["frontend-dev"], "--permission-mode"), "auto")
            self.assertNotIn("network", json.loads(factory.claude_settings("guarded", e.root / "m"))["sandbox"])
            self.assertEqual(starts["reviewer"][-1], "--dangerously-bypass-approvals-and-sandbox")
            self.assertEqual(starts["pm"][-2:], ["--approval-mode", "yolo"])  # omp has no guard that lets messages through
            e.write_brief(team_brief('''
            permissions = "yolo"
            [members.pm]
            harness = "claude"
        '''))
            self.assertIn("must be one of full, guarded", e.run("check", "pm", check=False).stderr)


    def test_full_claude_allows_unix_sockets_without_a_specific_socket(self):
        with patch.dict(os.environ, {"HC_TERMINAL_SOCKET": ""}):
            full = json.loads(factory.claude_settings("full", "/s/messages/x"))["sandbox"]
            self.assertEqual(full["network"], {"allowAllUnixSockets": True})
            guarded = json.loads(factory.claude_settings("guarded", "/s/messages/x"))["sandbox"]
            self.assertNotIn("network", guarded)


    def test_existing_member_settings_only_come_from_the_brief(self):
        with Env(git=True) as e:
            original = (e.repo / "factory.toml").read_bytes()
            for args in (("--role", "reviewer"), ("--model", "gpt-6-luna"), ("--harness", "claude"),
                         ("--thinking", "low"), ("--worktree",), ("--team", "ui")):
                p = e.run("up", "lead-dev", *args, check=False)
                self.assertEqual(p.returncode, 2)
                self.assertIn("unrecognized arguments", p.stderr)
            self.assertEqual((e.repo / "factory.toml").read_bytes(), original)
            with fake_hc.state_at(e.env["FAKE_HC_DIR"]) as state:
                self.assertEqual(state["received"], [])


@unittest.skipUnless(GIT, "git is not installed")
class WorktreeTests(unittest.TestCase):
    REUSABLE = formation({"lead-dev": {**CATALOG_MEMBERS["lead-dev"], "worktree": True}})
    SWITCH = ("switch", "--no-track", "--no-overwrite-ignore", "-c")
    PORCELAIN = ("status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none")

    BRIEF = '''
        [members.lead-dev]
        harness = "codex"
        role = "lead-dev"
        model = "gpt-6-luna"
        worktree = true
        [members.lead-dev-2]
        harness = "pi"
        role = "lead-dev"
        model = "z-ai/glm-5.3"
        worktree = "feature/login"
        [members.frontend-dev]
        harness = "claude"
        model = "claude-opus-5-5"
        worktree = "feature/login"
        [members.reviewer]
        harness = "codex"
        model = "gpt-6-astra"
    '''

    def test_worktree_members_get_their_own_checkout_and_commit_there(self):
        with Env(team_brief(self.BRIEF), git=True) as e:
            cfg = factory.Config(e.repo)
            with contextlib.redirect_stdout(io.StringIO()) as printed:
                for name in ("lead-dev", "lead-dev-2", "frontend-dev", "reviewer"):
                    m = factory.plan(cfg, name)
                    if m["branch"]:
                        self.assertIsNone(factory.ensure_worktree(cfg, m))
            out = printed.getvalue()
            trees = e.root / "repo.worktrees"
            self.assertEqual(sorted(p.name for p in trees.iterdir()), ["ada-lead-dev", "feature-login"])  # one is shared
            self.assertEqual(out.count("created worktree"), 2)
            branch = lambda d: subprocess.run([GIT, "-C", str(d), "rev-parse", "--abbrev-ref", "HEAD"],
                                              capture_output=True, text=True).stdout.strip()
            self.assertEqual((branch(trees / "ada-lead-dev"), branch(trees / "feature-login")),
                             ("ada/lead-dev", "feature/login"))
            names = ("lead-dev", "lead-dev-2", "frontend-dev", "reviewer")
            where = {n: factory.plan(cfg, n)["dir"] for n in names}
            self.assertEqual(where, {"lead-dev": str(trees / "ada-lead-dev"), "lead-dev-2": str(trees / "feature-login"),
                                     "frontend-dev": str(trees / "feature-login"), "reviewer": str(e.repo)})
            prompt = e.run("brief", "lead-dev").stdout
            self.assertIn("Commit small changes on the assigned branch", prompt)
            self.assertIn("`git switch --no-track --no-overwrite-ignore -c <branch> <base-sha>`", prompt)
            self.assertNotIn("`git merge main`", prompt)
            self.assertIn("agree who commits it for you", prompt)
            self.assertNotIn("Never run `git commit`", prompt)
            staging = "Stage only task files, never `git add -A` or `git add .`"
            self.assertIn(staging, prompt)
            self.assertNotIn("Do not stage files", prompt)
            shared = e.run("brief", "reviewer").stdout
            self.assertIn("Do not stage files. Never run `git commit`, `git merge` or `git push`. "
                          "operator stages only task files and commits.", shared)
            self.assertNotIn(staging, shared)
            pinned = e.run("brief", "lead-dev-2").stdout
            self.assertIn("Stay on your configured branch `feature/login`", pinned)
            self.assertIn("push your own assigned ticket branch without force", pinned)
            self.assertNotIn("git switch", pinned)
            brief = e.run("brief").stdout
            self.assertIn("| branch `feature/login` in `" + str(trees / "feature-login") + "` |", brief)
            self.assertIn("| worktree `" + str(trees / "ada-lead-dev") + "` |", brief)
            self.assertIn("`git diff main...<branch>`", brief)
            self.assertIn("| the main checkout |", brief)
            with contextlib.redirect_stdout(io.StringIO()) as again:
                self.assertIsNone(factory.ensure_worktree(cfg, factory.plan(cfg, "lead-dev")))
            self.assertEqual(again.getvalue(), "")                          # the checkout is kept

    def test_architects_get_commit_guidance_and_developers_keep_their_rules(self):
        """#251, @operator: an architect, in a worktree or the shared checkout, is guided and never told it may not
        commit; a worktree lead-dev and a shared reviewer keep their rules. The actual prompts and brief."""
        brief = '''
            [members.architect]
            harness = "claude"
            model = "claude-opus-5-5"
            worktree = true
            [members.architect-2]
            role = "architect"
            harness = "codex"
            model = "gpt-6-astra"
            [members.lead-dev]
            harness = "codex"
            model = "gpt-6-astra"
            worktree = true
            [members.reviewer]
            harness = "codex"
            model = "gpt-6-luna"
        '''
        never = ("Never run `git commit`", "Do not stage files", "only branch you commit to", "Never push",
                 "Stay in your worktree and on your branch",
                 "You are read-only", "Edits no code", "write only the plan")
        with Env(team_brief(brief), git=True) as e:
            tree, shared = e.run("brief", "architect").stdout, e.run("brief", "architect-2").stdout
            for prompt in (tree, shared):
                for rule in never:
                    self.assertNotIn(rule, prompt)
                self.assertIn("never `git add -A` or `git add .`", prompt)
            self.assertIn("- Commit as you need, on `ada/architect` by default.", tree)
            self.assertIn("You work in your own git worktree,", tree)
            self.assertIn("`git merge main`", tree)
            self.assertIn("- You may commit as you need. Other agents work in this checkout too", shared)
            self.assertIn("tell operator what you committed", shared)
            lead = e.run("brief", "lead-dev").stdout
            self.assertIn("Stay in your worktree.", lead)
            self.assertIn("push your own assigned ticket branch without force", lead)
            self.assertIn("its pull request against the integration branch without asking again", lead)
            self.assertIn("Never push main, the integration branch or anyone else's branch.", lead)
            self.assertIn("Never force-push or merge.", lead)
            reviewer = e.run("brief", "reviewer").stdout
            self.assertIn("Do not stage files. Never run `git commit`, `git merge` or `git push`.", reviewer)
            self.assertIn("You are read-only", reviewer)
            team = e.run("brief").stdout
            for line in team.splitlines():
                if line.startswith(("| **architect** |", "| **architect-2** |")):
                    self.assertIn("Designs boundaries, interfaces and a buildable plan. |", line)
            for rule in never + ("may not commit", "must not commit", "never commit", "read-only"):
                self.assertNotIn(rule, team)

    def test_new_worktree_branch_passes_no_track(self):
        env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "branch.autoSetupMerge", "GIT_CONFIG_VALUE_0": "always"}
        with Env(team_brief(self.BRIEF), git=True) as e, patch.dict(os.environ, {**e.env, **env}):
            cfg = factory.Config(e.repo)
            member = factory.plan(cfg, "lead-dev")
            config = e.repo / ".git/config"
            before = config.read_bytes()
            with patch.object(factory.subprocess, "run", wraps=subprocess.run) as run, contextlib.redirect_stdout(io.StringIO()):
                self.assertIsNone(factory.ensure_worktree(cfg, member))
                self.assertEqual(run.call_args.args[0], [
                    "git", "-C", str(e.repo), "worktree", "add", "-b", "ada/lead-dev", "--no-track", member["dir"],
                ])
                git_env = run.call_args.kwargs["env"]
                self.assertEqual({k: v for k, v in git_env.items() if k.startswith("GIT_")}, {"GIT_NO_LAZY_FETCH": "1"})
            self.assertEqual(config.read_bytes(), before)

    def test_numbered_worktree_and_no_repository(self):
        with Env(formation({**CATALOG_MEMBERS, "reviewer-2": {
            "role": "reviewer", "harness": "codex", "model": "gpt-6-luna", "worktree": True,
        }}), git=True) as e:
            cfg = factory.Config(e.repo)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertIsNone(factory.ensure_worktree(cfg, factory.plan(cfg, "reviewer-2")))
            self.assertTrue((e.root / "repo.worktrees/ada-reviewer-2").is_dir())
            self.assertIs(factory.Config(e.repo).members["reviewer-2"]["worktree"], True)
        with Env(team_brief(self.BRIEF)) as e:  # not a git repository
            (e.root / "bin/git").symlink_to(GIT)
            p = e.run("check", "lead-dev", check=False)
            self.assertEqual(p.returncode, 2)
            self.assertIn("a worktree needs a git repository with a commit", p.stdout)

    def test_distinct_branches_cannot_share_a_worktree_path(self):
        brief = formation({
            'lead-dev': {'harness': 'codex', 'model': 'gpt-6-luna', 'worktree': 'feature/a'},
            'lead-dev-2': {'role': 'lead-dev', 'harness': 'codex', 'model': 'gpt-6-luna', 'worktree': 'feature-a'},
        })
        with Env(brief, git=True) as e:
            result = e.run("check", "lead-dev", "lead-dev-2", check=False)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            for needle in ("worktree", "feature/a", "feature-a"):
                self.assertIn(needle, result.stdout)
            self.assertFalse((e.root / "repo.worktrees").exists())

    def checkout(self, env, name="lead-dev"):
        cfg = factory.Config(env.repo)
        member = factory.plan(cfg, name)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(factory.ensure_worktree(cfg, member))
        return cfg, member, pathlib.Path(member["dir"])

    @staticmethod
    def commit(root, message):
        e2e.git(root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", message)
        return e2e.git(root, "rev-parse", "HEAD").stdout.strip()

    def test_reusable_checkout_takes_two_ticket_bases_and_keeps_dirty_work(self):
        with Env(self.REUSABLE, git=True) as e:
            cfg, member, directory = self.checkout(e)
            base1 = e2e.git(e.repo, "rev-parse", "HEAD").stdout.strip()
            bootstrap = self.commit(directory, "unpublished bootstrap work")
            base2 = self.commit(e.repo, "new integration base")
            heads = []
            for index, base in enumerate((base1, base2), start=1):
                branch = f"ada/ticket-{index}"
                e2e.git(directory, *self.SWITCH, branch, base)
                self.assertEqual(e2e.git(directory, "branch", "--show-current").stdout.strip(), branch)
                self.assertEqual(e2e.git(directory, "rev-parse", "HEAD").stdout.strip(), base)
                heads.append(self.commit(directory, f"ticket {index}"))
                e.run("check", "lead-dev")
                self.assertIsNone(factory.ensure_worktree(cfg, member))
            dirty = directory / "untracked.txt"
            dirty.write_text("unfinished ticket 2\n")
            e.run("check", "lead-dev")
            self.assertIsNone(factory.ensure_worktree(cfg, member))
            self.assertEqual(dirty.read_text(), "unfinished ticket 2\n")
            self.assertEqual(e2e.git(directory, "rev-parse", "HEAD").stdout.strip(), heads[1])
            self.assertEqual(e2e.git(e.repo, "rev-parse", "refs/heads/ada/lead-dev").stdout.strip(), bootstrap)
            self.assertEqual(e2e.git(e.repo, "rev-parse", "HEAD").stdout.strip(), base2)
            self.assertNotEqual(*heads)
            brief = e.run("brief").stdout
            self.assertIn(f"| worktree `{directory}` |", brief)
            self.assertNotIn("branch `ada/lead-dev`", brief)
            self.assertIn("git -C <its path> branch --show-current", brief)

    def test_reusable_worktree_rejects_detached_stale_and_foreign_checkouts(self):
        for case, expected in (("detached", "detached HEAD"), ("stale", "stale worktree registration"),
                               ("foreign", "does not match its registration"), ("unborn", "has no checked-out commit")):
            with self.subTest(case=case), Env(self.REUSABLE, git=True) as e:
                cfg, member, directory = self.checkout(e)
                if case == "detached":
                    e2e.git(directory, "switch", "--detach")
                elif case == "unborn":
                    e2e.git(directory, "switch", "--orphan", "new-root")
                else:
                    directory.rename(e.root / "displaced")
                    if case == "foreign":
                        directory.mkdir()
                        e2e.git(directory, "init", "-b", member["branch"])
                        self.commit(directory, "foreign checkout claiming the same branch")
                result = e.run("check", "lead-dev", check=False)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(expected, result.stdout)
                self.assertIn(expected, factory.ensure_worktree(cfg, member))

    def test_worktree_rejects_main_alias_and_other_members_reserved_branch(self):
        brief = formation({name: {**CATALOG_MEMBERS[name], "worktree": True} for name in ("lead-dev", "frontend-dev")})
        with Env(brief, git=True) as e:
            cfg = factory.Config(e.repo)
            target = pathlib.Path(factory.plan(cfg, "lead-dev")["dir"])
            target.parent.mkdir()
            target.symlink_to(e.repo, target_is_directory=True)
            refused = e.run("check", "lead-dev", check=False)
            self.assertEqual(refused.returncode, 2)
            self.assertIn("aliases the main checkout", refused.stdout)
            target.unlink()
            _, _, directory = self.checkout(e)
            e2e.git(directory, *self.SWITCH, "ada/frontend-dev", "HEAD")
            refused = e.run("check", "lead-dev", check=False)
            self.assertEqual(refused.returncode, 2)
            self.assertIn("@frontend-dev's reserved worktree", refused.stdout)
            e.write_brief(formation({
                "lead-dev": {**CATALOG_MEMBERS["lead-dev"], "worktree": True},
                "frontend-dev": {**CATALOG_MEMBERS["frontend-dev"], "worktree": True, "disabled": True},
            }))
            refused = e.run("check", "lead-dev", check=False)
            self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
            self.assertIn("@frontend-dev's reserved worktree", refused.stdout)

    def test_launch_rechecks_registration_after_same_repo_git_pointer_changes(self):
        with Env(self.REUSABLE, git=True) as e:
            cfg, member, directory = self.checkout(e)
            self.assertTrue(factory.Checker(cfg).check_worktree(member))
            other = e.root / "other"
            e2e.git(e.repo, "worktree", "add", "-b", "other-branch", str(other))
            (directory / ".git").write_bytes((other / ".git").read_bytes())
            self.assertIn("does not match its registration", factory.ensure_worktree(cfg, member))

    def test_worktree_reads_and_creation_ignore_inherited_git_overrides(self):
        with Env(self.REUSABLE, git=True) as e, Env(git=True) as other:
            e2e.git(e.repo, "branch", "-m", "integration")
            e2e.git(other.repo, "branch", "-m", "foreign")
            env = {"GIT_DIR": str(other.repo / ".git"), "GIT_COMMON_DIR": str(other.repo / ".git"),
                   "GIT_NO_LAZY_FETCH": "0"}
            before = e2e.git(other.repo, "worktree", "list", "--porcelain").stdout
            with patch.dict(os.environ, env):
                cfg, member, directory = self.checkout(e)
                self.assertEqual(cfg.main_branch, "integration")
                self.assertTrue(factory.Checker(cfg).check_worktree(member))
            self.assertIn(str(directory), e2e.git(e.repo, "worktree", "list", "--porcelain").stdout)
            self.assertEqual(e2e.git(other.repo, "worktree", "list", "--porcelain").stdout, before)
            prompt = e.run("brief", "lead-dev", **env).stdout
            self.assertIn("on branch `integration`", prompt)
            self.assertNotIn("on branch `foreign`", prompt)

    def test_worktree_inspection_failure_cannot_create_a_checkout(self):
        with Env(self.REUSABLE, git=True) as e:
            cfg = factory.Config(e.repo)
            member = factory.plan(cfg, "lead-dev")
            original = factory.repo_git

            def git_with_failed_list(root, *args, **options):
                if args[:2] == ("worktree", "list"):
                    return subprocess.CompletedProcess(args, 128, b"", b"registration read refused")
                return original(root, *args, **options)

            with patch.object(factory, "repo_git", side_effect=git_with_failed_list) as run:
                with self.assertRaisesRegex(factory.Problem, "registration read refused"):
                    factory.Checker(cfg).check_worktree(member)
                self.assertIn("registration read refused", factory.ensure_worktree(cfg, member))
            self.assertFalse(any(c.args[1:3] == ("worktree", "add") for c in run.call_args_list))
            self.assertFalse(pathlib.Path(member["dir"]).exists())

    def test_shared_developer_keeps_no_stage_commit_and_push_rules(self):
        with Env(formation({"lead-dev": CATALOG_MEMBERS["lead-dev"]})) as e:
            prompt = e.run("brief", "lead-dev").stdout
            self.assertIn("Do not stage files. Never run `git commit`, `git merge` or `git push`.", prompt)
            self.assertNotIn("push your own assigned ticket branch", prompt)

    def test_mixed_brief_keeps_shared_checkout_reviews_diff_first(self):
        members = {"lead-dev": CATALOG_MEMBERS["lead-dev"],
                   "architect": {**CATALOG_MEMBERS["architect"], "worktree": True}}
        with Env(formation(members), git=True) as e:
            brief = e.run("brief").stdout
            row = next(line for line in brief.splitlines() if line.startswith("| **lead-dev** |"))
            self.assertTrue(row.endswith("| the main checkout |"))
            self.assertIn("For committed work, name the branch and exact commit in the review request.", brief)
            self.assertIn("For ordinary uncommitted work in the shared checkout, request review of the exact diff.", brief)

    def test_project_push_ban_overrides_worktree_developer_permission(self):
        members = {"lead-dev": {**CATALOG_MEMBERS["lead-dev"], "worktree": True}}
        ban = "Do not push any branches."
        with Env(formation(members)) as e:
            (e.repo / "FACTORY.md").write_text(f"# Factory\n\n{ban}\n")
            cfg = factory.Config(e.repo)
            member = factory.plan(cfg, "lead-dev")
            prompt = e.run("brief", "lead-dev").stdout
            brief = e.run("brief").stdout
            delivery = factory.message_for(cfg, member, [member], "operator")
            self.assertIn("may push your own assigned ticket branch without force", prompt)
            self.assertIn(ban, brief)
            self.assertIn(ban, delivery)
            self.assertIn("may push your own assigned ticket branch without force", delivery)
            for text in (prompt, brief, delivery):
                self.assertEqual(text.count("takes precedence over the member's standing instructions"), 1)
                self.assertIn("If the project gives no rule for a push, follow the standing instructions.", text)
                self.assertIn("A project-wide push ban includes a developer's own assigned ticket branch.", text)

    def test_ticket_switch_leaves_existing_branch_and_ignored_file_alone(self):
        with Env(self.REUSABLE, git=True) as e:
            _, member, directory = self.checkout(e)
            base = e2e.git(directory, "rev-parse", "HEAD").stdout.strip()
            e2e.git(e.repo, "branch", "ada/existing", base)
            untracked = directory / "untracked"
            untracked.write_text("wait before switching\n")
            self.assertIn("?? untracked", e2e.git(directory, *self.PORCELAIN).stdout)
            untracked.unlink()

            (e.repo / ".git/info/exclude").write_text("cache.txt\n")
            incoming = e.repo / "cache.txt"
            incoming.write_text("incoming tracked file\n")
            e2e.git(e.repo, "add", "-f", "cache.txt")
            new_base = self.commit(e.repo, "track cache path in the ticket base")
            ignored = directory / "cache.txt"
            ignored.write_text("keep the local ignored file\n")
            self.assertEqual(e2e.git(directory, *self.PORCELAIN).stdout, "")

            for new_branch, sha in (("ada/existing", base), ("ada/conflicting", new_base)):
                switched = e2e.git(directory, *self.SWITCH, new_branch, sha, check=False)
                self.assertNotEqual(switched.returncode, 0)
                self.assertEqual(e2e.git(directory, "branch", "--show-current").stdout.strip(), member["branch"])
                self.assertEqual(e2e.git(directory, "rev-parse", "HEAD").stdout.strip(), base)
                self.assertEqual(ignored.read_text(), "keep the local ignored file\n")
            self.assertNotEqual(e2e.git(e.repo, "show-ref", "--verify", "--quiet", "refs/heads/ada/conflicting",
                                      check=False).returncode, 0)
            self.assertEqual(e2e.git(e.repo, "rev-parse", "refs/heads/ada/existing").stdout.strip(), base)

    def test_paused_merge_bars_ticket_start_even_when_porcelain_is_empty(self):
        with Env(self.REUSABLE, git=True) as e:
            _, member, directory = self.checkout(e)
            base = self.commit(e.repo, "other empty commit")
            e2e.git(directory, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "merge", "--no-ff", "--no-commit", base)
            self.assertEqual(e2e.git(directory, *self.PORCELAIN).stdout, "")
            self.assertEqual(e2e.git(directory, "rev-parse", "MERGE_HEAD").stdout.strip(), base)
            prompt = e.run("brief", "lead-dev").stdout
            self.assertIn("confirm no Git operation is in progress", prompt)
            result = e2e.git(directory, *self.SWITCH, "ada/new-ticket", base, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(e2e.git(directory, "branch", "--show-current").stdout.strip(), member["branch"])
            self.assertNotEqual(e2e.git(e.repo, "show-ref", "--verify", "--quiet", "refs/heads/ada/new-ticket",
                                      check=False).returncode, 0)

    def test_check_rejects_unregistered_or_wrong_branch_directory(self):
        for existing in ("directory", "wrong-branch"):
            with self.subTest(existing=existing), Env(git=True) as e:
                setting = "true" if existing == "directory" else '"ada/lead-dev"'
                e.write_brief(CATALOG.replace('[members.lead-dev]', f'[members.lead-dev]\nworktree = {setting}'))
                target = e.root / "repo.worktrees/ada-lead-dev"
                if existing == "directory":
                    target.mkdir(parents=True)
                else:
                    subprocess.run([GIT, "-C", str(e.repo), "worktree", "add", "-b", "unrelated", str(target)],
                                   check=True, capture_output=True, env=e.env)
                result = e.run("check", "lead-dev", check=False)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("worktree", result.stdout)

    def test_branch_names_git_rejects_fail_the_check(self):
        team = ('[members.reviewer]\nharness = "codex"\nmodel = "gpt-6-luna"\n'
                '[members.lead-dev]\nharness = "codex"\nmodel = "gpt-6-luna"\nworktree = {}\n')
        cases = [(f'user = "{u}"\n', "true") for u in (".ada", "ada..x", "ada.lock", "-ada")] + [("", '"feature//x"'), ("", '"x.lock"')]
        for settings, worktree in cases:
            with self.subTest(settings=settings, worktree=worktree), Env(team_brief(settings + team.format(worktree)), git=True) as e:
                p = e.run("check", check=False)
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                self.assertIn("is not a branch name git accepts", p.stdout)
                self.assertIn("Change `user`, or this member's `worktree`", p.stdout)


@unittest.skipUnless(GIT, "git is not installed")
class SandboxExcludeTests(unittest.TestCase):
    def repository(self):
        env = self.enterContext(Env(git=True))
        self.enterContext(patch.dict(os.environ, {"HOME": str(env.home), "XDG_CONFIG_HOME": str(env.home / ".config")}))
        return env

    @staticmethod
    def status(root):
        return e2e.git(root, "status", "--porcelain=v1", "--untracked-files=all").stdout

    def test_one_block_covers_a_worktree_and_keeps_real_paths(self):
        env = self.repository()
        settings = env.repo / ".vscode/settings.json"
        settings.parent.mkdir()
        settings.write_text("{}\n")
        e2e.git(env.repo, "add", ".vscode/settings.json")
        WorktreeTests.commit(env.repo, "track editor settings")
        member = env.root / "member"
        e2e.git(env.repo, "worktree", "add", "-b", "ticket", str(member))
        for root in (env.repo, member):
            (root / ".bashrc").touch()
            (root / ".mcp.json").touch()
        (member / ".claude/commands").mkdir(parents=True)
        (member / ".claude/commands/command.md").write_text("project command\n")
        (env.repo / "sub/.bashrc").touch()
        settings.write_text('{"project":true}\n')
        (env.repo / ".vscode/new.json").write_text("{}\n")

        self.assertEqual(factory.exclude_sandbox_mounts(env.repo), env.repo / ".git/info/exclude")
        self.assertEqual(self.status(env.repo), " M .vscode/settings.json\n?? .vscode/new.json\n?? sub/.bashrc\n")
        self.assertEqual(self.status(member), "?? .claude/commands/command.md\n")

    def test_a_team_below_the_top_is_covered_in_a_linked_worktree(self):
        env = self.repository()
        (env.repo / "sub/project.txt").write_text("project\n")
        e2e.git(env.repo, "add", "sub/project.txt")
        WorktreeTests.commit(env.repo, "track project folder")
        member = env.root / "member"
        e2e.git(env.repo, "worktree", "add", "-b", "ticket", str(member))
        for root in (env.repo / "sub", member, member / "sub"):
            (root / ".bashrc").touch()
        (env.repo / "sub/deeper").mkdir()
        (env.repo / "sub/deeper/.bashrc").touch()

        exclude = factory.exclude_sandbox_mounts(member / "sub")
        self.assertEqual(exclude, env.repo / ".git/info/exclude")
        self.assertTrue({"/.bashrc", "/sub/.bashrc"} <= set(exclude.read_text().splitlines()))
        self.assertEqual(self.status(env.repo), "?? sub/deeper/.bashrc\n")
        self.assertEqual(self.status(member), "")

    def test_owner_rules_are_not_undone(self):
        for rule in ("/.vscode/", "!/.vscode/", "global", "exact"):
            with self.subTest(rule=rule):
                env = self.repository()
                exclude = env.repo / ".git/info/exclude"
                local = "" if rule == "global" else "!/.mcp.json\n.bashrc\n" if rule == "exact" else rule + "\n"
                exclude.write_text(local)
                if rule == "global":
                    ignore = env.home / ".config/git/ignore"
                    ignore.parent.mkdir(parents=True)
                    ignore.write_text(".idea/\n")
                    folder = env.repo / ".idea"
                else:
                    folder = env.repo / ".vscode"
                folder.mkdir()
                (folder / "private.json").touch()

                self.assertEqual(factory.exclude_sandbox_mounts(env.repo), exclude)
                text = exclude.read_text()
                self.assertTrue(text.startswith(local))
                lines = text.splitlines()
                status = self.status(env.repo)
                if rule == "global":
                    self.assertIn("/.idea", lines)
                    self.assertNotIn("!/.idea/", lines)
                    self.assertNotIn(".idea/private.json", status)
                elif rule == "exact":
                    for line in ("/.mcp.json", "!/.mcp.json/", "/.bashrc", "!/.bashrc/"):
                        self.assertNotIn(line, lines)
                else:
                    self.assertIn("/.vscode", lines)
                    if rule.startswith("!"):
                        self.assertIn("?? .vscode/private.json", status)
                        self.assertGreater(text.rindex("!/.vscode/"), text.index("/.vscode\n"))
                        (folder / "private.json").unlink()
                        folder.rmdir()
                        folder.touch()
                        self.assertNotIn(".vscode", self.status(env.repo))
                    else:
                        self.assertNotIn("!/.vscode/", lines)
                        self.assertNotIn(".vscode", status)

    def test_missing_entries_join_the_block_and_owner_edits_stay(self):
        env = self.repository()
        exclude = factory.exclude_sandbox_mounts(env.repo)
        removed = {b"/.zshrc", b"!/.zshrc/", b"!/.vscode/"}
        old = b"\n".join(line for line in exclude.read_bytes().splitlines() if line not in removed) + b"\n/owner-cache\n"
        exclude.write_bytes(old)

        self.assertEqual(factory.exclude_sandbox_mounts(env.repo), exclude)
        new = exclude.read_bytes()
        self.assertEqual(new, old + b"/.zshrc\n!/.zshrc/\n")
        self.assertEqual(new.count(factory.EXCLUDE_MARK.encode()), 1)
        self.assertIsNone(factory.exclude_sandbox_mounts(env.repo))

    def test_a_symlinked_exclude_is_left_alone(self):
        for complete in (False, True):
            with self.subTest(complete=complete):
                env = self.repository()
                exclude = env.repo / ".git/info/exclude"
                target = env.repo / ".gitignore"
                if complete:
                    factory.exclude_sandbox_mounts(env.repo)
                    exclude.rename(target)
                else:
                    target.write_bytes(b"factory.toml\n")
                    exclude.unlink()
                before = target.read_bytes()
                exclude.symlink_to(target)

                with self.assertRaisesRegex(OSError, "symbolic link"):
                    factory.exclude_sandbox_mounts(env.repo)
                self.assertEqual(exclude.readlink(), target)
                self.assertEqual(target.read_bytes(), before)

    def test_the_projects_own_symlinks_and_files_stay_visible(self):
        env = self.repository()
        (env.root / "settings/commands").mkdir(parents=True)
        (env.repo / ".vscode").symlink_to(env.root / "settings", target_is_directory=True)
        (env.repo / ".claude").symlink_to(env.root / "settings", target_is_directory=True)
        (env.repo / ".mcp.json").write_text("{}\n")
        (env.repo / ".bashrc").touch()

        exclude = factory.exclude_sandbox_mounts(env.repo)
        self.assertEqual(self.status(env.repo), "?? .claude\n?? .mcp.json\n?? .vscode\n")
        self.assertIn("/.bashrc", exclude.read_text().splitlines())
        self.assertNotIn("/.vscode", exclude.read_text().splitlines())
        self.assertNotIn("/.mcp.json", exclude.read_text().splitlines())
        (env.repo / ".vscode").unlink()
        self.assertEqual(factory.exclude_sandbox_mounts(env.repo), exclude)
        self.assertEqual(exclude.read_text().splitlines()[-2:], ["/.vscode", "!/.vscode/"])
        self.assertEqual(exclude.read_text().count(factory.EXCLUDE_MARK), 1)

    def test_real_files_in_either_worktree_keep_a_shared_entry_out(self):
        for member_owns_file in (False, True):
            with self.subTest(member_owns_file=member_owns_file):
                env = self.repository()
                member = env.root / "member"
                e2e.git(env.repo, "worktree", "add", "-b", "ticket", str(member))
                owner, other = (member, env.repo) if member_owns_file else (env.repo, member)
                (owner / ".mcp.json").write_text("{}\n")
                (owner / ".vscode").symlink_to(env.home, target_is_directory=True)
                (other / ".bashrc").touch()

                exclude = factory.exclude_sandbox_mounts(other)
                self.assertNotIn("/.mcp.json", exclude.read_text().splitlines())
                self.assertNotIn("/.vscode", exclude.read_text().splitlines())
                self.assertEqual(self.status(owner), "?? .mcp.json\n?? .vscode\n")
                self.assertEqual(self.status(other), "")
                (other / ".mcp.json").touch()
                self.assertEqual(self.status(other), "?? .mcp.json\n")

    def test_no_repository_and_no_git_do_nothing(self):
        env = self.repository()
        plain = env.root / "plain"
        plain.mkdir()
        self.assertIsNone(factory.exclude_sandbox_mounts(plain))
        self.assertEqual(list(plain.iterdir()), [])
        exclude = env.repo / ".git/info/exclude"
        before = exclude.read_bytes()
        with patch.dict(os.environ, {"PATH": str(plain)}):
            self.assertIsNone(factory.exclude_sandbox_mounts(env.repo))
        self.assertEqual(exclude.read_bytes(), before)


class TeamStateTests(unittest.TestCase):
    def setUp(self):
        self.base = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.base / "repo"
        self.core = "0011223344556677"
        self.enterContext(patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.base / "cache")}))
        self.state = factory.state_dir(self.root, self.core)
        self.metadata = {"root": str(self.root), "team": factory.team_key(self.root), "core": self.core, "up": True}

    def test_state_dir_uses_the_checkout_and_core(self):
        self.assertEqual(self.state, self.base / "cache" / "factory-skill" /
                         factory.team_key(self.root) / "00112233")
        with patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.base / "another-cache")}):
            self.assertEqual(factory.open_log(self.state).state, self.state)
        for invalid in ("relative", str(self.state.parent), str(self.state) + "/../00112233"):
            with self.subTest(invalid=invalid), self.assertRaises(factory.Problem):
                factory.open_log(invalid)
        self.assertFalse(self.state.exists())

    def test_read_team_missing_is_empty_and_unreadable_is_a_problem(self):
        self.assertEqual(factory.read_team(self.state), {})
        self.assertFalse(self.state.exists())
        self.state.mkdir(parents=True)
        self.assertEqual(factory.read_team(self.state), {})
        path = self.state / "team.json"
        for value in (b"torn", b'{"v":1}', json.dumps({"v": True, **self.metadata}).encode()):
            with self.subTest(value=value), self.assertRaisesRegex(factory.Problem, "team.json cannot be read"):
                path.write_bytes(value)
                factory.read_team(self.state)
        path.unlink()
        outside = self.base / "outside.json"
        outside.write_text(json.dumps({"v": 1, **self.metadata}))
        path.symlink_to(outside)
        with self.assertRaisesRegex(factory.Problem, "team.json cannot be read"):
            factory.read_team(self.state)
        self.assertTrue(path.is_symlink())

    def test_update_team_keeps_other_keys_and_is_atomic(self):
        expected = {"v": 1, **self.metadata, "layout": {"tab": "one"}}
        self.assertEqual(factory.update_team(self.state, **self.metadata, layout={"tab": "one"}), expected)
        self.assertEqual(factory.read_team(self.state), expected)
        path = self.state / "team.json"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        with patch.object(factory.os, "replace", side_effect=OSError("replace failed")):
            with self.assertRaisesRegex(OSError, "replace failed"):
                factory.update_team(self.state, up=False)
        self.assertEqual(list(self.state.iterdir()), [path])
        self.assertEqual(factory.read_team(self.state), expected)
        self.assertEqual(factory.update_team(self.state, up=False), {**expected, "up": False})

    def test_update_team_reset_replaces_unreadable(self):
        self.state.mkdir(parents=True)
        path = self.state / "team.json"
        path.write_text("torn")
        with self.assertRaises(factory.Problem):
            factory.update_team(self.state, **self.metadata)
        self.assertEqual(path.read_text(), "torn")
        factory.update_team(self.state, reset=True, **self.metadata)
        self.assertEqual(factory.read_team(self.state), {"v": 1, **self.metadata})

    def test_log_refresh_rebuilds_an_edited_prefix(self):
        log = factory.open_log(self.state)
        log.add("pm", ["operator"], "one")
        box = factory.Box(log.path)
        log.refresh(box)
        self.assertEqual(box.msgs[1]["text"], "one")
        before = log.path.stat()
        log.path.write_bytes(log.path.read_bytes().replace(b'"one"', b'"two"'))
        os.utime(log.path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000))
        log.add("pm", ["operator"], "another message")
        log.refresh(box)
        self.assertEqual([msg["text"] for msg in box.msgs.values()], ["two", "another message"])
        absent = factory.open_log(self.state.with_name("absent"))
        partial = factory.Box.for_message(absent.path, 1, ["operator"], 10)
        with self.assertRaisesRegex(ValueError, "partial box"):
            absent.refresh(partial)
        self.assertEqual(list(partial.msgs), [1])


class DeliveryDecisionTests(unittest.TestCase):
    def setUp(self):
        self.cfg = types.SimpleNamespace(operator={"name": "operator"})
        self.box = factory.Box("log.jsonl")

    @staticmethod
    def terminal(name, status, *, kind="member", reported=None, state="live"):
        return {"address": f"t-{name}", "created_ms": 1, "state": state,
                "reported": status is not None if reported is None else reported,
                "status": {"state": status} if status is not None else None,
                "labels": {"factory.kind": kind, "factory.member": name}}

    def message(self, ident, kind="say", **extra):
        msg = {"t": "msg", "id": ident, "from": "operator", "to": ["lead-dev"], "text": str(ident),
               "kind": kind, "at": "2026-11-26T17:00:00Z", **extra}
        self.box.apply([msg, {"t": "ok", "id": ident}])
        return msg

    def briefed(self):
        self.message(1, "brief")
        receipt = {"t": "out", "id": 1, "to": "lead-dev", "term": "t-lead-dev", "at": "2026-11-26T17:00:00Z"}
        self.box.apply([{**receipt, "o": "sending"}, {**receipt, "o": "delivered", "started": True, "turn": 1}])

    def test_decide_M0_holds_before_M1(self):
        """#244: a held member's ordinary messages queue as held, ahead of every member row, even when it is
        stopped (M1 would drop them); briefs and the cancel notice still pass."""
        self.briefed()
        ordinary, notice = self.message(2), self.message(3, meta={"what": "cancel"})
        cfg = types.SimpleNamespace(operator={"name": "operator"}, members={"lead-dev": {"harness": "claude"}})
        for name, records in (("live", [self.terminal("lead-dev", "idle")]), ("stopped", [])):
            view = factory.View(records)
            with self.subTest(member=name):
                self.assertEqual(factory.decide("lead-dev", ordinary, view, self.box, cfg, 10, None, held=True),
                                 ("queue", "held"))
                self.assertNotEqual(factory.decide("lead-dev", notice, view, self.box, cfg, 10, None, held=True),
                                    ("queue", "held"))
                self.assertNotEqual(factory.decide("lead-dev", ordinary, view, self.box, cfg, 10, None),
                                    ("queue", "held"))
        brief = self.message(4, "brief")
        self.assertTrue(factory.passes_hold(brief) and factory.passes_hold(notice))
        self.assertFalse(factory.passes_hold(ordinary) or factory.passes_hold(self.message(5, meta={"what": "x"})))

    def test_operator_rows(self):
        for row, state, since, expected in (
            ("O1", "absent", None, ("queue", "gone")),
            ("O2", None, 6, ("hold",)),
            ("O2 first observation", None, None, ("hold",)),
            ("O3", None, 5, ("latch",)),
            ("O4", "blocked", None, ("queue", "blocked")),
            ("O5", "working", None, ("send", "t-operator")),
        ):
            with self.subTest(row=row):
                records = [] if state == "absent" else [self.terminal("operator", state, kind="operator")]
                decision = factory.decide("operator", {"kind": "say"}, factory.View(records),
                                          self.box, self.cfg, 10, since)
                self.assertEqual(decision, expected)

    def test_a_busy_operator_line_tells_the_sender_when_it_arrives(self):
        lines, code = factory.outcome_lines({"operator": {"o": "queued", "why": "busy"}}, "operator", "lead-dev")
        self.assertEqual(lines, ["@operator: queued (busy): Factory will deliver it when the operator's turn ends."])
        self.assertEqual(code, 0)                       # queued is stored: say succeeds

    def test_a_codex_operator_gets_messages_between_turns(self):
        """keeper.md §9 (#173): the live app selects the rule, the formation's harness only when none is reported;
        other operators are unchanged."""
        def view(name, state, app, kind="operator"):
            record = self.terminal(name, state, kind=kind)
            if app is not None:
                record["status"]["app"] = app
            return factory.View([record])
        for state, app, expected in (
            ("working", "codex", ("queue", "busy")),
            ("idle", "codex", ("send", "t-operator", "idle")),
            ("done", "codex", ("send", "t-operator")),
            ("error", "codex", ("send", "t-operator")),
            ("blocked", "codex", ("queue", "blocked")),
            ("working", "claude-code", ("send", "t-operator")),     # another harness now runs in the pane
            ("working", "fake", ("send", "t-operator")),
        ):
            with self.subTest(state=state, app=app):
                self.assertEqual(factory.decide("operator", {"kind": "say"}, view("operator", state, app),
                                                self.box, self.cfg, 10, None), expected)
        with patch.dict(self.cfg.operator, {"harness": "codex"}):
            self.assertEqual(factory.decide("operator", {"kind": "say"}, view("operator", "working", None),
                                            self.box, self.cfg, 10, None), ("queue", "busy"))
            self.assertEqual(factory.decide("operator", {"kind": "say"}, view("operator", "working", "claude"),
                                            self.box, self.cfg, 10, None), ("send", "t-operator"))
        boss = types.SimpleNamespace(**{**vars(self.cfg), "operator": {"name": "boss"}})
        self.assertEqual(factory.decide("boss", {"kind": "say"}, view("boss", "working", "codex"), self.box, boss, 10,
                                        None), ("queue", "busy"))

    def test_omp_gets_messages_between_turns_in_both_roles(self):
        """@operator's decision (#175, omp operator case 7 at 1be599e): a report arriving while omp worked replaced
        an earlier, independent one. omp joins Codex; pi, which passed two-senders, still steers."""
        def view(name, state, app, kind):
            record = self.terminal(name, state, kind=kind)
            record["status"]["app"] = app
            return factory.View([record])
        self.briefed()
        for name, kind, address in (("operator", "operator", "t-operator"), ("lead-dev", "member", "t-lead-dev")):
            for state, app, expected in (("working", "omp", ("queue", "busy")),
                                         ("idle", "omp", ("send", address, "idle")),
                                         ("done", "omp", ("send", address)), ("working", "pi", ("send", address))):
                with self.subTest(name=name, state=state, app=app):
                    self.assertEqual(factory.decide(name, {"kind": "say"}, view(name, state, app, kind), self.box,
                                                    self.cfg, 10, None), expected)

    def test_a_codex_member_gets_messages_between_turns_too(self):
        """@operator's decision (#173, Codex member case 7 two-senders at a65a1fe): the rule holds in both roles,
        after a member's own rows (not started, gone, starting, not ready, blocked); other members still steer."""
        def view(state, app, briefed=True):
            record = self.terminal("lead-dev", state)
            if app is not None:
                record["status"]["app"] = app
            return factory.View([record])
        self.briefed()
        for state, app, expected in (
            ("working", "codex", ("queue", "busy")),
            ("idle", "codex", ("send", "t-lead-dev", "idle")),
            ("done", "codex", ("send", "t-lead-dev")),
            ("blocked", "codex", ("queue", "blocked")),            # the member's own row first
            ("working", "claude-code", ("send", "t-lead-dev")),    # a Claude Code member still steers
            ("working", "pi", ("send", "t-lead-dev")),
        ):
            with self.subTest(state=state, app=app):
                self.assertEqual(factory.decide("lead-dev", {"kind": "say"}, view(state, app), self.box, self.cfg,
                                                0, None), expected)
        formed = types.SimpleNamespace(**{**vars(self.cfg), "members": {"lead-dev": {"harness": "codex"}}})
        self.assertEqual(factory.decide("lead-dev", {"kind": "say"}, view("working", None), self.box, formed, 0, None),
                         ("queue", "busy"))                         # no app reported: the formation's harness
        lines, code = factory.outcome_lines({"lead-dev": {"o": "queued", "why": "busy"}}, "operator", "operator")
        self.assertEqual((lines, code), (["@lead-dev: queued (busy): Factory will deliver it when @lead-dev's turn"
                                          " ends."], 0))

    def test_a_live_app_maps_to_its_harness_through_status_app(self):
        """agy reports "antigravity" and Claude Code "claude-code" (@operator's decision on agy as operator at
        5cdcbd4): decide finds the harness through status_app, so a between-turns rule would apply to them."""
        self.assertEqual([factory.harness_for_app(a) for a in ("codex", "antigravity", "claude-code", "fake", None)],
                         ["codex", "agy", "claude", None, None])
        record = self.terminal("operator", "working", kind="operator")
        record["status"]["app"] = "antigravity"
        with patch.dict(factory.TABLE["agy"], deliver="idle"):
            self.assertEqual(factory.decide("operator", {"kind": "say"}, factory.View([record]), self.box, self.cfg,
                                            10, None), ("queue", "busy"))
        self.assertEqual(factory.decide("operator", {"kind": "say"}, factory.View([record]), self.box, self.cfg, 10,
                                        None), ("send", "t-operator"))

    def test_stale_note_takes_precedence_over_an_absent_operator(self):
        note = {"kind": "note", "meta": {"what": "quiet"}}
        self.assertEqual(factory.decide("operator", note, factory.View([]), self.box, self.cfg, 10, None,
                                        still_true=False), ("drop", "no longer true"))

    def test_member_rows(self):
        for row, terminal, kind, expected in (
            ("M1", None, "say", ("drop", "stopped by down")),
            ("M2", self.terminal("lead-dev", None, reported=True), "say", ("queue", "gone")),
            ("M2 finished", self.terminal("lead-dev", None, state="finished"), "say", ("queue", "gone")),
            ("M3", self.terminal("lead-dev", None), "brief", ("hold",)),
            ("M4", self.terminal("lead-dev", "blocked"), "say", ("queue", "not ready")),
            ("M5", self.terminal("lead-dev", "blocked"), "brief", ("queue", "blocked")),
            ("M6", self.terminal("lead-dev", "working"), "brief", ("send", "t-lead-dev")),
        ):
            with self.subTest(row=row):
                view = factory.View([] if terminal is None else [terminal])
                self.assertEqual(factory.decide("lead-dev", {"kind": kind}, view, self.box, self.cfg, 0, None),
                                 expected)
        self.briefed()
        view = factory.View([self.terminal("lead-dev", "working")])
        self.assertEqual(factory.decide("lead-dev", {"kind": "say"}, view, self.box, self.cfg, 0, None),
                         ("send", "t-lead-dev"))

    def test_head_prefers_newest_startup_brief_then_preserves_order(self):
        first = self.message(1)
        self.assertEqual(factory.eligible_messages("lead-dev", self.box, False), ([first], []))
        older = self.message(2, "brief")
        latest = self.message(3, "brief")
        later = self.message(4)
        self.assertEqual(factory.eligible_messages("lead-dev", self.box, True), ([first, older, latest, later], []))
        self.assertEqual(factory.eligible_messages("lead-dev", self.box, False), ([latest], [(older, "superseded")]))
        self.assertEqual(factory.eligible_messages("another", self.box, False), ([], []))


class ManualClock:
    def __init__(self):
        self.now = 0
        self.start = time.time()

    def monotonic(self):
        return self.now

    def time(self):
        return self.start + self.now

    @staticmethod
    def strftime(*args):
        return time.strftime(*args)

    def gmtime(self):
        return time.gmtime(self.time())

    @staticmethod
    def localtime(seconds):
        return time.localtime(seconds)

    def sleep(self, seconds):
        self.now += seconds


class MessageEnvelopeTests(unittest.TestCase):
    def test_linked_answer_can_also_request_a_reply(self):
        msg = {"id": 8, "kind": "say", "from": "operator", "to": ["reviewer"], "reply_to": [2, 4],
               "needs_reply": True, "at": "2026-11-28T23:59:59Z", "text": "Literal `@scope/pkg`.\n\n"}
        state = pathlib.Path("/tmp/a team with spaces")
        lead = factory.reply_lead(msg, "reviewer", state)
        self.assertEqual(lead[0], "Reply to messages 2, 4.")
        line = lead[1].split(" and run ", 1)[1].split(". Use your draft", 1)[0]
        self.assertEqual(shlex.split(line), ["python3", str(factory.SCRIPT), "say", "operator", "--reply-to", "8",
                                          "--file", str(state / "messages/reviewer/reply-8.md")])
        self.assertTrue(factory.pane_message(msg, "reviewer", lead).endswith("Literal `@scope/pkg`.\n\n"))

    def test_recipient_and_send_time_stay_bound_to_the_committed_message(self):
        msg = {"id": 358, "kind": "say", "from": "keeper", "to": ["reviewer", "boss"],
               "at": "2026-11-28T23:59:59Z", "text": "Use `@scope/pkg` and email a@example.org.\n\n"}
        with patch.object(factory, "utc_now", return_value="2026-11-29T00:00:01Z"):
            self.assertEqual(factory.pane_message(msg, "reviewer"),
                             "[message 358 | from keeper | to reviewer | sent 2026-11-28T23:59:59Z]\n"
                             "Use `@scope/pkg` and email a@example.org.\n\n")
            self.assertEqual(factory.pane_message(msg, "boss", ["This replaces message 219."]),
                             "[message 358 | from keeper | to boss | sent 2026-11-28T23:59:59Z]\n"
                             "This replaces message 219.\nUse `@scope/pkg` and email a@example.org.\n\n")

    def test_brief_and_automated_note_have_distinct_headers(self):
        msg = {"id": 359, "kind": "brief", "from": "boss", "to": ["lead-dev"],
               "at": "2026-11-28T23:59:59Z", "text": "Team brief"}
        self.assertEqual(factory.pane_message(msg, "lead-dev"),
                         "[message 359 | from boss | to lead-dev | sent 2026-11-28T23:59:59Z]\nTeam brief\n")
        note = {**msg, "kind": "note", "from": "factory", "to": ["boss"], "text": "team quiet"}
        self.assertEqual(factory.pane_message(note, "boss"),
                         "[factory note] [message 359 | to boss | sent 2026-11-28T23:59:59Z]\nteam quiet\n")

    def test_batch_budget_uses_utf8_and_an_intact_singleton(self):
        first = {"id": 1, "kind": "say", "from": "boss", "at": "2026-11-28T23:59:59Z", "text": "é" * 600}
        second = {**first, "id": 2}
        messages = [first, second]
        exact = len("\n".join(factory.pane_message(m, "lead-dev") for m in messages).encode("utf-8"))
        with patch.object(factory, "BATCH_BYTES", exact):
            self.assertEqual(factory.batch_prefix(messages, "lead-dev"), (messages, "", []))
        with patch.object(factory, "BATCH_BYTES", exact - 1):
            selected, foot, missed = factory.batch_prefix(messages, "lead-dev")
            self.assertEqual(selected, [first])
            self.assertEqual(missed, [])
            self.assertIn("1 more message (#2)", foot)
        with patch.object(factory, "BATCH_BYTES", 10):
            self.assertEqual(factory.batch_prefix(messages, "lead-dev"), ([first], foot, []))
            self.assertEqual(factory.batch_prefix([first], "lead-dev"), ([first], "", []))

    def test_notice_stays_one_line_for_a_long_backlog(self):
        anchor = {"id": 2001, "kind": "say", "from": "pm", "at": "2026-12-03T00:00:00Z",
                  "text": "x" * factory.BATCH_BYTES}
        updates = [{**anchor, "id": ident, "text": "update"} for ident in range(1, 2001)]
        selected, notice, missed = factory.batch_prefix([anchor], "operator", updates=updates)
        self.assertEqual((selected, missed), ([anchor], updates))
        self.assertIn("2000 more messages (#1 to #2000)", notice)
        self.assertIn(factory.factory_command("inbox", "--for", "operator", "--id", "1-2000"), notice)
        self.assertEqual(len(notice.splitlines()), 1)
        self.assertLess(len(notice), 512)


class TeamCase(HcBackend, unittest.TestCase):
    brief_toml = UI

    def setUp(self):
        super().setUp()
        self.env = self.enterContext(Env(self.brief_toml))
        self.enterContext(patch.dict(os.environ, {"XDG_CACHE_HOME": self.env.env["XDG_CACHE_HOME"]}))
        self.root = self.env.repo
        self.cfg = factory.Config(self.root)
        self.team = factory.team_key(self.root)
        self.hc.list(self.team)  # learn the core ID before computing the state path
        self.state_dir = factory.state_dir(self.root, self.hc.core)
        factory.update_team(self.state_dir, root=str(self.root), team=self.team, core=self.hc.core, up=True)
        self.log = factory.open_log(self.state_dir)
        self.clock = ManualClock()
        self.jobs, self.pane = [], []
        self.keeper = factory.Keeper(self.state_dir, self.hc, self.clock, self.pane.append, self.jobs.append)
        self.keeper.title_out = self.title = io.StringIO()

    def terminal(self, name, *, kind="member", status="idle"):
        labels = {"factory.team": self.team, "factory.kind": kind,
                  "factory.member": name, "factory.dir": str(self.state_dir)}
        if REAL_HC:
            terminal, agent_log = self.launch("silent" if status is None else "reports", name=name)
            self.hc.label(terminal, labels)
            return terminal, agent_log
        return self.fake.add(labels, status), None

    def briefed(self, name, terminal):
        ident = self.log.add("operator", [name], "brief completed", kind="brief")[0]
        _, box = self.log.read_box()
        self.log.out(box, ident, name, "sending", term=terminal)
        self.log.out(box, ident, name, "delivered", term=terminal, started=True, turn=0)

    def add(self, name, body="first", **extra):
        return self.log.add("pm", [name], body, **extra)[0]

    def outcome(self, ident, name="lead-dev"):
        return self.log.read_box()[1].outcome(ident, name)

    def wires(self, *ids, recipient="lead-dev"):
        messages = {m["id"]: m for m in self.log.read()[0] if m["t"] == "msg"}
        return [factory.pane_message(messages[ident], recipient) for ident in ids]

    def run_jobs(self, *, reverse=False):
        jobs, self.jobs[:] = list(self.jobs), []
        for job in reversed(jobs) if reverse else jobs:
            job()

    def cmd(self, terminal, *argv):
        out, err, code = io.StringIO(), io.StringIO(), 0
        hc_bin = self.hc.bin or factory.HC
        env = {"HC_BIN": hc_bin, **({"HC_TERMINAL_ID": terminal} if terminal else {})}
        with (patch.dict(os.environ, env), patch.object(factory, "HC", hc_bin),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            if not terminal:
                os.environ.pop("HC_TERMINAL_ID", None)
            try:
                factory.main([*argv, "--cwd", str(self.root)] if argv[0] != "say" else list(argv))
            except SystemExit as error:
                code = error.code or 0
        return code, out.getvalue(), err.getvalue()

    def say(self, terminal, *argv):
        return self.cmd(terminal, "say", *argv)


class MessagingArgumentsTests(unittest.TestCase):
    def parse(self, command, *argv):
        with patch.object(factory, "cmd_" + command.replace("-", "_")) as handler:
            factory.main([command, *argv])
        handler.assert_called_once()
        return handler.call_args.args[0]

    def test_say_options_before_between_and_after_names_and_message(self):
        names, message = ["lead-dev,reviewer", "pm"], "reviewer"
        options = [(["--replaces", "7"], "replaces", [7]),
                   (["--replaces", "7", "--replaces", "9"], "replaces", [7, 9]),
                   (["--needs-reply"], "needs_reply", True),
                   (["--reply-to", "4"], "reply_to", [4]),
                   (["--review-branch", "peter/topic"], "review_branch", "peter/topic"),
                   (["--review-commit", "b" * 40], "review_commit", "b" * 40),
                   (["--no-wake"], "no_wake", True)]
        for flags, attribute, value in options:
            for argv in ([*flags, *names, message], [*names, *flags, message], [*names, message, *flags]):
                with self.subTest(argv=argv):
                    args = self.parse("say", *argv)
                    self.assertEqual((args.cmd, args.to, args.message), ("say", names, message))
                    self.assertEqual(getattr(args, attribute), value)
        args = self.parse("say", "--replaces", "7", "lead-dev", "--replaces", "9", "correction",
                          "--replaces", "10")
        self.assertEqual(args.replaces, [7, 9, 10])

    def test_say_file_leaves_all_positionals_as_names_and_preserves_abbreviations(self):
        args = self.parse("say", "lead-dev,", "--f", "/tmp/my draft.md", "reviewer", "--needs-repl")
        self.assertEqual((args.to, args.file, args.message), (["lead-dev,", "reviewer"], "/tmp/my draft.md", None))
        self.assertTrue(args.needs_reply)
        args = self.parse("say", "lead-dev", "--reply-t", "4", "word")
        self.assertEqual(args.reply_to, [4])

    def test_say_double_dash_keeps_a_flag_like_message_literal(self):
        args = self.parse("say", "lead-dev", "--needs-reply", "--", "--no-wake")
        self.assertEqual((args.to, args.message), (["lead-dev"], "--no-wake"))
        self.assertFalse(args.no_wake)
        self.assertTrue(args.needs_reply)
        for flags in ([], ["--replaces", "7"]):
            with self.subTest(flags=flags):
                args = self.parse("say", *flags, "--", "lead-dev", "reviewer", "--no-wake")
                self.assertEqual((args.to, args.message), (["lead-dev", "reviewer"], "--no-wake"))
                self.assertFalse(args.no_wake)
                self.assertEqual(args.replaces, [7] if flags else None)

    def test_attached_option_value_double_dash_does_not_end_options(self):
        say = self.parse("say", "lead-dev", "--file=--", "reviewer", "--needs-reply")
        self.assertEqual((say.to, say.file, say.message), (["lead-dev", "reviewer"], "--", None))
        self.assertTrue(say.needs_reply)
        cancel = self.parse("cancel", "--file=--", "--", "lead-dev", "--file")
        self.assertEqual((cancel.name, cancel.file, cancel.reason), ("lead-dev", "--", "--file"))

    def test_drop_and_release_do_not_split_their_lists_at_options(self):
        root = "/tmp/team root"
        drop = self.parse("drop", "7", "--f", "reviewer", "--cw", root, "9")
        self.assertEqual((drop.cmd, drop.ids, drop.for_name, drop.cwd), ("drop", [7, 9], "reviewer", root))
        release = self.parse("release", "--cw", root, "lead-dev", "--drop-q", "reviewer")
        self.assertEqual((release.cmd, release.names, release.drop_queued, release.cwd),
                         ("release", ["lead-dev", "reviewer"], True, root))

    def test_cancel_and_waive_reply_accept_options_between_their_arguments(self):
        cancel = self.parse("cancel", "lead-dev", "--cwd", "/tmp", "stop that")
        self.assertEqual((cancel.name, cancel.reason, cancel.cwd), ("lead-dev", "stop that", "/tmp"))
        for argv in (["--for", "lead-dev", "7"], ["7", "--for", "lead-dev"]):
            waiver = self.parse("waive-reply", *argv)
            self.assertEqual((waiver.id, waiver.for_name), (7, "lead-dev"))

    def test_help_and_usage_errors_name_the_subcommand(self):
        for command, invalid in (("say", ["lead-dev", "--cwd", "/tmp", "message"]),
                                 ("drop", ["--for", "lead-dev", "invalid"]), ("release", ["--drop-queued"]),
                                 ("cancel", ["--file"])):
            for argv, code in ((["--help"], 0), (invalid, 2)):
                with self.subTest(command=command, argv=argv):
                    out, err = io.StringIO(), io.StringIO()
                    with (contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
                          self.assertRaises(SystemExit) as exited):
                        factory.main([command, *argv])
                    self.assertEqual(exited.exception.code, code)
                    output = err.getvalue() if code else out.getvalue()
                    self.assertRegex(output, rf"^usage: .* {command} ")
                    if command == "say" and code:
                        self.assertIn("unrecognized arguments: --cwd", output)


@fake_only
@unittest.skipUnless(GIT, "requires git")
class ReviewRequestTests(TeamCase):
    branch = "peter/topic"

    def setUp(self):
        super().setUp()
        self.git("init", "-q", "-b", "main")
        self.base = self.commit("initial")
        self.git("branch", self.branch)
        self.operator, _ = self.terminal("operator", kind="operator")
        self.reviewer, _ = self.terminal("reviewer", status="blocked")
        self.briefed("reviewer", self.reviewer)
        self.beat = (1, factory.VERSION, "keeper", 0.0)
        self.enterContext(patch.object(factory, "read_beat", lambda state: self.beat))
        self.enterContext(patch.object(factory, "ensure_keeper", return_value="keeper"))
        self.enterContext(patch.object(factory, "SAY_WAIT", 0))

    def git(self, *args):
        env = {**self.env.env, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        return subprocess.run([GIT, "-C", str(self.root), *args], check=True, capture_output=True,
                              text=True, env=env).stdout.strip()

    def commit(self, message):
        self.git("-c", "user.name=QA", "-c", "user.email=qa@example.invalid", "-c", "commit.gpgsign=false",
                 "commit", "-q", "-m", message, "--allow-empty")
        return self.git("rev-parse", "HEAD")

    def review_flags(self, commit=None):
        return ["--review-branch", self.branch, "--review-commit", commit or self.base]

    def submit(self, *argv):
        code, out, err = self.say(self.operator, *argv)
        self.assertEqual(code, 0, out + err)
        return int(out.splitlines()[0].split()[-1])

    def deliver(self):
        self.keeper.tick()
        self.run_jobs()
        self.keeper.tick()

    def test_queued_requests_recheck_for_each_recipient_and_keep_the_body(self):
        lead, _ = self.terminal("lead-dev", status="blocked")
        self.briefed("lead-dev", lead)
        body = "Review the original change."
        ident = self.submit("reviewer,lead-dev", *self.review_flags(self.base.upper()), body)
        self.deliver()
        self.assertEqual(self.outcome(ident, "reviewer")["why"], "blocked")

        tip = self.commit("new branch tip")
        self.git("update-ref", f"refs/heads/{self.branch}", tip)
        self.fake.set_status(self.reviewer, "idle")
        self.deliver()
        wire, = self.inputs(self.reviewer, None)
        self.assertIn(f"Review warning: local branch {self.branch} now points to {tip} (requested {self.base}).", wire)
        self.assertTrue(wire.endswith(body + "\n"))
        self.assertEqual(self.outcome(ident, "reviewer")["o"], "delivered")

        self.git("update-ref", f"refs/heads/{self.branch}", self.base)
        self.fake.set_status(lead, "idle")
        self.deliver()
        wire, = self.inputs(lead, None)
        self.assertNotIn("Review warning", wire)
        self.assertEqual(self.outcome(ident, "lead-dev")["o"], "delivered")
        msg = next(rec for rec in self.log.read()[0] if rec["t"] == "msg" and rec["id"] == ident)
        self.assertEqual((msg["text"], msg["review_branch"], msg["review_commit"]), (body, self.branch, self.base))

    def test_file_request_stays_current_after_squash_and_missing_branch_ignores_tag(self):
        self.git("switch", self.branch)
        (self.root / "change.txt").write_text("ticket work\n")
        self.git("add", "change.txt")
        tip = self.commit("ticket commit")
        self.git("switch", "main")
        self.git("merge", "--squash", self.branch)
        self.assertNotEqual(self.commit("squash ticket"), tip)
        self.git("tag", self.branch, tip)

        draft = self.root / "review.md"
        draft.write_text("Check the ticket commit.\n")
        first = self.submit("reviewer", "--file", str(draft), *self.review_flags(tip))
        self.fake.set_status(self.reviewer, "idle")
        self.deliver()
        wire, = self.inputs(self.reviewer, None)
        self.assertNotIn("Review warning", wire)
        self.assertEqual(self.outcome(first, "reviewer")["o"], "delivered")

        self.git("branch", "-D", self.branch)
        second = self.submit("reviewer", "--file", str(draft), *self.review_flags(tip))
        self.deliver()
        wire = self.inputs(self.reviewer, None)[-1]
        self.assertIn(f"Review warning: couldn't check local branch {self.branch} against {tip}.", wire)
        self.assertEqual(self.outcome(second, "reviewer")["o"], "delivered")
        self.assertTrue(wire.endswith(draft.read_text()))

    def test_invalid_request_flags_and_old_keeper_leave_the_draft_and_log_unchanged(self):
        sender, _ = self.terminal("lead-dev")
        draft = self.state_dir / "messages" / "lead-dev" / "review-request-1.md"
        draft.parent.mkdir(parents=True)
        draft.write_text("Review this.\n")
        before = self.log.path.read_bytes()
        invalid = [
            (["--review-branch", self.branch], "given together"),
            (["--review-commit", self.base], "given together"),
            ([*self.review_flags(), "--review-branch="], "short local branch name"),
            ([*self.review_flags(), "--review-branch=refs/heads/main"], "short local branch name"),
            ([*self.review_flags(), "--review-branch=-main"], "short local branch name"),
            ([*self.review_flags(), "--review-branch", "bad\nbranch"], "short local branch name"),
            (self.review_flags("abc"), "full commit ID"),
            ([*self.review_flags(), "--no-wake"], "--no-wake cannot be combined"),
        ]
        for flags, message in invalid:
            with self.subTest(flags=flags):
                code, out, err = self.say(sender, "reviewer", "--file", str(draft), *flags)
                self.assertEqual((code, out), (2, ""), err)
                self.assertIn(message, err)
        self.beat = (1, "older", "keeper", 0.0)
        code, out, err = self.say(sender, "reviewer", "--file", str(draft), *self.review_flags())
        self.assertEqual((code, out), (2, ""), err)
        self.assertIn("the keeper still runs Factory older", err)
        self.assertEqual(draft.read_text(), "Review this.\n")
        self.assertEqual(self.log.path.read_bytes(), before)

    def test_plain_message_containing_a_commit_never_checks_git(self):
        body = f"Review {self.branch} at {self.base}"
        ident = self.submit("reviewer", body)
        self.fake.set_status(self.reviewer, "idle")
        with patch.object(factory, "_review_head") as head:
            self.deliver()
        head.assert_not_called()
        self.assertEqual(self.inputs(self.reviewer, None), self.wires(ident, recipient="reviewer"))
        msg = self.log.read_box()[1].msgs[ident]
        self.assertFalse({"review_branch", "review_commit"} & msg.keys())

    def test_lookup_ignores_conflicting_git_environment_and_disables_lazy_fetch(self):
        other = self.enterContext(Env(git=True))
        other_git = other.repo / ".git"
        override = {"GIT_DIR": str(other_git), "GIT_COMMON_DIR": str(other_git), "GIT_NO_LAZY_FETCH": "0"}
        with patch.dict(os.environ, override), patch.object(subprocess, "run", wraps=subprocess.run) as run:
            self.assertEqual(factory._review_head(self.root, "main", 1), self.base)
        child_env = run.call_args.kwargs["env"]
        self.assertEqual({k: v for k, v in child_env.items() if k.startswith("GIT_")}, {"GIT_NO_LAZY_FETCH": "1"})

    def test_git_lookup_failures_and_non_oid_output_are_unavailable(self):
        for error in (FileNotFoundError("git"), subprocess.TimeoutExpired("git", 1)):
            with self.subTest(error=error), patch.object(subprocess, "run", side_effect=error):
                self.assertIsNone(factory._review_head(self.root, self.branch, 1))
        for output in (b"fake output", b"\xff", b"a" * 40 + b"\n" + b"b" * 40 + b"\n"):
            with self.subTest(output=output), patch.object(subprocess, "run", return_value=types.SimpleNamespace(stdout=output)):
                self.assertIsNone(factory._review_head(self.root, self.branch, 1))

    def test_shared_lookup_deadline_and_cached_warning_fit_the_batch_with_update(self):
        self.fake.set_status(self.operator, "idle", app="codex")
        self.fake.set_status(self.reviewer, "idle")
        update = self.add("operator", "untouched deferred body", no_wake=True)
        first = self.add("operator", "review this", review_branch=self.branch, review_commit=self.base)
        second = self.add("operator", "also this", review_branch=self.branch, review_commit=self.base)
        third = self.add("operator", "next branch", review_branch="other", review_commit=self.base)
        box = self.log.read_box()[1]
        messages = [box.msgs[ident] for ident in (first, second, third)]
        tip = "a" * 64
        warnings = {
            self.branch: [f"Review warning: local branch {self.branch} now points to {tip} (requested {self.base})."],
            "other": [f"Review warning: couldn't check local branch other against {self.base}."],
        }
        expected = "\n".join([factory.pane_message(box.msgs[update], "operator"),
                              *(factory.pane_message(msg, "operator", warnings[msg["review_branch"]]) for msg in messages)])
        original = subprocess.run

        def git_lookup(argv, **kwargs):
            if argv[:1] != ["git"]:
                return original(argv, **kwargs)
            self.assertEqual(kwargs["timeout"], 1)
            self.clock.sleep(1)
            return types.SimpleNamespace(stdout=(tip + "\n").encode("ascii"))

        with (patch.object(subprocess, "run", side_effect=git_lookup) as run,
              patch.object(factory, "BATCH_BYTES", len(expected.encode("utf-8")))):
            self.deliver()
        git_calls = [c for c in run.call_args_list if c.args[0][:1] == ["git"]]
        self.assertEqual(len(git_calls), 1)
        self.assertEqual(self.inputs(self.operator, None), [expected])
        for ident in (update, first, second, third):
            self.assertEqual(self.outcome(ident, "operator")["o"], "delivered")


@fake_only
class ReplyIntentTests(TeamCase):
    def setUp(self):
        super().setUp()
        self.operator, _ = self.terminal("operator", kind="operator")
        self.lead, _ = self.terminal("lead-dev")
        self.reviewer, _ = self.terminal("reviewer")
        self.briefed("lead-dev", self.lead)
        self.briefed("reviewer", self.reviewer)
        self.original_ensure_keeper = factory.ensure_keeper
        self.beat = (1, factory.VERSION, "keeper", 0.0)
        self.enterContext(patch.object(factory, "read_beat", lambda state: self.beat))
        self.enterContext(patch.object(factory, "ensure_keeper", side_effect=self.serve))
        self.enterContext(patch.object(factory, "SAY_WAIT", 0))

    def serve(self, *args, **kwargs):
        self.keeper.tick()
        self.run_jobs()
        self.keeper.tick()
        return "keeper"

    def send(self, caller, *argv):
        code, out, err = self.say(caller, *argv)
        self.assertEqual(code, 0, out + err)
        return int(out.splitlines()[0].split()[-1]), out

    def draft(self, body):
        path = self.root / "response.md"
        path.write_text(body)
        return str(path)

    def test_reply_tracks_each_recipient_and_keeps_answer_transport_visible(self):
        question, _ = self.send(self.operator, "lead-dev", "reviewer", "please reply", "--needs-reply")
        self.fake.set_status(self.operator, "working", app="codex")
        answer, _ = self.send(self.lead, "operator", "--file", self.draft("answered"), "--reply-to", str(question))
        self.send(self.reviewer, "operator", "--file", self.draft("still working"))
        self.assertEqual(self.outcome(answer, "operator")["o"], "queued")
        status = self.cmd(self.operator, "status")[1]
        self.assertIn(f"lead-dev answered #{question} in #{answer}. To operator: queued", status)
        self.assertIn(f"reviewer has not sent a linked reply to #{question}", status)
        self.assertNotIn("lead-dev has not sent a linked reply", status)

        box = self.log.read_box()[1]
        note = factory.quiet_text(factory.team_view(self.hc, self.team), box, self.cfg, self.clock.time(), 120)
        self.assertIn("As of ", note)
        self.assertIn(f"reviewer has not sent a linked reply to #{question}", note)
        self.assertIn("Before chasing anyone, check ", note)

        code, _, err = self.cmd(self.reviewer, "waive-reply", str(question))
        self.assertEqual(code, 2, err)
        code, out, err = self.cmd(self.operator, "waive-reply", str(question), "--for", "reviewer")
        self.assertEqual(code, 0, err)
        self.assertIn(f"Reply no longer requested from reviewer for #{question}", out)
        self.assertEqual(factory.read_team(self.state_dir)["reply_waived"], {"reviewer": [question]})
        self.assertNotIn("reviewer has not sent a linked reply", self.cmd(self.operator, "status")[1])
        self.assertIn("Reply no longer requested", self.cmd(self.reviewer, "inbox")[1])

    def test_invalid_reply_link_stores_nothing(self):
        question, _ = self.send(self.operator, "reviewer", "my question", "--needs-reply")
        before = self.log.path.read_bytes()
        file = self.draft("not addressed to me")
        code, out, err = self.say(self.lead, "operator", "--file", file, "--reply-to", str(question))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("was not addressed to you", err)
        code, out, err = self.say(self.reviewer, "lead-dev", "--file", file, "--reply-to", str(question))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("include operator", err)
        self.assertEqual(self.log.path.read_bytes(), before)

    def test_reply_status_shows_a_queued_correction_to_a_delivered_answer(self):
        question, _ = self.send(self.operator, "reviewer", "please reply", "--needs-reply")
        instruction = f"--reply-to {question} --file"
        self.assertIn(instruction, self.cmd(self.reviewer, "inbox")[1])
        answer, _ = self.send(self.reviewer, "operator", "--file", self.draft("answer"), "--reply-to", str(question))
        self.assertEqual(self.outcome(answer, "operator")["o"], "delivered")
        answered = self.cmd(self.reviewer, "inbox")[1]
        self.assertIn(f"reviewer answered #{question} in #{answer}. To operator: delivered", answered)
        self.assertNotIn(instruction, answered)
        self.fake.set_status(self.operator, "working", app="codex")
        correction, _ = self.send(self.reviewer, "operator", "--file", self.draft("correction"),
                                  "--replaces", str(answer))
        for argv in (("status",), ("inbox", "--for", "reviewer")):
            code, out, err = self.cmd(self.operator, *argv)
            self.assertEqual(code, 0, err)
            self.assertIn(f"reviewer answered #{question} in #{correction}. To operator: queued", out)
            self.assertNotIn(f"reviewer answered #{question} in #{answer}", out)
            self.assertNotIn(instruction, out)

    def test_inbox_preserves_closed_requests_without_an_instruction_to_reply(self):
        replaced, _ = self.send(self.operator, "reviewer", "lead-dev", "shared question", "--needs-reply")
        self.send(self.operator, "reviewer", "correction with no question", "--replaces", str(replaced))
        self.fake.set_status(self.reviewer, "working", app="codex")
        dropped, _ = self.send(self.operator, "reviewer", "question to drop", "--needs-reply")
        self.assertEqual(self.cmd(self.operator, "drop", str(dropped))[0], 0)

        code, out, err = self.cmd(self.reviewer, "inbox")
        self.assertEqual(code, 0, err)
        for question in (replaced, dropped):
            self.assertIn(f"Reply no longer requested from reviewer for #{question}", out)
            self.assertNotIn(f"--reply-to {question} --file", out)
        self.assertIn("shared question", out)
        self.assertIn("question to drop", out)
        self.assertIn("Outcome: dropped (dropped by @operator)", out)
        self.assertIn(f"--reply-to {replaced} --file", self.cmd(self.lead, "inbox")[1])

    def test_answer_can_link_unflagged_say_and_ask_a_new_question(self):
        question, _ = self.send(self.operator, "lead-dev", "question", "--needs-reply")
        context, _ = self.send(self.operator, "lead-dev", "unflagged context")
        answer, _ = self.send(self.lead, "operator", "--file", self.draft("answer and follow-up"),
                              "--reply-to", str(question), "--reply-to", str(context), "--needs-reply")
        box = self.log.read_box()[1]
        self.assertEqual(box.msgs[answer]["reply_to"], [question, context])
        self.assertEqual(box.replies, {(question, "lead-dev"): answer})
        status = self.cmd(self.operator, "status")[1]
        self.assertNotIn(f"lead-dev has not sent a linked reply to #{question}", status)
        self.assertIn(f"operator has not sent a linked reply to #{answer} (from lead-dev)", status)

    def test_deferred_update_defers_outcome_wait_and_refuses_an_old_keeper(self):
        old = self.beat
        self.beat = (1, "old-version", "keeper", 0.0)
        before = self.log.path.read_bytes()
        draft = self.draft("update")
        code, out, err = self.say(self.lead, "operator", "--no-wake", "--file", draft)
        self.assertEqual((code, out), (2, ""))
        self.assertIn("old-version", err)
        self.assertEqual(self.log.path.read_bytes(), before)
        self.beat = old
        with patch.object(factory, "wait_outcomes", wraps=factory.wait_outcomes) as wait:
            update, out = self.send(self.lead, "operator", "--no-wake", "--file", draft)
        wait.assert_not_called()
        self.assertIn("@operator: stored as an update; it is typed with the next ordinary message if it fits", out)
        self.assertEqual(self.log.read_box()[1].msgs[update]["text"], "update")
        self.serve()
        self.assertEqual(self.inputs(self.operator, None), [])

    def test_no_wake_to_a_member_is_delivered_as_an_ordinary_message(self):
        self.fake.set_status(self.reviewer, "idle", app="codex")
        first, out = self.send(self.operator, "reviewer", "first update", "--no-wake")
        self.assertEqual(self.inputs(self.reviewer, None), self.wires(first, recipient="reviewer"))
        self.assertIn(f"--no-wake only defers the operator's copy: @reviewer gets message {first}", out)
        self.assertIn("@reviewer: delivered", out)
        self.fake.set_status(self.reviewer, "working", app="codex")
        second, out = self.send(self.operator, "reviewer", "second update", "--no-wake")
        self.assertIn("@reviewer: queued (busy): Factory will deliver it when @reviewer's turn ends.", out)
        self.assertNotIn("no_wake", self.log.read_box()[1].msgs[second])
        self.fake.set_status(self.reviewer, "idle", app="codex")
        self.serve()
        self.assertEqual(self.inputs(self.reviewer, None), self.wires(first, second, recipient="reviewer"))

    def test_no_wake_to_operator_and_member_defers_only_the_operator_copy(self):
        view = factory.team_view(self.hc, self.team)
        before = self.log.read_box()[1].deliveries
        quiet = {"meta": {"turns": {self.lead: 0, self.reviewer: 0}, "deliveries": before}}
        with patch.object(factory, "wait_outcomes", wraps=factory.wait_outcomes) as wait:
            ident, out = self.send(self.lead, "reviewer,operator", "--no-wake", "--file", self.draft("shared text"))
        self.assertEqual(wait.call_args.args[2], ["reviewer"])
        self.assertEqual(out.count("--no-wake only defers"), 1)
        self.assertIn("@operator: stored as an update", out)
        self.assertIn("@reviewer: delivered", out)
        self.assertEqual(self.inputs(self.operator, None), [])
        self.assertEqual(self.inputs(self.reviewer, None), self.wires(ident, recipient="reviewer"))
        box = self.log.read_box()[1]
        self.assertEqual(box.outcome(ident, "operator")["o"], "queued")
        self.assertEqual(box.deliveries, before + 1)
        self.assertTrue(factory.rearmed(quiet, view, box, self.cfg))
        for command in ("status", "inbox"):
            notice = self.cmd(self.operator, command)[1]
            self.assertIn(f"1 update waiting for operator (#{ident}, oldest", notice)
            self.assertIn(CMD("inbox", "--for", "operator", "--id", ident), notice)
        self.assertIn("Outcome: queued (update: typed with the next ordinary message)",
                      self.cmd(self.operator, "inbox")[1])
        self.assertNotIn("update waiting for", self.cmd(self.reviewer, "inbox")[1])

    def test_no_wake_text_over_the_budget_is_ordinary_for_the_operator(self):
        view = factory.team_view(self.hc, self.team)
        before = self.log.read_box()[1].deliveries
        quiet = {"meta": {"turns": {self.lead: 0, self.reviewer: 0}, "deliveries": before}}
        body = "é" * 4096 + "!"
        ident, out = self.send(self.lead, "operator", "--file", self.draft(body), "--no-wake")
        self.assertIn("--no-wake only defers a text of at most 8192 bytes", out)
        self.assertIn("@operator: delivered", out)
        self.assertEqual(self.inputs(self.operator, None), self.wires(ident, recipient="operator"))
        box = self.log.read_box()[1]
        self.assertNotIn("no_wake", box.msgs[ident])
        self.assertEqual(box.outcome(ident, "operator")["started"], True)
        self.assertEqual(box.deliveries, before + 1)
        self.assertTrue(factory.rearmed(quiet, view, box, self.cfg))

    def test_new_hold_waives_only_requests_that_reached_or_may_reach_this_member(self):
        delivered, _ = self.send(self.operator, "lead-dev", "reviewer", "first question", "--needs-reply")
        claimed = self.log.add("operator", ["lead-dev"], "claimed question", needs_reply=True)[0]
        queued = self.log.add("operator", ["lead-dev"], "still waiting", needs_reply=True)[0]
        box = self.log.read_box()[1]
        self.log.out(box, claimed, "lead-dev", "sending", term=self.lead)
        closed = []
        with patch.object(factory, "_write_team_file", wraps=factory._write_team_file) as write:
            factory.set_held(self.state_dir, ["lead-dev"], True, closed=closed)
        write.assert_called_once()
        self.assertEqual(closed, [(delivered, "lead-dev"), (claimed, "lead-dev")])
        self.assertEqual(factory.read_team(self.state_dir)["reply_waived"], {"lead-dev": [delivered, claimed]})
        self.log.out(box, claimed, "lead-dev", "delivered", term=self.lead, started=True, turn=3)
        self.assertEqual(self.outcome(queued)["o"], "queued")
        self.assertIn(f"reviewer has not sent a linked reply to #{delivered}", self.cmd(self.operator, "status")[1])
        again = []
        factory.set_held(self.state_dir, ["lead-dev"], True, closed=again)
        self.assertEqual(again, [])
        factory.set_held(self.state_dir, ["lead-dev"], False)
        self.serve()
        self.assertIn(f"lead-dev has not sent a linked reply to #{queued}", self.cmd(self.operator, "status")[1])

    def test_omp_unstarted_notices_include_every_full_envelope(self):
        self.fake.set_status(self.operator, "idle", app="omp")
        self.fake.set_status(self.lead, "idle", app="omp")
        stamped = {}
        for name, sender, term in (("lead-dev", "operator", self.lead), ("operator", "lead-dev", self.operator)):
            copies = ["operator", "lead-dev"] if name == "lead-dev" else ["operator"]
            update = self.log.add("pm", copies, "full update body", no_wake=True)[0]
            wake = self.log.add(sender, [name], "ordinary body in composer")[0]
            box = self.log.read_box()[1]
            self.log.claim_many(box, name, [box.msgs[update], box.msgs[wake]], term)
            for ident in (update, wake):
                self.log.out(box, ident, name, "delivered", term=term, started=False, turn=self.hc.get(term)["turn"])
            stamped[name] = update, wake
        self.keeper.box = self.log.read_box()[1]
        self.keeper.cfg = self.cfg
        view = factory.team_view(self.hc, self.team)
        self.keeper._unstarted_notes(view)
        self.clock.now += factory.UNSTARTED_GRACE + 1
        self.keeper._unstarted_notes(view)
        notes = [m["meta"]["id"] for m in self.log.read_box()[1].msgs.values()
                 if (m.get("meta") or {}).get("what") == "unstarted"]
        self.assertEqual(notes, list(stamped["lead-dev"]))
        lines = factory.operator_unstarted(self.hc.get(self.operator), self.keeper.box, self.cfg)
        self.assertEqual(len(lines), 2)
        for ident, line in zip(stamped["operator"], lines):
            self.assertIn(f"unstarted message #{ident}", line)
            self.assertIn(CMD("inbox", "--for", "operator", "--id", ident), line)

    def test_waiver_between_selection_and_claim_changes_only_that_copys_lead(self):
        question = self.log.add("operator", ["lead-dev", "reviewer"], "Keep this authored body.", needs_reply=True)[0]
        claim = self.keeper.log.claim_many

        def waive_before_claim(box, name, *args, **kwargs):
            if name == "lead-dev":
                self.assertEqual(self.cmd(self.operator, "waive-reply", str(question), "--for", name)[0], 0)
            return claim(box, name, *args, **kwargs)

        with patch.object(self.keeper.log, "claim_many", side_effect=waive_before_claim):
            self.keeper.tick()
        self.assertEqual(self.outcome(question)["o"], "queued")
        self.run_jobs()
        self.serve()
        for name, term in (("lead-dev", self.lead), ("reviewer", self.reviewer)):
            wire, = self.inputs(term, None)
            inbox = self.cmd(term, "inbox")[1]
            self.assertIn("Keep this authored body.", wire)
            self.assertEqual("Reply requested by operator" in wire, name == "reviewer")
            self.assertEqual("Reply requested by operator" in inbox, name == "reviewer")

    def test_stopped_team_rejects_deferred_update_until_its_old_keeper_leaves(self):
        factory.update_team(self.state_dir, up=False)
        old, _ = self.terminal("keeper", kind="keeper")
        self.beat = (1, "old-version", old, 0.0)
        draft = self.draft("routine update")
        before = self.log.path.read_bytes()
        runs = self.fake.calls("terminal.run")
        with patch.object(factory, "ensure_keeper", self.original_ensure_keeper):
            code, out, err = self.say(self.lead, "operator", "--file", draft, "--no-wake")
            self.assertEqual((code, out), (2, ""))
            self.assertIn("old-version", err)
            self.assertEqual(self.log.path.read_bytes(), before)
            self.fake.finish(old)
            ident, _ = self.send(self.lead, "operator", "--file", draft, "--no-wake")
        self.assertEqual(self.outcome(ident, "operator")["o"], "queued")
        self.assertEqual(self.fake.calls("terminal.run"), runs)

    def test_down_counts_keeper_and_sweep_drops_once_and_keeps_held_copies(self):
        earlier = self.add("lead-dev", "already dropped by an earlier stop")
        self.log.drop_queued(self.log.read_box()[1], ["lead-dev"], ids={earlier})
        first = self.add("lead-dev", "dropped by the keeper")
        held = self.add("reviewer", "keep this queued")
        factory.set_held(self.state_dir, ["reviewer"], True)
        mark = factory.mark_stopped
        late = []

        def mark_then_tick(state, terms, box):
            mark(state, terms, box)
            if self.lead in terms:
                self.serve()
                self.assertEqual(self.outcome(first)["why"], "stopped by down")
                late.append(self.add("lead-dev", "queued before the sweep"))

        with patch.object(factory, "mark_stopped", side_effect=mark_then_tick):
            code, out, err = self.cmd(self.operator, "down", "lead-dev", "reviewer")
        self.assertEqual(code, 0, out + err)
        self.assertIn("stopped @lead-dev (was idle); 2 queued messages dropped", out)
        self.assertIn("stopped @reviewer (was idle); 1 queued messages held", out)
        (last,) = late
        for ident in (earlier, first, last):
            self.assertEqual((self.outcome(ident)["o"], self.outcome(ident)["why"]), ("dropped", "stopped by down"))
        self.assertEqual(self.outcome(held, "reviewer")["o"], "queued")


@fake_only
class ReplaceTests(TeamCase):
    """say --replaces and what the keeper does with a replaced copy (#243, qa1_b_replace_cancel.md §3, §7 step 2)."""

    def setUp(self):
        super().setUp()
        self.operator, _ = self.terminal("operator", kind="operator")
        self.fake.set_status(self.operator, "idle", app="claude-code")
        self.beat = (1, factory.VERSION, "keeper", 0.0)       # the serving keeper runs this script (§3.6)
        self.enterContext(patch.object(factory, "read_beat", lambda state: self.beat))

    def deliver(self):
        for _ in range(2):
            self.keeper.tick()
            self.run_jobs()
        self.keeper.tick()

    def member(self, name="lead-dev", *, app="claude-code", status="idle"):
        term, _ = self.terminal(name)
        self.briefed(name, term)
        self.fake.set_status(term, status, app=app)
        return term

    def send(self, *argv, caller=None):
        """say from the operator's pane (or caller's), with the keeper delivering while say waits."""
        def ensure(*args, **kwargs):
            self.deliver()
            return "keeper"

        with patch.object(factory, "ensure_keeper", side_effect=ensure):
            return self.say(caller or self.operator, *argv)

    def ident(self, out):
        return int(re.match(r"message (\d+)\n", out).group(1))

    def wire(self, ident, recipient="lead-dev", lead=()):
        msg = self.log.read_box()[1].msgs[ident]
        text = next(m["text"] for m in self.log.read()[0] if m["t"] == "msg" and m["id"] == ident)
        return factory.pane_message({**msg, "text": text}, recipient, list(lead))

    def replaced_wire(self, ident, old):
        lookup = CMD("inbox", "--for", "lead-dev", "--id", old)
        return self.wire(ident, lead=[f"Replaced before reaching you: #{old}. Read them with {lookup}."])

    def test_replace_waiting_copy_never_delivered(self):
        term = self.member(app="codex", status="working")
        status, out, err = self.send("lead-dev", "review a032df1")
        old = self.ident(out)
        self.assertEqual(self.outcome(old), {**self.outcome(old), "o": "queued", "why": "busy"})
        status, out, err = self.send("lead-dev", "--replaces", str(old), "a032df1 merged; review 7dd05b1 instead")
        new = self.ident(out)
        self.assertEqual(status, 0, err)
        self.assertIn(f"message {old} for @lead-dev: was still waiting; it will not be delivered", out)
        self.fake.set_status(term, "idle", app="codex")
        self.deliver()
        self.assertEqual(self.inputs(term, None), [self.replaced_wire(new, old)])
        self.assertEqual(self.outcome(old), {**self.outcome(old), "o": "dropped", "why": f"replaced by message {new}"})
        self.assertEqual(self.outcome(new)["o"], "delivered")

    def test_never_arrived_follows_two_independent_chains_in_one_batch(self):
        term = self.member(app="codex", status="working")
        a = self.add("lead-dev", "initial decision")
        b = self.add("lead-dev", "initial recommendation")
        c = self.add("lead-dev", "second decision", replaces=[a])
        d = self.add("lead-dev", "second recommendation", replaces=[b])
        first = self.add("lead-dev", "final decision", replaces=[c])
        e = self.add("lead-dev", "third recommendation", replaces=[d])
        second = self.add("lead-dev", "final recommendation", replaces=[e])
        self.fake.set_status(term, "idle", app="codex")
        self.deliver()
        wire, = self.inputs(term, None)
        for end, chain in ((first, (a, c)), (second, (b, d, e))):
            ids = ",".join(map(str, chain))
            lookup = CMD("inbox", "--for", "lead-dev", "--id", ids)
            names = ", ".join(f"#{ident}" for ident in chain)
            self.assertIn(self.wire(end, lead=[f"Replaced before reaching you: {names}. Read them with {lookup}."]), wire)
        code, out, err = self.cmd(term, "inbox", "--id", f"{a},{d}")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("initial decision", out)
        self.assertIn("second recommendation", out)
        self.assertNotIn("final recommendation", out)

    def test_replacement_leads_preserve_received_copies_and_skip_unrelated_drops(self):
        term = self.member()
        received = self.add("lead-dev", "received")
        uncertain = self.add("lead-dev", "uncertain")
        dropped = self.add("lead-dev", "dropped by operator")
        replaced = self.add("lead-dev", "replaced")
        foreign = self.add("reviewer", "never addressed to lead-dev")
        box = self.log.read_box()[1]
        for ident in (received, uncertain):
            self.log.out(box, ident, "lead-dev", "sending", term=term)
        self.log.out(box, received, "lead-dev", "delivered", term=term, started=True, turn=2)
        self.log.out(box, uncertain, "lead-dev", "unconfirmed", term=term, why="reply lost")
        self.log.out(box, dropped, "lead-dev", "dropped", why="dropped by operator")
        final = self.add("lead-dev", "final", replaces=[received, uncertain, dropped, replaced, foreign])
        self.log.out(box, replaced, "lead-dev", "dropped", why=f"replaced by message {final}")
        self.log.out(box, foreign, "reviewer", "dropped", why=f"replaced by message {final}")
        self.assertEqual(factory.replace_lead(box.msgs[final], "lead-dev", box),
                         [f"This replaces messages {received} and {uncertain}.",
                          f"Replaced before reaching you: #{replaced}. Read them with "
                          f"{CMD('inbox', '--for', 'lead-dev', '--id', replaced)}."])

    def test_more_than_ten_replaced_copies_are_summarised(self):
        term = self.member(app="codex", status="working")
        ids = [self.add("lead-dev", "old copy")]
        for _ in range(11):
            ids.append(self.add("lead-dev", "next copy", replaces=[ids[-1]]))
        self.fake.set_status(term, "idle", app="codex")
        self.deliver()
        wire, = self.inputs(term, None)
        shown = ids[-11:-1]
        self.assertIn("Replaced before reaching you: " + ", ".join(f"#{ident}" for ident in shown)
                      + " and 1 earlier.", wire)
        self.assertIn(CMD("inbox", "--for", "lead-dev", "--id", ",".join(map(str, shown))), wire)

    def test_replace_delivered_copy_gets_lead_line(self):
        term = self.member()
        old = self.ident(self.send("lead-dev", "use os.CreateTemp")[1])
        self.assertEqual(self.outcome(old)["o"], "delivered")
        status, out, _ = self.send("lead-dev", "aa4f789 already does it; ignore that", "--replaces", str(old))
        new = self.ident(out)
        self.assertIn(f"message {old} for @lead-dev: already delivered; message {new} tells @lead-dev it replaces it",
                      out)
        self.assertEqual(self.inputs(term, None), [self.wire(old), self.wire(new, lead=[f"This replaces message {old}."])])
        header = factory.message_header(self.log.read_box()[1].msgs[new], "lead-dev")
        self.assertTrue(self.inputs(term, None)[1].startswith(header + f"\nThis replaces message {old}.\n"))

    def test_replace_unconfirmed_copy_gets_lead_line_and_no_stopped_claim(self):
        term = self.member()
        old = self.add("lead-dev", "first")
        _, box = self.log.read_box()
        self.log.out(box, old, "lead-dev", "sending", term=term)
        self.log.out(box, old, "lead-dev", "unconfirmed", why="lost reply", term=term)
        status, out, _ = self.send("lead-dev", "second", "--replaces", str(old))
        new = self.ident(out)
        line = f"message {old} for @lead-dev: delivery unconfirmed, it may have arrived; message {new} tells"
        self.assertIn(line, out)
        self.assertNotIn("stopped", out.replace("was not stopped", ""))
        self.assertEqual(self.inputs(term, None), [self.wire(new, lead=[f"This replaces message {old}."])])

    def test_replace_one_of_two_recipients_leaves_the_other(self):
        lead = self.member(app="codex", status="working")
        reviewer = self.member("reviewer", app="codex", status="working")
        old = self.ident(self.send("lead-dev", "reviewer", "review 1e0bb66")[1])
        status, out, _ = self.send("lead-dev", "only lead-dev: rebase first", "--replaces", str(old))
        new = self.ident(out)
        self.assertIn(f"message {old} for @reviewer: unchanged (queued (busy)); @reviewer does not get message {new}",
                      out)
        self.assertIn(f"message {old} for @lead-dev: was still waiting; it will not be delivered", out)
        for term in (lead, reviewer):
            self.fake.set_status(term, "idle", app="codex")
        self.deliver()
        self.assertEqual(self.inputs(lead, None), [self.replaced_wire(new, old)])
        self.assertEqual(self.inputs(reviewer, None), [self.wire(old, "reviewer")])
        self.assertEqual(self.outcome(old, "reviewer")["o"], "delivered")

    def test_replace_in_flight_then_refused_is_dropped_not_requeued(self):
        term = self.member(app="codex")
        old = self.add("lead-dev", "first")
        self.keeper.tick()
        self.assertEqual(self.outcome(old)["o"], "sending")
        jobs, self.jobs[:] = list(self.jobs), []
        with patch.object(factory, "ensure_keeper", return_value="keeper"), \
                patch.object(factory, "wait_outcomes", lambda log, ident, names, offset, timeout=0:
                             {n: {"o": "queued", "why": "busy"} for n in names}):
            status, out, _ = self.say(self.operator, "lead-dev", "second", "--replaces", str(old))
        new = self.ident(out)
        self.assertIn(f"message {old} for @lead-dev: is being delivered and was not stopped; if it arrives, message"
                      f" {new} says it replaces it", out)
        self.fake.set_status(term, "working", app="codex")
        for job in jobs:
            job()                                                   # hc refuses the idle guard: nothing typed
        self.keeper.tick()                                          # settled back to queued, then swept
        history = [(r["o"], r.get("why")) for r in self.log.read()[0]
                   if r["t"] == "out" and r["id"] == old and r["to"] == "lead-dev"]
        self.assertEqual(history, [("sending", None), ("queued", "busy"), ("dropped", f"replaced by message {new}")])
        self.fake.set_status(term, "idle", app="codex")
        self.deliver()
        self.assertEqual(self.inputs(term, None), [self.replaced_wire(new, old)])

    def test_replace_several_numbers_one_lead_line(self):
        term = self.member()
        first = self.ident(self.send("lead-dev", "one")[1])
        second = self.ident(self.send("lead-dev", "two")[1])
        new = self.ident(self.send("lead-dev", "both wrong", "--replaces", str(second), "--replaces", str(first),
                                   "--replaces", str(first))[1])
        self.assertEqual(self.log.read_box()[1].msgs[new]["replaces"], [second, first])
        self.assertEqual(self.inputs(term, None)[-1],
                         self.wire(new, lead=[f"This replaces messages {first} and {second}."]))
        box = factory.Box(self.log.path)
        box.msgs = {n: {"id": n, "kind": "say", "to": ["x"]} for n in (211, 219, 220)}
        box.outcomes = {(n, "x"): {"o": "delivered"} for n in (211, 219, 220)}
        msg = {"id": 223, "replaces": [220, 211, 219]}
        self.assertEqual(factory.replace_lead(msg, "x", box), ["This replaces messages 211, 219 and 220."])
        self.assertEqual(factory.replace_lead(msg, "y", box), [])

    def test_replace_refusals_store_nothing(self):
        reviewer = self.member("reviewer")
        self.member()
        by_pm = self.add("lead-dev", "from pm")
        to_reviewer = self.log.add("operator", ["reviewer"], "for reviewer only")[0]
        brief = self.log.add("operator", ["lead-dev"], "a brief", kind="brief")[0]
        note = self.log.add("factory", ["operator"], "a note", kind="note", meta={"what": "quiet"})[0]
        draft = self.state_dir / "messages" / "reviewer" / "lead-dev-fix-1.md"
        draft.parent.mkdir(parents=True, exist_ok=True)
        cases = (
            (reviewer, ["lead-dev", "--file", str(draft), "--replaces", str(by_pm)],
             f"message {by_pm} was sent by @pm; only @pm or @operator can replace it"),
            (None, ["lead-dev", "x", "--replaces", str(brief)],
             f"message {brief} is a brief; only a message sent with say can be replaced"),
            (None, ["operator" if False else "lead-dev", "x", "--replaces", str(note)],
             f"message {note} is a Factory note; only a message sent with say can be replaced"),
            (None, ["lead-dev", "x", "--replaces", "999"], "message 999 does not exist"),
            (None, ["lead-dev", "x", "--replaces", "0"], "message 0 does not exist"),
            (None, ["lead-dev", "x", "--replaces", str(to_reviewer)], f"message {to_reviewer} did not go to @lead-dev"),
            (None, ["lead-dev", "x", "--replaces", str(by_pm), "--replaces", "999"], "message 999 does not exist"),
        )
        self.deliver()                                              # settle the queue: only say may write below
        for caller, argv, reason in cases:
            draft.write_text("correction")
            before = self.log.path.read_bytes()
            with self.subTest(reason=reason), patch.object(factory, "ensure_keeper", return_value="keeper"):
                status, out, err = self.say(caller or self.operator, *argv)
                self.assertEqual((status, out), (2, ""), err)
                self.assertEqual(err.strip(), f"nothing sent: {reason}")
                self.assertEqual(self.log.path.read_bytes(), before)

    def test_operator_may_replace_any_say_and_a_sender_its_own(self):
        reviewer = self.member("reviewer")
        self.member()
        by_pm = self.add("lead-dev", "from pm")
        status, out, err = self.send("lead-dev", "operator's correction", "--replaces", str(by_pm))
        self.assertEqual(status, 0, err)
        draft = self.state_dir / "messages" / "reviewer" / "lead-dev-own-1.md"
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text("first")
        own = self.ident(self.send("lead-dev", "--file", str(draft), caller=reviewer)[1])
        draft.write_text("corrected")
        status, out, err = self.send("lead-dev", "--file", str(draft), "--replaces", str(own), caller=reviewer)
        self.assertEqual(status, 0, err)

    def test_replace_judged_on_the_log_under_the_lock(self):
        """A number valid on say's first read but repaired away before the write is refused, and nothing stored."""
        self.member()
        old = self.add("lead-dev", "first")
        read_box = factory.Log.read_box

        def read_then_rewrite(log):
            result = read_box(log)
            log.path.write_bytes(b"")                    # the log is moved aside and restarted under say
            log.check_path.unlink(missing_ok=True)
            return result

        with patch.object(factory.Log, "read_box", read_then_rewrite):
            status, out, err = self.send("lead-dev", "second", "--replaces", str(old))
        self.assertEqual((status, out), (2, ""), err)
        self.assertEqual(err.strip(), f"nothing sent: message {old} does not exist")
        self.assertEqual(self.log.path.read_bytes(), b"")

    def test_replace_refused_while_an_older_keeper_serves(self):
        """§3.6 (architect-2 at abde3ca): an older keeper knows nothing of replaces, so nothing is stored."""
        term = self.member(app="codex", status="working")
        old = self.ident(self.send("lead-dev", "first")[1])
        self.beat = (1, "0123456789ab", "keeper", 0.0)
        before = self.log.path.read_bytes()
        status, out, err = self.send("lead-dev", "second", "--replaces", str(old))
        self.assertEqual((status, out), (2, ""), err)
        self.assertEqual(err.strip(), "nothing sent: the keeper still runs Factory 0123456789ab; it replaces itself"
                                      " within about 30 s; run this command again then")
        self.assertEqual(self.log.path.read_bytes(), before)
        self.fake.set_status(term, "idle", app="codex")
        self.deliver()
        self.assertEqual(self.inputs(term, None), [self.wire(old)])   # nothing was promised, the old copy stands

    def test_replace_accepted_once_the_new_keeper_serves(self):
        term = self.member(app="codex", status="working")
        old = self.ident(self.send("lead-dev", "first")[1])
        self.beat = (1, "0123456789ab", "keeper", 0.0)
        self.assertEqual(self.send("lead-dev", "second", "--replaces", str(old))[0], 2)
        self.beat = (2, factory.VERSION, "keeper", 0.0)             # the keeper replaced itself
        status, out, err = self.send("lead-dev", "second", "--replaces", str(old))
        self.assertEqual(status, 0, err)
        new = self.ident(out)
        self.fake.set_status(term, "idle", app="codex")
        self.deliver()
        self.assertEqual(self.inputs(term, None), [self.replaced_wire(new, old)])

    def test_replace_accepted_on_a_stopped_team(self):
        self.member(app="codex", status="working")
        old = self.add("lead-dev", "first")
        self.beat = None
        with patch.object(factory, "ensure_keeper", return_value=None):
            status, out, err = self.say(self.operator, "lead-dev", "second", "--replaces", str(old))
        self.assertEqual(status, 0, err)
        self.assertIn(f"message {old} for @lead-dev: was still waiting; it will not be delivered", out)

    def test_replace_refused_when_the_keeper_cannot_be_checked(self):
        self.member(app="codex", status="working")
        old = self.add("lead-dev", "first")
        before = self.log.path.read_bytes()
        for failure in (factory.HcDown(False, "socket gone"), factory.Problem("startup failed", "x")):
            with self.subTest(failure=failure), patch.object(factory, "ensure_keeper", side_effect=failure):
                status, out, err = self.say(self.operator, "lead-dev", "second", "--replaces", str(old))
            self.assertEqual((status, out), (2, ""))
            self.assertTrue(err.startswith("nothing sent: the keeper could not be checked ("), err)
            self.assertNotIn("30 s", err)
            self.assertEqual(self.log.path.read_bytes(), before)
        self.beat = (1, factory.VERSION, "t999", 0.0)               # a beat for another terminal
        with patch.object(factory, "ensure_keeper", return_value="keeper"):
            self.assertEqual(self.say(self.operator, "lead-dev", "x", "--replaces", str(old))[0], 2)
        self.assertEqual(self.log.path.read_bytes(), before)

    def test_read_only_keeper_lock_refuses_say_with_state_access_guidance(self):
        self.member(app="codex", status="working")
        old = self.add("lead-dev", "first")
        before = self.log.path.read_bytes()
        real_open = factory.private_open
        for number in (errno.EROFS, errno.EACCES):
            def open_state(path, *args, **kwargs):
                if path == "keeper.start":
                    raise OSError(number, os.strerror(number), path)
                return real_open(path, *args, **kwargs)

            with self.subTest(errno=number), patch.object(factory, "private_open", open_state):
                code, out, err = self.say(self.operator, "lead-dev", "--replaces", str(old), "correction")
                self.assertEqual((code, out), (2, ""), err)
                self.assertIn(os.strerror(number), err)
                self.assertIn(f"this command needs read and write access to Factory's state directory at"
                              f" {self.state_dir} and its files", err)
                self.assertNotIn("30 s", err)
                self.assertEqual(self.log.path.read_bytes(), before)

    def test_the_30_second_retry_for_missing_beat_requires_a_starting_keeper(self):
        self.member(app="codex", status="working")
        old = self.add("lead-dev", "first")
        before = self.log.path.read_bytes()
        keeper, _ = self.terminal("keeper", kind="keeper", status=None)
        self.beat = None
        created = self.hc.get(keeper)["created_ms"] / 1000
        for age in (0, factory.BEAT_STALE + 1):
            with (self.subTest(age=age), patch.object(factory, "ensure_keeper", return_value=keeper),
                  patch.object(factory.time, "time", return_value=created + age)):
                code, out, err = self.say(self.operator, "lead-dev", "--replaces", str(old), "correction")
                self.assertEqual((code, out), (2, ""), err)
                if age:
                    self.assertIn("the keeper's version could not be verified", err)
                    self.assertNotIn("30 s", err)
                else:
                    self.assertIn("the keeper is starting", err)
                    self.assertIn("wait up to 30 s", err)
                self.assertEqual(self.log.path.read_bytes(), before)

    def test_missing_inline_message_refuses_without_storing(self):
        self.member()
        before = self.log.path.read_bytes()
        with patch.object(factory, "require_current_keeper", side_effect=AssertionError("checked too soon")):
            code, out, err = self.say(self.operator, "lead-dev", "--needs-reply")
        self.assertEqual((code, out), (2, ""), err)
        self.assertIn("nothing sent: give a message or --file", err)
        self.assertEqual(self.log.path.read_bytes(), before)

    def test_dash_leading_inline_text_is_delivered_unchanged(self):
        term = self.member()
        code, out, err = self.send("lead-dev", "--", "--no-wake")
        self.assertEqual(code, 0, out + err)
        ident = self.ident(out)
        self.assertEqual(self.outcome(ident)["o"], "delivered")
        self.assertEqual(self.inputs(term, None)[-1].splitlines()[-1], "--no-wake")

    def test_replace_survives_keeper_restart(self):
        term = self.member(app="codex", status="working")
        old = self.ident(self.send("lead-dev", "first")[1])
        new = self.ident(self.send("lead-dev", "second", "--replaces", str(old))[1])
        self.keeper = factory.Keeper(self.state_dir, self.hc, self.clock, self.pane.append, self.jobs.append)
        self.keeper.title_out = io.StringIO()
        self.fake.set_status(term, "idle", app="codex")
        self.deliver()
        self.assertEqual(self.inputs(term, None), [self.replaced_wire(new, old)])
        self.assertEqual(self.outcome(old)["why"], f"replaced by message {new}")

    def test_replace_inside_a_batch(self):
        term = self.member(app="codex", status="working")
        old = self.ident(self.send("lead-dev", "A: review 7dd05b1")[1])
        other = self.ident(self.send("lead-dev", "C: unrelated")[1])
        new = self.ident(self.send("lead-dev", "B: review 3c2beba instead", "--replaces", str(old))[1])
        self.fake.set_status(term, "idle", app="codex")
        self.deliver()
        self.assertEqual(self.inputs(term, None), ["\n".join([self.wire(other), self.replaced_wire(new, old)])])
        receipts = [self.outcome(i) for i in (other, new)]
        self.assertEqual(len({r["turn"] for r in receipts}), 1)
        self.assertEqual(self.outcome(old)["o"], "dropped")

    def test_say_replaces_lines_for_dropped_and_an_unreadable_log(self):
        self.member("reviewer", app="codex", status="working")
        self.member(app="codex", status="working")
        old = self.ident(self.send("lead-dev", "reviewer", "first")[1])
        _, box = self.log.read_box()
        self.log.out(box, old, "reviewer", "dropped", why="stopped by down")
        out = self.send("lead-dev", "reviewer", "second", "--replaces", str(old))[1]
        self.assertIn(f"message {old} for @reviewer: was already dropped (stopped by down)", out)
        with patch.object(factory, "replaced_lines", side_effect=OSError("cannot read")):
            status, out, _ = self.send("lead-dev", "third", "--replaces", str(old))
        new = self.ident(out)
        self.assertIn(f"message {new} is stored; what it replaced could not be read: cannot read", out)
        self.assertEqual(status, 0)

# drop (§4, §7 step 3)

    def drop(self, *argv, caller=None):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with (patch.dict(os.environ, {"HC_TERMINAL_ID": caller or self.operator, "HC_BIN": self.hc.bin or factory.HC}),
              patch.object(factory, "HC", self.hc.bin or factory.HC),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            try:
                factory.main(["drop", *argv])
            except SystemExit as error:
                code = error.code
        return code, out.getvalue(), err.getvalue()

    def test_drop_one_waiting_copy_keeps_the_rest(self):
        term = self.member(app="codex", status="working")
        first, middle, last = (self.ident(self.send("lead-dev", text)[1]) for text in ("first", "middle", "last"))
        code, out, err = self.drop(str(middle))
        self.assertEqual((code, out), (0, f"message {middle} for @lead-dev: dropped\n"), err)
        self.assertEqual(self.outcome(middle)["why"], "dropped by @operator")
        self.fake.set_status(term, "idle", app="codex")
        self.deliver()
        self.assertEqual(self.inputs(term, None), ["\n".join([self.wire(first), self.wire(last)])])

    def test_drop_reports_delivered_and_in_flight_as_not_dropped(self):
        term = self.member(app="codex")
        done = self.ident(self.send("lead-dev", "delivered")[1])
        flying = self.add("lead-dev", "in flight")
        self.keeper.tick()                                          # claimed, not typed yet
        unsure = self.add("lead-dev", "unsure")
        _, box = self.log.read_box()
        self.log.out(box, unsure, "lead-dev", "sending", term=term)
        self.log.out(box, unsure, "lead-dev", "unconfirmed", why="lost reply", term=term)
        gone = self.add("lead-dev", "already dropped")
        self.log.out(box, gone, "lead-dev", "dropped", why="stopped by down")
        before = self.log.path.read_bytes()
        code, out, _ = self.drop(*(str(i) for i in (done, flying, unsure, gone)))
        self.assertEqual(code, 1)
        self.assertEqual(out.splitlines(), [f"message {done} for @lead-dev: already delivered",
                                            f"message {flying} for @lead-dev: being delivered: not stopped",
                                            f"message {unsure} for @lead-dev: delivery unconfirmed",
                                            f"message {gone} for @lead-dev: already dropped (stopped by down)"])
        self.assertEqual(self.log.path.read_bytes(), before)

    def test_drop_for_one_recipient(self):
        self.member(app="codex", status="working")
        self.member("reviewer", app="codex", status="working")
        both = self.ident(self.send("lead-dev", "reviewer", "for both")[1])
        code, out, err = self.drop(str(both), "--for", "@reviewer")
        self.assertEqual((code, out), (0, f"message {both} for @reviewer: dropped\n"), err)
        self.assertEqual(self.outcome(both)["o"], "queued")
        code, out, err = self.drop(str(both))
        self.assertEqual(code, 0, err)
        self.assertEqual(out.splitlines(), [f"message {both} for @lead-dev: dropped",
                                            f"message {both} for @reviewer: already dropped (dropped by @operator)"])

    def test_drop_refusals_change_nothing(self):
        reviewer = self.member("reviewer", app="codex", status="working")
        self.member(app="codex", status="working")
        by_pm = self.add("lead-dev", "from pm")
        brief = self.log.add("operator", ["lead-dev"], "a brief", kind="brief")[0]
        own = self.ident(self.send("lead-dev", "from operator")[1])
        cases = (
            (reviewer, [str(by_pm)], f"message {by_pm} was sent by @pm; only @pm or @operator can drop it"),
            (None, [str(brief)], f"message {brief} is a brief; only a message sent with say can be dropped"),
            (None, ["999"], "message 999 does not exist"),
            (None, [str(own), "--for", "reviewer"], f"message {own} did not go to @reviewer"),
            (None, [str(own), "999"], "message 999 does not exist"),
        )
        for caller, argv, reason in cases:
            before = self.log.path.read_bytes()
            with self.subTest(reason=reason):
                code, out, err = self.drop(*argv, caller=caller)
                self.assertEqual((code, out, err.strip()), (2, "", f"nothing dropped: {reason}"))
                self.assertEqual(self.log.path.read_bytes(), before)
        code, out, err = self.drop(str(by_pm))                     # the operator may drop any say
        self.assertEqual(code, 0, err)

    def test_drop_refuses_an_empty_for(self):
        self.member(app="codex", status="working")
        self.member("reviewer", app="codex", status="working")
        both = self.ident(self.send("lead-dev", "reviewer", "for both")[1])
        before = self.log.path.read_bytes()
        code, out, err = self.drop(str(both), "--for", "")
        self.assertEqual((code, out, err.strip()), (2, "", "nothing dropped: give a recipient name with --for"))
        self.assertEqual(self.log.path.read_bytes(), before)

    def test_drop_partial_write_names_each_copy_and_its_inbox(self):
        """architect-2 at abde3ca: the second append of a two-message drop fails; the line names each recipient's
        copies and an inbox count that reaches them."""
        self.member(app="codex", status="working")
        self.member("reviewer", app="codex", status="working")
        first = self.ident(self.send("lead-dev", "first")[1])
        second = self.ident(self.send("lead-dev", "reviewer", "second")[1])
        for text in ("newer one", "newer two", "newer three"):
            self.send("lead-dev", text)
        append, calls = factory.Log._append, []

        def fail_second(log, line):
            if json.loads(line).get("o") == "dropped":
                calls.append(line)
                if len(calls) == 2:
                    raise OSError("disk full")
            return append(log, line)

        with patch.object(factory.Log, "_append", fail_second):
            code, out, err = self.drop(str(first), str(second))
        self.assertEqual(code, 1)
        self.assertIn("the drop may be incomplete: disk full", err)
        self.assertEqual(out.splitlines(), [f"message {first} for @lead-dev: dropped",
                                            f"message {second} for @lead-dev: not dropped (queued (waiting))",
                                            f"message {second} for @reviewer: not dropped (queued (busy))",
                                           f"@lead-dev: {CMD('inbox', '--for', 'lead-dev', '--id', f'{first},{second}')}",
                                           f"@reviewer: {CMD('inbox', '--for', 'reviewer', '--id', second)}"])

    def test_drop_judged_on_the_log_under_the_lock(self):
        self.member(app="codex", status="working")
        old = self.ident(self.send("lead-dev", "first")[1])
        read_box = factory.Log.read_box

        def read_then_rewrite(log):
            result = read_box(log)
            log.path.write_bytes(b"")
            log.check_path.unlink(missing_ok=True)
            return result

        with patch.object(factory.Log, "read_box", read_then_rewrite):
            code, out, err = self.drop(str(old))
        self.assertEqual((code, out, err.strip()), (2, "", f"nothing dropped: message {old} does not exist"))
        self.assertEqual(self.log.path.read_bytes(), b"")

    def test_inbox_shows_replaced_and_replaces(self):
        self.member(app="codex", status="working")
        old = self.ident(self.send("lead-dev", "first")[1])
        new = self.log.add("operator", ["lead-dev"], "second", replaces=[old])[0]    # not swept by the keeper yet
        rows = {m["id"]: o for m, o in factory.inbox_rows(self.log, "lead-dev")}
        self.assertEqual(factory.inbox_outcome(rows[old]), f"replaced by message {new}, not delivered")
        self.assertEqual(factory.inbox_outcome(rows[new]), f"queued (waiting); replaces {old}")
        self.keeper.tick()
        rows = {m["id"]: o for m, o in factory.inbox_rows(self.log, "lead-dev")}
        self.assertEqual(factory.inbox_outcome(rows[old]), f"dropped (replaced by message {new})")


@fake_only
class HoldTests(TeamCase):
    """The hold after a cancel (#244, qa1_b_replace_cancel.md §5.1-5.2, §7 step 4)."""

    def setUp(self):
        super().setUp()
        self.operator, _ = self.terminal("operator", kind="operator")
        self.fake.set_status(self.operator, "idle", app="claude-code")

    def deliver(self):
        for _ in range(2):
            self.keeper.tick()
            self.run_jobs()
        self.keeper.tick()

    def member(self, name="lead-dev", *, app="claude-code", status="idle"):
        term, _ = self.terminal(name)
        self.briefed(name, term)
        self.fake.set_status(term, status, app=app)
        return term

    def hold(self, *names):
        return factory.set_held(self.state_dir, names, True)

    def notice(self, name="lead-dev"):
        return self.log.add("operator", [name], "cancelled", kind="say", meta={"what": "cancel"})[0]

    def held_notes(self):
        records = [json.loads(line) for line in self.log.path.read_bytes().splitlines()]
        return [r for r in records if r["t"] == "msg" and r["kind"] == "note" and r["meta"].get("what") == "held"]

    def test_set_held_keeps_the_first_time_and_validates(self):
        first = self.hold("lead-dev")
        self.assertEqual(self.hold("lead-dev", "reviewer")["lead-dev"], first["lead-dev"])
        self.assertEqual(set(factory.read_team(self.state_dir)["held"]), {"lead-dev", "reviewer"})
        self.assertEqual(factory.set_held(self.state_dir, ["lead-dev", "reviewer"], False), {})
        self.assertNotIn("held", factory.read_team(self.state_dir))
        for bad in ([], {"": "2026-11-30T14:00:00Z"}, {"x": "yesterday"}):
            with self.subTest(held=bad), self.assertRaises(ValueError):
                factory._validate_team({"v": 1, "root": "/r", "team": "t", "core": "c", "held": bad})

    def test_held_member_gets_brief_and_cancel_notice_only(self):
        term = self.member()
        self.hold("lead-dev")
        ordinary = self.add("lead-dev", "ordinary work")
        brief = self.log.add("operator", ["lead-dev"], "brief again", kind="brief")[0]
        notice = self.notice()
        self.deliver()
        self.assertEqual(self.inputs(term, None), [self.wires(brief)[0], self.wires(notice)[0]])
        self.assertEqual(self.outcome(ordinary), {**self.outcome(ordinary), "o": "queued", "why": "held"})

    def test_held_queue_marked_once(self):
        self.member()
        self.hold("lead-dev")
        ordinary = self.add("lead-dev", "ordinary")
        for _ in range(4):
            self.deliver()
        records = [r for r in self.log.read()[0] if r["t"] == "out" and r["id"] == ordinary]
        self.assertEqual([(r["o"], r["why"]) for r in records], [("queued", "held")])

    def test_held_survives_keeper_restart_and_release_delivers_in_order(self):
        term = self.member()
        self.hold("lead-dev")
        first, second = self.add("lead-dev", "one"), self.add("lead-dev", "two")
        self.deliver()
        self.keeper = factory.Keeper(self.state_dir, self.hc, self.clock, self.pane.append, self.jobs.append)
        self.keeper.title_out = io.StringIO()
        self.deliver()
        self.assertEqual(self.inputs(term, None), [])
        factory.set_held(self.state_dir, ["lead-dev"], False)
        self.deliver()
        self.assertEqual(self.inputs(term, None), self.wires(first, second))

    def test_held_stopped_member_keeps_queue(self):
        self.member()
        ordinary = self.add("lead-dev", "ordinary")
        notice = self.notice()
        self.hold("lead-dev")
        for record in self.hc.list(self.team):
            if record["labels"].get("factory.member") == "lead-dev":
                self.fake.finish(record["address"])
                self.hc.rm(record["address"])
        self.deliver()
        self.assertEqual(self.outcome(ordinary)["o"], "queued")      # M0 before M1: kept
        self.assertEqual(self.outcome(notice), {**self.outcome(notice), "o": "dropped", "why": "stopped by down"})

    def test_claim_after_hold_with_stale_view_claims_nothing(self):
        """The keeper read team.json before the hold; the claim reads it again under its lock."""
        term = self.member()
        ordinary = self.add("lead-dev", "ordinary")
        self.keeper._read_team()                                     # a view without the hold
        claim = self.keeper.log.claim_many

        def hold_first(*args, **kwargs):
            self.hold("lead-dev")
            return claim(*args, **kwargs)

        with patch.object(self.keeper, "_read_team", return_value=True), \
                patch.object(self.keeper.log, "claim_many", side_effect=hold_first):
            self.keeper.tick()
        self.run_jobs()
        self.assertEqual(self.outcome(ordinary)["o"], "queued")
        self.assertEqual(self.inputs(term, None), [])

    def test_claim_before_hold_is_in_flight(self):
        term = self.member()
        ordinary = self.add("lead-dev", "ordinary")
        self.keeper.tick()                                           # claimed before the hold
        self.assertEqual(self.outcome(ordinary)["o"], "sending")
        self.hold("lead-dev")
        self.run_jobs()                                              # a delayed worker types it anyway
        self.keeper.tick()
        self.assertEqual(self.outcome(ordinary)["o"], "delivered")
        self.assertEqual(self.inputs(term, None), self.wires(ordinary))

    def test_stop_drop_with_stale_view_keeps_held_queue(self):
        """M1's drop goes through drop_queued(keep_held=True), which reads the hold under its own lock."""
        self.member()
        ordinary = self.add("lead-dev", "ordinary")
        for record in self.hc.list(self.team):
            if record["labels"].get("factory.member") == "lead-dev":
                self.fake.finish(record["address"])
                self.hc.rm(record["address"])
        self.keeper._read_team()                                     # read before down --cancel held it
        self.hold("lead-dev")
        with patch.object(self.keeper, "_read_team", return_value=True):
            self.keeper.tick()
        self.assertEqual(self.outcome(ordinary)["o"], "queued")
        factory.set_held(self.state_dir, ["lead-dev"], False)
        self.deliver()
        self.assertEqual(self.outcome(ordinary), {**self.outcome(ordinary), "o": "dropped", "why": "stopped by down"})

    def test_in_flight_refusal_after_stop_of_held_member_is_held_not_dropped(self):
        term = self.member(app="codex")
        ordinary = self.add("lead-dev", "ordinary")
        self.keeper.tick()
        self.assertEqual(self.outcome(ordinary)["o"], "sending")
        self.hold("lead-dev")
        factory.mark_stopped(self.state_dir, [term], self.log.read_box()[1])
        self.keeper.results.put(("lead-dev", (ordinary,), term, factory.HcError("finished", "gone")))
        self.jobs.clear()
        self.keeper.tick()
        self.assertEqual(self.outcome(ordinary), {**self.outcome(ordinary), "o": "queued", "why": "held"})

    def test_team_counts_as_quiet_with_only_held_messages_waiting(self):
        self.member()
        self.hold("lead-dev")
        self.add("lead-dev", "ordinary")
        self.deliver()
        view = factory.team_view(self.hc, self.team)
        box = self.log.read_box()[1]
        cfg = self.keeper.cfg
        self.assertTrue(factory.quiet_now(view, box, cfg, self.clock.time(), self.clock.monotonic(), {}, None,
                                          held={"lead-dev": "x"}))
        self.assertFalse(factory.quiet_now(view, box, cfg, self.clock.time(), self.clock.monotonic(), {}, None))

    def test_held_note_once_per_hold_while_another_member_works(self):
        self.member()
        reviewer = self.member("reviewer")
        self.fake.set_status(reviewer, "working", app="claude-code")   # the team is never quiet
        self.hold("lead-dev")
        waiting = self.add("lead-dev", "ordinary")
        self.deliver()
        grace = self.keeper.cfg.quiet_grace
        self.clock.sleep(grace - 5)
        self.deliver()
        self.assertEqual(self.held_notes(), [])                       # inside the grace
        self.clock.sleep(10)
        self.deliver()
        notes = self.held_notes()
        self.assertEqual(len(notes), 1)
        self.assertTrue(notes[0]["text"].startswith(f"lead-dev is held after a cancel and idle, with 1 messages"
                                                   f" waiting (#{waiting})."))
        self.assertIn(factory.factory_command("release", "lead-dev"), notes[0]["text"])
        self.clock.sleep(grace * 3)
        self.deliver()
        self.keeper = factory.Keeper(self.state_dir, self.hc, self.clock, self.pane.append, self.jobs.append)
        self.keeper.title_out = io.StringIO()
        self.clock.sleep(grace * 3)
        self.deliver()
        self.assertEqual(len(self.held_notes()), 1)                   # not repeated, also after a restart
        factory.set_held(self.state_dir, ["lead-dev"], False)
        with patch.object(factory, "utc_now", return_value="2099-01-01T00:00:00Z"):
            self.hold("lead-dev")                                    # a new hold, begun at another time
        self.deliver()
        self.clock.sleep(grace + 5)
        self.deliver()
        self.assertEqual(len(self.held_notes()), 2)

    def test_no_held_note_with_nothing_waiting_or_while_working(self):
        term = self.member()
        self.hold("lead-dev")
        self.deliver()
        self.clock.sleep(self.keeper.cfg.quiet_grace * 2)
        self.deliver()
        self.assertEqual(self.held_notes(), [])                       # nothing waiting
        self.add("lead-dev", "ordinary")
        self.fake.set_status(term, "working", app="claude-code")
        self.deliver()
        self.clock.sleep(self.keeper.cfg.quiet_grace * 2)
        self.deliver()
        self.assertEqual(self.held_notes(), [])                       # still working

    def test_held_gone_member_with_a_pending_notice_is_not_rewritten_every_tick(self):
        """architect at 5acf7b5: gone or not ready, the queue loop must leave a held member's ordinary copies held."""
        term = self.member()
        self.hold("lead-dev")
        ordinary = [self.add("lead-dev", t) for t in ("one", "two")]
        self.deliver()
        self.fake.finish(term)                                       # gone, not stopped by down
        self.notice()
        self.deliver()
        before = len(self.log.read()[0])
        for _ in range(5):
            self.deliver()
        self.assertEqual(len(self.log.read()[0]), before)
        self.assertTrue(all(self.outcome(i)["why"] == "held" for i in ordinary))

    def test_claim_and_stop_drop_do_nothing_without_team_json(self):
        """architect-2 at 5acf7b5: a missing team.json is an unknown hold, never "nobody held"."""
        self.member()
        ordinary = self.add("lead-dev", "ordinary")
        box = self.log.read_box()[1]
        selected = [box.msgs[ordinary]]
        team_file = self.state_dir / "team.json"
        saved = team_file.read_bytes()
        team_file.unlink()
        try:
            self.assertEqual(self.log.claim_many(box, "lead-dev", selected, "t1"), ())
            self.assertEqual(self.log.drop_queued(box, ["lead-dev"], keep_held=True), [])
        finally:
            team_file.write_bytes(saved)
        self.assertEqual(self.outcome(ordinary)["o"], "queued")

    def test_say_to_held_member_reports_held(self):
        self.member()
        self.hold("lead-dev")
        def ensure(*args, **kwargs):
            self.deliver()
            return "keeper"
        with patch.object(factory, "ensure_keeper", side_effect=ensure):
            status, out, err = self.say(self.operator, "lead-dev", "work")
        self.assertEqual(status, 0, err)
        self.assertIn("@lead-dev: queued (held): a cancel was requested for @lead-dev, which may still be finishing its"
                      f" turn; its messages wait until @operator releases it ({factory.factory_command('release', 'lead-dev')})",
                      out)
        self.assertNotIn("cancelled", out)                            # held is a request, not a confirmed stop

    def test_status_and_quiet_text_name_held_members(self):
        self.member()
        since = self.hold("lead-dev")["lead-dev"]
        self.add("lead-dev", "one")
        self.add("lead-dev", "two")
        self.notice()
        box = self.log.read_box()[1]
        self.assertEqual(factory.held_lines(factory.read_team(self.state_dir), box),
                         [f"held: @lead-dev since {since}, 2 waiting; release with:"
                          f" {factory.factory_command('release', 'lead-dev')}"])
        view = factory.team_view(self.hc, self.team)
        self.keeper.tick()
        text = factory.quiet_text(view, box, self.keeper.cfg, self.clock.time(), 130, {"lead-dev": since})
        self.assertIn("lead-dev is held after a cancel with 2 messages waiting: release or drop them.", text)

    def test_plain_down_of_held_member_keeps_queue(self):
        self.member()
        ordinary = self.add("lead-dev", "ordinary")
        self.hold("lead-dev")
        dropped = self.log.drop_queued(self.log.read_box()[1], ["lead-dev"], keep_held=True)
        self.assertEqual(dropped, [])
        self.assertEqual(self.outcome(ordinary)["o"], "queued")
        factory.set_held(self.state_dir, ["lead-dev"], False)
        self.assertEqual(self.log.drop_queued(self.log.read_box()[1], ["lead-dev"], keep_held=True),
                         [(ordinary, "lead-dev")])


@fake_only
class TeamCommandTests(TeamCase):
    """v2 up, down, status and brief (launch_layout.md §§2, 6, 8; cli_skill.md §2) on the fake hc, with the keeper
    driven in-process."""

    def setUp(self):
        super().setUp()
        bin_ = self.env.root / "bin"
        self.enterContext(patch.dict(os.environ, {"PATH": f"{bin_}:{os.environ.get('PATH', '')}",
                                                  "HOME": self.env.env["HOME"],
                                                  "FAKE_MODELS": self.env.env["FAKE_MODELS"]}))
        self.enterContext(patch.object(factory, "ensure_keeper", lambda *args, **kwargs: "keeper"))
        self.drive_briefs()
        self.operator = self.fake.add({}, "working")
        for name in self.cfg.members:
            self.fake.on_run(name, status="idle")

    def drive_briefs(self):
        self.wait_briefs = actual = factory.wait_briefs

        def wait(log, box, briefs, deadline, busy_deadline):
            if briefs:
                self.deliver()
            now = time.monotonic()
            return actual(log, box, briefs, now, now)
        self.enterContext(patch.object(factory, "wait_briefs", wait))

    @unittest.skipUnless(GIT, "git is not installed")
    def test_up_excludes_sandbox_mount_points_once(self):
        self.enterContext(patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.env.home / ".config")}))
        e2e.git(self.root, "init", "-b", "main")
        exclude = self.root / ".git/info/exclude"
        exclude.write_bytes(b"cache.txt")
        (self.root / "cache.txt").touch()
        expected = ["cache.txt", factory.EXCLUDE_MARK]
        for name in factory.SANDBOX_MOUNTS:
            point = self.root / name
            expected.append(f"/{name}")
            if name.endswith("/"):
                point.mkdir(parents=True, exist_ok=True)
                (point / "sandbox-file").touch()
            else:
                point.parent.mkdir(parents=True, exist_ok=True)
                point.touch()
                expected.append(f"!/{name}/")

        code, out, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 0, out + err)
        message = "excluded Claude Code's sandbox mount points"
        self.assertEqual(out.count(message), 1, out + err)
        before = exclude.read_bytes(), exclude.stat().st_mtime_ns
        self.assertEqual(before[0], ("\n".join(expected) + "\n").encode())
        status = SandboxExcludeTests.status(self.root)
        for name in (*factory.SANDBOX_MOUNTS, "cache.txt"):
            self.assertNotIn(name, status)

        code, out, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 0, out + err)
        self.assertNotIn(message, out + err)
        self.assertEqual((exclude.read_bytes(), exclude.stat().st_mtime_ns), before)

    @unittest.skipUnless(GIT, "git is not installed")
    def test_up_warns_when_the_exclude_cannot_be_written(self):
        e2e.git(self.root, "init", "-b", "main")
        exclude = self.root / ".git/info/exclude"
        exclude.unlink()
        exclude.mkdir()
        code, out, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 0, out + err)
        self.assertIn("lead-dev", self.member_terms())
        self.assertEqual(err.count("warning: could not exclude Claude Code's sandbox mount points"), 1, err)

    @unittest.skipUnless(GIT, "git is not installed")
    def test_up_reuses_dirty_developer_and_architect_paths_after_branch_switches(self):
        names = ("lead-dev", "architect")
        self.env.write_brief(formation({name: {**CATALOG_MEMBERS[name], "worktree": True} for name in names}))
        e2e.git(self.root, "init", "-b", "main")
        base = WorktreeTests.commit(self.root, "integration base")
        self.fake.on_run("architect", status="idle")
        self.cfg = factory.Config(self.root)

        def up():
            code, out, err = self.cmd(self.operator, "up", *names, "--timeout", "2")
            self.assertEqual(code, 0, out + err)
            return self.member_terms()

        before = up()
        paths = {name: pathlib.Path(factory.plan(self.cfg, name)["dir"]) for name in names}
        for name, path in paths.items():
            e2e.git(path, *WorktreeTests.SWITCH, f"ada/ticket-{name}", base)
            (path / "pending.txt").write_text(name)
        code, out, err = self.cmd(self.operator, "down", *names)
        self.assertEqual(code, 0, out + err)
        after = up()
        for name, path in paths.items():
            self.assertNotEqual(before[name], after[name])
            self.assertEqual(self.hc.get(after[name])["cwd"], str(path))
            self.assertEqual(e2e.git(path, "branch", "--show-current").stdout.strip(), f"ada/ticket-{name}")
            self.assertEqual((path / "pending.txt").read_text(), name)
        prompt = (self.state_dir / "architect.md").read_text()
        self.assertIn("Commit as you need, on `ada/architect` by default.", prompt)
        self.assertNotIn("Never force-push or merge", prompt)

    def test_a_busy_first_brief_waits_for_the_original_id_through_a_guard_refusal(self):
        clock = self.clock
        first = None
        states = []

        def wait(log, box, briefs, deadline, busy_deadline):
            nonlocal first
            first, terminal, _ = briefs["lead-dev"]
            states.append(self.hc.get(terminal)["status"]["state"])  # up accepted the first idle
            self.fake.set_status(terminal, "working", app="codex")
            states.append("working")
            self.deliver()

            def sleep(seconds):
                ManualClock.sleep(clock, seconds)
                if len(states) == 2:
                    self.fake.set_status(terminal, "idle", app="codex")
                    states.append("idle")
                    self.keeper.tick()                              # claim the original brief
                elif len(states) == 3:
                    self.fake.set_status(terminal, "working", app="codex")
                    states.append("working")
                    self.run_jobs()                                 # guarded refusal, no input
                    self.keeper.tick()
                elif clock.now > factory.SAY_WAIT:
                    self.fake.set_status(terminal, "idle", app="codex")
                    self.deliver()

            with patch.object(clock, "sleep", sleep):
                return self.wait_briefs(log, box, briefs, deadline, busy_deadline)

        with patch.object(factory, "time", clock), patch.object(factory, "wait_briefs", wait):
            code, out, err = self.cmd(self.operator, "up", "lead-dev", "--timeout", "2")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(states, ["idle", "working", "idle", "working"])
        self.assertGreater(clock.now, factory.SAY_WAIT)
        self.assertLess(clock.now, factory.SAY_WAIT + 2)
        rows = [rec for rec in self.log.read()[0] if rec["id"] == first and rec["t"] == "out"]
        self.assertEqual([(rec["o"], rec.get("why")) for rec in rows],
                         [("queued", "busy"), ("sending", None), ("queued", "busy"),
                          ("sending", None), ("delivered", None)])
        term = self.member_terms()["lead-dev"]
        self.assertEqual(rows[-1]["term"], term)
        self.assertEqual(len(self.fake.sent(term)), 1)
        self.assertEqual([msg["id"] for msg in self.log.read_box()[1].msgs.values() if msg["kind"] == "brief"], [first])

    def test_busy_first_briefs_share_one_deadline_and_keep_the_latest_reason(self):
        def wait(log, box, briefs, deadline, busy_deadline):
            for _, terminal, _ in briefs.values():
                self.fake.set_status(terminal, "working", app="codex")
            self.deliver()
            return self.wait_briefs(log, box, briefs, deadline, busy_deadline)

        with patch.object(factory, "time", self.clock), patch.object(factory, "wait_briefs", wait):
            code, out, err = self.cmd(self.operator, "up", "lead-dev", "reviewer", "--timeout", "2")
        self.assertEqual(code, 3, out + err)
        self.assertAlmostEqual(self.clock.now, 2 + factory.SAY_WAIT)
        self.assertEqual((out + err).count(CMD("status")), 2)
        self.assertNotIn("brief --send", out + err)
        briefs = [msg for msg in self.log.read_box()[1].msgs.values() if msg["kind"] == "brief"]
        self.assertEqual(len(briefs), 2)
        for msg in briefs:
            name, = msg["to"]
            self.assertIn(f"@{name}: brief {msg['id']} is still queued (busy)", out)
            self.assertEqual(self.outcome(msg["id"], name)["why"], "busy")
        self.assertFalse(self.fake.calls("terminal.send"))

    def test_up_reports_delivered_brief_while_member_is_still_reading(self):
        wait_briefs = factory.wait_briefs

        def wait(log, box, briefs, deadline, busy_deadline):
            outcomes = wait_briefs(log, box, briefs, deadline, busy_deadline)
            _, terminal, _ = briefs["lead-dev"]
            self.fake.set_status(terminal, "working", app="codex")
            return outcomes

        with patch.object(factory, "wait_briefs", wait):
            code, out, err = self.cmd(self.operator, "up", "lead-dev")

        self.assertEqual(code, 0, out + err)
        self.assertIn("@lead-dev: brief 1 delivered", out)
        self.assertIn("A member may still be reading a delivered brief.", out)
        self.assertIn("ready or pickup report before assigning them work", out)
        term = self.member_terms()["lead-dev"]
        self.assertEqual(self.hc.get(term)["status"]["state"], "working")

    def test_first_brief_wait_stops_on_gone_for_one_member_and_delivery_for_the_other(self):
        clock = self.clock

        def wait(log, box, briefs, deadline, busy_deadline):
            for _, terminal, _ in briefs.values():
                self.fake.set_status(terminal, "working", app="codex")
            self.deliver()
            dead, ready = briefs["lead-dev"][1], briefs["reviewer"][1]

            def sleep(seconds):
                ManualClock.sleep(clock, seconds)
                if clock.now <= 0.2:
                    self.fake.finish(dead, exit_code=1)
                else:
                    self.fake.set_status(ready, "idle", app="codex")
                self.deliver()

            with patch.object(clock, "sleep", sleep):
                return self.wait_briefs(log, box, briefs, deadline, busy_deadline)

        with patch.object(factory, "time", clock), patch.object(factory, "wait_briefs", wait):
            code, out, err = self.cmd(self.operator, "up", "lead-dev", "reviewer", "--timeout", "2")
        self.assertEqual(code, 3, out + err)
        self.assertIn("@lead-dev: brief 1 is still queued (gone)", out)
        self.assertIn("@reviewer: brief 2 delivered", out)
        self.assertAlmostEqual(clock.now, 0.4)

    def test_manual_first_brief_wait_reuses_an_existing_busy_id(self):
        self.assertEqual(self.cmd(self.operator, "up", "reviewer")[0], 0)
        terminal, _ = self.terminal("lead-dev", status="working")
        self.fake.set_status(terminal, "working", app="codex")
        ident = self.log.add("operator", ["lead-dev"], "original brief", kind="brief")[0]
        self.deliver()
        self.assertEqual(self.outcome(ident)["why"], "busy")
        clock = self.clock

        def sleep(seconds):
            ManualClock.sleep(clock, seconds)
            self.fake.set_status(terminal, "idle", app="codex")
            self.deliver()

        with (patch.object(factory, "time", clock), patch.object(clock, "sleep", sleep),
              patch.object(factory, "wait_briefs", self.wait_briefs)):
            code, out, err = self.cmd(self.operator, "brief", "--send", "lead-dev")
        self.assertEqual(code, 0, out + err)
        self.assertIn(f"@lead-dev: brief {ident} delivered", out)
        briefs = [msg["id"] for msg in self.log.read_box()[1].msgs.values()
                  if msg["kind"] == "brief" and "lead-dev" in msg["to"]]
        self.assertEqual(briefs, [ident])
        self.assertEqual(len(self.fake.sent(terminal)), 1)

    def deliver(self):
        for _ in range(2):
            self.keeper.tick()
            self.run_jobs()
        self.keeper.tick()

    def member_terms(self):
        return {r["labels"]["factory.member"]: r["address"] for r in self.hc.list(self.team)
                if r["labels"].get("factory.kind") == "member" and r["state"] == "live"}

    def mutations(self):
        changes = ("terminal.run", "terminal.label", "terminal.kill", "terminal.rm", "doc.set")
        return [c for c in self.fake.received() if c.get("method") in changes]

    def test_a_disabled_member_is_off_the_team_until_enabled_again(self):
        members = {n: CATALOG_MEMBERS[n].copy() for n in ("lead-dev", "reviewer")}
        self.env.write_brief(formation(members))
        code, out, err = self.cmd(self.operator, "up")
        self.assertEqual(code, 0, out + err)
        terms = self.member_terms()
        reviewer = terms["reviewer"]
        entry = factory.saved_sessions(self.state_dir)[0]["reviewer"]
        self.assertEqual((entry["how"], entry["value"]), ("new", None))
        members["reviewer"]["disabled"] = True
        self.env.write_brief(formation(members))

        code, out, err = self.cmd(self.operator, "up")
        self.assertEqual(code, 0, out + err)
        self.assertIn("already running: @lead-dev", out)
        self.assertIn(f"@reviewer is disabled in factory.toml but still running: stop it with {CMD('down', 'reviewer')}", out)
        self.assertEqual(self.member_terms(), terms)
        code, out, err = self.cmd(self.operator, "status")
        self.assertEqual(code, 0, out + err)
        self.assertFalse(any(line.startswith("@reviewer") for line in out.splitlines()), out)
        self.assertIn(f"disabled in factory.toml: @reviewer. Still running: @reviewer; stop with {CMD('down', 'reviewer')}", out)

        before = self.log.path.read_bytes()
        refusal = "@reviewer is disabled in factory.toml (`disabled = true`): it is not on the team until that line is removed"
        for argv in (("up", "reviewer"), ("check", "reviewer"), ("brief", "reviewer"),
                     ("brief", "--send", "reviewer"), ("cancel", "reviewer"),
                     ("say", "reviewer", "message"), ("say", "lead-dev", "reviewer", "message")):
            with self.subTest(argv=argv):
                code, out, err = self.cmd(self.operator, *argv)
                if argv[0] in ("say", "cancel"):
                    self.assertEqual(code, 2, out + err)
                else:
                    self.assertEqual(code, refusal + ".")   # SystemExit with a string reports exit 1
                self.assertIn(refusal, str(code) + err)
        with patch.dict(os.environ, {"CODEX_THREAD_ID": "saved-review"}):
            self.assertEqual(self.say(reviewer, "operator", "message"), (2, "", f"nothing sent: {refusal}\n"))
        self.assertEqual(self.log.path.read_bytes(), before)
        entry = factory.saved_sessions(self.state_dir)[0]["reviewer"]
        self.assertEqual((entry["how"], entry["value"]), ("env", "saved-review"))

        wait = factory.wait_outcomes

        def deliver(log, ident, recipients, offset, timeout):
            self.deliver()
            return wait(log, ident, recipients, offset, timeout=0)

        with patch.object(factory, "wait_outcomes", deliver):
            code, out, err = self.say(self.operator, "all", "team update")
        self.assertEqual(code, 0, out + err)
        self.assertIn("@lead-dev: delivered", out)
        self.assertNotIn("@reviewer", out)
        for command in ("check", "brief"):
            code, out, err = self.cmd(self.operator, command)
            self.assertEqual(code, 0, out + err)
            self.assertIn("lead-dev", out)
            self.assertNotIn("reviewer", out)
        code, out, err = self.cmd(self.operator, "brief", "--send", "all")
        self.assertEqual(code, 0, out + err)
        self.assertIn("@lead-dev: brief", out)
        self.assertNotIn("@reviewer", out)

        waiting = self.add("reviewer", "waiting before down")
        code, out, err = self.cmd(self.operator, "down", "reviewer")
        self.assertEqual(code, 0, out + err)
        self.assertIn("stopped @reviewer", out)
        self.assertEqual(self.member_terms(), {"lead-dev": terms["lead-dev"]})
        self.assertEqual(self.outcome(waiting, "reviewer")["o"], "dropped")
        code, out, err = self.cmd(self.operator, "status")
        self.assertEqual(code, 0, out + err)
        self.assertIn("disabled in factory.toml: @reviewer", out.splitlines())
        code, out, err = self.cmd(self.operator, "up")
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("reviewer", out + err)

        del members["reviewer"]["disabled"]
        self.env.write_brief(formation(members))
        code, out, err = self.cmd(self.operator, "up", "reviewer")
        self.assertEqual(code, 0, out + err)
        self.assertIn("resumed @reviewer", out)
        self.assertEqual(factory.saved_sessions(self.state_dir)[0]["reviewer"]["value"], "saved-review")

    def test_up_with_every_member_disabled_starts_nothing(self):
        reviewer = CATALOG_MEMBERS["reviewer"]
        self.env.write_brief(formation({"reviewer": reviewer}))
        code, out, err = self.cmd(self.operator, "up")
        self.assertEqual(code, 0, out + err)
        terms = self.member_terms()
        self.env.write_brief(formation({"reviewer": {**reviewer, "disabled": True}}))
        expected = "every member in factory.toml is disabled; nothing was started\n"

        before = self.mutations()
        code, out, err = self.cmd(self.operator, "up")
        self.assertEqual((code, err), (2, expected))
        self.assertIn(f"@reviewer is disabled in factory.toml but still running: stop it with {CMD('down', 'reviewer')}", out)
        self.assertEqual(self.member_terms(), terms)
        self.assertEqual(self.mutations(), before)

        code, out, err = self.cmd(self.operator, "down", "reviewer")
        self.assertEqual(code, 0, out + err)
        before = self.mutations()
        self.assertEqual(self.cmd(self.operator, "up"), (2, "", expected))
        self.assertEqual(self.member_terms(), {})
        self.assertEqual(self.mutations(), before)

        self.env.write_brief(formation({}, operator={"harness": "claude"}))
        code, _, _ = self.cmd(self.operator, "up")
        self.assertIn("no members in factory.toml; add one", code)

    def test_down_reports_a_disabled_member_that_still_runs(self):
        members = {n: CATALOG_MEMBERS[n].copy() for n in ("lead-dev", "reviewer")}
        self.env.write_brief(formation(members))
        code, out, err = self.cmd(self.operator, "up")
        self.assertEqual(code, 0, out + err)
        reviewer = self.member_terms()["reviewer"]
        members["reviewer"]["disabled"] = True
        self.env.write_brief(formation(members))

        code, out, err = self.cmd(self.operator, "down")
        self.assertEqual(code, 1, out + err)
        self.assertIn(f"@reviewer ({reviewer}) is disabled in factory.toml but still running. Run"
                      f" {CMD('down', 'reviewer')} to stop it.", err)
        self.assertEqual(self.member_terms(), {"reviewer": reviewer})
        code, out, err = self.cmd(self.operator, "down", "reviewer")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.member_terms(), {})

    def test_up_starts_briefs_and_saves_each_launch(self):
        code, out, err = self.cmd(self.operator, "up", "lead-dev", "frontend-dev")
        self.assertEqual(code, 0, out + err)
        guide = f"Read {factory.SKILL / 'references' / 'leading.md'} before assigning the first task."
        self.assertEqual(out.count(guide), 1)
        self.assertIn("ready or pickup report before assigning them work", out)
        terms = self.member_terms()
        self.assertEqual(set(terms), {"lead-dev", "frontend-dev"})
        labels = self.hc.get(self.operator)["labels"]
        self.assertEqual((labels["factory.kind"], labels["factory.member"], labels["name"]),
                         ("operator", "operator", "@operator"))
        _, box = self.log.read_box()
        briefs = [m for m in box.msgs.values() if m["kind"] == "brief"]
        self.assertEqual(sorted(m["to"][0] for m in briefs), ["frontend-dev", "lead-dev"])
        self.assertTrue(all(box.outcome(m["id"], m["to"][0])["o"] == "delivered" for m in briefs))
        for name, term in terms.items():
            self.assertIn(f"started @{name}", out)
            sent = self.fake.sent(term)
            self.assertEqual(len(sent), 1)
            self.assertIn("one line saying `ready`", sent[0])
        newest = factory.saved_sessions(self.state_dir)[0]
        self.assertEqual({n: (e["term"], e["how"]) for n, e in newest.items()},
                         {n: (t, "new") for n, t in terms.items()})
        for name, term in terms.items():                               # the launch's model, for say's sessions
            self.assertEqual(self.hc.get(term)["labels"].get("factory.model"), newest[name]["model"])
        self.assertTrue(factory.read_team(self.state_dir)["up"])
        runs = self.fake.calls("terminal.run")
        self.assertTrue(all(not any(k.startswith("herdr.") for k in r["params"]["labels"]) for r in runs))
        self.assertTrue(self.fake.calls("doc.set"))
        before = len(self.mutations())
        code, out, _ = self.cmd(self.operator, "up")                   # running members are left alone
        self.assertEqual(len(self.member_terms()), 4)
        self.assertIn("already running: @lead-dev, @frontend-dev", out)
        self.assertEqual(len([m for m in self.log.read_box()[1].msgs.values() if m["kind"] == "brief"]), 4)
        self.assertEqual(sum(1 for c in self.mutations()[before:] if c["method"] == "terminal.run"), 2)
        code, unchanged, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 0, unchanged + err)
        self.assertNotIn(guide, unchanged)

    def test_the_exit_note_command_reaches_its_team_from_another_directory(self):
        """@reviewer on #234: the note's command carries --cwd and the team's checkout, so an operator that runs it
        from another directory recovers this team, not whatever checkout it stands in."""
        code, out, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 0, out + err)
        argv = shlex.split(factory.factory_command("up", "lead-dev"))       # the exit note's Run: command
        root = str(self.root.resolve())
        self.assertEqual((argv[:2], argv[2:4], argv[-2:]), (["python3", str(factory.SCRIPT)], ["up", "lead-dev"],
                                                              ["--cwd", root]))
        elsewhere = self.enterContext(tempfile.TemporaryDirectory())
        out, err = io.StringIO(), io.StringIO()
        with (contextlib.chdir(elsewhere), patch.dict(os.environ, {"HC_TERMINAL_ID": self.operator,
                                                                    "HC_BIN": self.hc.bin or factory.HC}),
              patch.object(factory, "HC", self.hc.bin or factory.HC),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            try:
                factory.main(argv[2:])
            except SystemExit as error:
                self.assertFalse(error.code, out.getvalue() + err.getvalue())
        self.assertIn("already running: @lead-dev", out.getvalue())
        for args in (("inbox", "--for", "operator"), ("brief", "--send", "pm"), ("status",), ("down", "a")):
            self.assertEqual(shlex.split(factory.factory_command(*args))[-2:], ["--cwd", root])   # the pending-inbox
        self.assertNotIn("--cwd", factory.factory_command("say", "operator"))    # and trust hints; say has none
        with patch.object(factory, "TEAM_ROOT", None):     # before any checkout is verified (resolve_team, team.json)
            self.assertTrue(factory.factory_command("up").endswith(" up --cwd <team checkout>"))

    def test_up_labels_are_written_after_doc_set(self):
        term = self.terminal("lead-dev")[0]
        self.hc.label(term, {"herdr.seen": "9"})
        code, out, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 0, out + err)
        doc, version = self.hc.doc_get()
        space, tab = factory.where(doc, term)
        calls = self.mutations()
        write = next(i for i, req in enumerate(calls) if req["method"] == "doc.set")
        label = next(i for i, req in enumerate(calls) if req["method"] == "terminal.label"
                     and "herdr.space" in req["params"]["labels"])
        self.assertGreater(label, write)
        self.assertEqual(calls[label]["params"]["labels"], {"herdr.space": space, "herdr.tab": tab})
        self.assertEqual(self.hc.get(term)["labels"]["herdr.seen"], "9")
        self.assertIsNone(factory.where(doc, self.operator))
        self.assertEqual(factory.read_team(self.state_dir)["layout"],
                         {"space": space, "tab": tab, "keeper": "keeper", "made_space": True})
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)
        self.assertEqual(self.hc.doc_get(), (doc, version))

    def test_up_names_only_the_operator_tab_and_moves_the_name_on_handoff(self):
        self.env.write_brief(formation({n: CATALOG_MEMBERS[n] for n in self.cfg.members},
                                       operator={"name": "coordinator"}))
        second = self.fake.add({}, "idle")
        old = {**LayoutTests.tab("old", LayoutTests.pane(self.operator)), "name": ""}
        new = {**LayoutTests.tab("new", LayoutTests.pane(second)), "name": ""}
        custom = {**LayoutTests.tab("custom", LayoutTests.pane("other")), "name": "3"}
        self.hc.doc_set({"spaces": [LayoutTests.space("qa", old, new, custom)]}, 0)
        self.hc.label(self.operator, {"herdr.space": "qa", "herdr.tab": "old"})
        self.hc.label(second, {"herdr.space": "qa", "herdr.tab": "new"})

        code, out, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 0, out + err)
        doc, version = self.hc.doc_get()
        tabs = doc["spaces"][0]["tabs"]
        self.assertEqual(tabs[:3], [{**old, "name": "coordinator"}, new, custom])
        self.assertEqual(tabs[3]["name"], "team")
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)
        self.assertEqual(self.hc.doc_get(), (doc, version))

        self.fake.finish(self.operator)
        code, out, err = self.cmd(second, "up", "lead-dev")
        self.assertEqual(code, 0, out + err)
        doc, _ = self.hc.doc_get()
        self.assertEqual(doc["spaces"][0]["tabs"], [old, {**new, "name": "coordinator"}, custom, tabs[3]])

    def test_up_keeps_a_shared_or_custom_named_operator_tab(self):
        for title, panes in (("", ("other",)), ("1", ()), ("owner work", ())):
            with self.subTest(title=title, panes=panes):
                tab = {**LayoutTests.tab("owner", *(LayoutTests.pane(term) for term in (self.operator, *panes))),
                       "name": title}
                doc, version = self.hc.doc_get()
                if not doc or not doc["spaces"]:
                    doc = {"spaces": [LayoutTests.space("qa", tab)]}
                else:
                    doc["spaces"][0]["tabs"][0] = tab
                self.hc.doc_set(doc, version)
                self.hc.label(self.operator, {"herdr.space": "qa", "herdr.tab": "owner"})
                code, out, err = self.cmd(self.operator, "up", "lead-dev")
                self.assertEqual(code, 0, out + err)
                self.assertEqual(self.hc.doc_get()[0]["spaces"][0]["tabs"][0], tab)

    def test_up_keeps_the_operator_title_after_another_pane_joins_its_tab(self):
        tab = {**LayoutTests.tab("owner", LayoutTests.pane(self.operator)), "name": ""}
        self.hc.doc_set({"spaces": [LayoutTests.space("qa", tab)]}, 0)
        self.hc.label(self.operator, {"herdr.space": "qa", "herdr.tab": "owner"})
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)
        doc, version = self.hc.doc_get()
        named = doc["spaces"][0]["tabs"][0]
        self.assertEqual(named["name"], "operator")
        named["root"]["children"].append(LayoutTests.pane("other"))
        version = self.hc.doc_set(doc, version)

        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)
        self.assertEqual(self.hc.doc_get(), (doc, version))
        self.assertEqual(factory.read_team(self.state_dir)["layout"]["operator_tab"],
                         {"id": "owner", "name": "operator"})

    def test_up_recovers_existing_ids_without_a_write_and_keeps_newly_proposed_ids_out(self):
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)
        layout = factory.read_team(self.state_dir)["layout"]
        _, version = self.hc.doc_get()
        factory.update_team(self.state_dir, layout={})
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)
        self.assertEqual(self.hc.doc_get()[1], version)
        self.assertEqual(factory.read_team(self.state_dir)["layout"]["tab"], layout["tab"])
        doc, version = self.hc.doc_get()
        tab = doc["spaces"][0]["tabs"][0]
        tab["id"] = "owner-tab"
        tab["root"]["children"].append(LayoutTests.pane(self.operator))
        self.hc.doc_set(doc, version)
        factory.update_team(self.state_dir, layout={})
        before = self.hc.doc_get()
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)
        self.assertEqual(factory.read_team(self.state_dir)["layout"], {})
        self.assertEqual(self.hc.doc_get(), before)

    def test_up_swaps_a_restarted_member_in_its_moved_pane_without_creating_a_space(self):
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)
        old = self.member_terms()["lead-dev"]
        doc, version = self.hc.doc_get()
        moved, keeper = factory.blocks(doc)[old], factory.blocks(doc)["keeper"]
        moved["size"] = {"weight": 2}
        owner_tab = LayoutTests.tab("owner-tab", moved, keeper, LayoutTests.pane(self.operator))
        doc = {"spaces": [LayoutTests.space("owner-space", owner_tab)]}
        self.hc.doc_set(doc, version)
        factory.update_team(self.state_dir, layout={})
        self.fake.finish(old)
        code, out, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 0, out + err)
        new = self.member_terms()["lead-dev"]
        self.assertNotEqual(new, old)
        doc, _ = self.hc.doc_get()
        self.assertEqual([space["id"] for space in doc["spaces"]], ["owner-space"])
        self.assertEqual(factory.blocks(doc)[new], {**moved, "content": {"terminal": new}})
        self.assertEqual(factory.where(doc, new), ("owner-space", "owner-tab"))
        labels = self.hc.get(new)["labels"]
        self.assertEqual((labels["herdr.space"], labels["herdr.tab"]), ("owner-space", "owner-tab"))
        self.assertNotIn("herdr.seen", labels)
        self.assertEqual(factory.read_team(self.state_dir)["layout"], {})

    def test_replaced_keeper_gets_its_old_pane(self):
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)
        doc, _ = self.hc.doc_get()
        old = factory.blocks(doc)["keeper"]
        replacement = self.terminal("keeper", kind="keeper")[0]
        with patch.object(factory, "ensure_keeper", return_value=replacement):
            self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)
        doc, _ = self.hc.doc_get()
        self.assertEqual(factory.blocks(doc)[replacement], {**old, "content": {"terminal": replacement}})
        self.assertEqual(factory.read_team(self.state_dir)["layout"]["keeper"], replacement)

    def test_layout_failure_does_not_change_up_exit_code_or_write_placement_labels(self):
        self.fake.doc_conflicts(factory.CAS_TRIES)
        code, out, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 0, out + err)
        self.assertIn("layout not updated (another client kept changing it)", err)
        self.assertFalse(any("herdr.space" in r["params"]["labels"] for r in self.fake.calls("terminal.label")))
        self.assertNotIn("layout", factory.read_team(self.state_dir))

    def test_layout_metadata_write_failure_is_only_a_warning(self):
        real = factory.update_team

        def update(state, **changes):
            if "layout" in changes:
                raise OSError("test metadata failure")
            return real(state, **changes)

        with patch.object(factory, "update_team", update):
            code, out, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 0, out + err)
        self.assertIn("layout placed, but team.json was not updated: test metadata failure", err)
        term = self.member_terms()["lead-dev"]
        self.assertIn(term, factory.blocks(self.hc.doc_get()[0]))
        self.assertNotIn("layout", factory.read_team(self.state_dir))
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)
        old = factory.read_team(self.state_dir)["layout"]
        with patch.object(factory, "update_team", update):
            code, out, err = self.cmd(self.operator, "down")
        self.assertEqual(code, 0, out + err)
        self.assertIn("layout updated, but team.json was not updated: test metadata failure", err)
        self.assertNotIn(term, factory.blocks(self.hc.doc_get()[0]))
        self.assertEqual(factory.read_team(self.state_dir)["layout"], old)

    def test_conflict_recomputes_the_winning_tab_and_keeps_an_owner_moved_pane(self):
        lead = self.terminal("lead-dev")[0]
        space = LayoutTests.space("a", LayoutTests.tab("first", LayoutTests.pane(lead)))
        self.hc.doc_set({"spaces": [space]}, 0)
        real_set = factory.Hc.doc_set
        changed = False

        def conflict(hc, doc, version):
            nonlocal changed
            if not changed:
                changed = True
                owner = LayoutTests.tab("moved-to", LayoutTests.pane(lead))
                real_set(hc, {"spaces": [LayoutTests.space("b", owner)]}, version)
            return real_set(hc, doc, version)

        with patch.object(factory.Hc, "doc_set", conflict):
            code, out, err = self.cmd(self.operator, "up", "reviewer")
        self.assertEqual(code, 0, out + err)
        doc, _ = self.hc.doc_get()
        reviewer = self.member_terms()["reviewer"]
        self.assertEqual(factory.where(doc, lead), ("b", "moved-to"))
        self.assertEqual(factory.where(doc, reviewer), ("b", "moved-to"))
        labels = self.hc.get(reviewer)["labels"]
        self.assertEqual((labels["herdr.space"], labels["herdr.tab"]), ("b", "moved-to"))
        self.assertEqual(factory.read_team(self.state_dir)["layout"]["space"], "b")
        self.assertNotIn("herdr.tab", self.hc.get(lead)["labels"])  # an existing pane was left alone

    def test_up_refuses_before_changing_anything(self):
        member = self.terminal("lead-dev")[0]
        quiet = self.fake.add({}, None)
        other = self.fake.add({"factory.team": "elsewhere", "factory.kind": "member", "factory.member": "x"}, "idle")
        for caller, reason in ((None, "run the operator inside an hc terminal"),
                               (member, "run up from the operator's pane, not a member's"),
                               (quiet, "reports no agent status to hc"),
                               (other, "of team elsewhere")):
            with self.subTest(reason=reason):
                before = len(self.mutations())
                code, _, err = self.cmd(caller, "up")
                self.assertEqual(code, 2)
                self.assertIn(reason, err)
                self.assertEqual(self.mutations()[before:], [])
        reachable = self.terminal("operator", kind="operator", status="working")[0]
        code, _, err = self.cmd(self.operator, "up")
        self.assertEqual(code, 2)
        self.assertIn(f"@operator is running in {reachable}; use that pane", err)
        self.assertEqual(self.hc.get(reachable)["labels"]["factory.kind"], "operator")

    def test_up_is_one_at_a_time(self):
        lock = factory.lifecycle_lock(self.state_dir)
        self.addCleanup(os.close, lock)
        code, _, err = self.cmd(self.operator, "up")
        self.assertEqual(code, 2)
        self.assertIn("another up, down or brief --send is running for this team", err)
        self.assertFalse(self.fake.calls("terminal.run"))

    def test_a_failed_preflight_changes_nothing(self):
        self.env.write_brief(formation({**{n: CATALOG_MEMBERS[n] for n in ("lead-dev", "reviewer")},
                                        "pm": {"harness": "pi", "model": "z-ai/glm-9"}}))
        before = len(self.mutations())
        code, out, _ = self.cmd(self.operator, "up")
        self.assertEqual(code, 2)
        self.assertIn("pi has no model z-ai/glm-9 configured", out)
        self.assertEqual(self.mutations()[before:], [])

    def test_a_gone_member_gets_a_new_terminal_before_its_old_record_goes(self):
        old = self.terminal("lead-dev")[0]
        self.briefed("lead-dev", old)
        self.fake.finish(old, exit_code=1)
        code, out, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 0, out + err)
        self.assertIn("@lead-dev interrupted: exited (code 1) (state unknown). Last message to it: #1", out)
        calls = [(c["method"], c["params"].get("terminal")) for c in self.mutations()]
        run, rm = calls.index(("terminal.run", None)), calls.index(("terminal.rm", old))
        self.assertLess(run, rm)
        self.assertIn("starts in a new conversation: none was recorded for it", out)

    def test_a_brief_still_in_flight_points_to_status_not_a_second_send(self):
        with patch.object(factory, "wait_briefs", return_value={"lead-dev": {"o": "queued", "why": "waiting"}}):
            code, out, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 3)
        self.assertIn("is still queued (waiting); the keeper delivers it when it can. Run " + CMD("status") + ".", out)
        self.assertEqual((out + err).count(CMD("status")), 1)
        self.assertNotIn("brief --send", out + err)

    def test_up_with_everyone_running_still_starts_the_keeper(self):
        self.cmd(self.operator, "up", "lead-dev")
        calls = []
        with patch.object(factory, "ensure_keeper", lambda *args, **kwargs: calls.append(kwargs) or "keeper"):
            code, out, _ = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 0)
        self.assertEqual(calls, [{"force": True}])

    def test_up_never_asks_for_a_second_brief_when_storage_or_outcome_is_unknown(self):
        with patch.object(factory.Log, "add", side_effect=OSError("disk gone")):
            code, _, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 3)
        self.assertIn("its brief may be stored: disk gone", err)
        self.assertNotIn("brief --send", err)
        with patch.object(factory, "wait_briefs", return_value={"reviewer": OSError("cannot read")}):
            code, _, err = self.cmd(self.operator, "up", "reviewer")
        self.assertEqual(code, 3)
        self.assertIn("is stored; its outcome could not be read (cannot read). Then run: " + CMD("status"), err)

    def test_an_unrecorded_stop_is_finished_by_the_next_down_and_blocks_up(self):
        self.cmd(self.operator, "up", "lead-dev")
        term = self.member_terms()["lead-dev"]
        with patch.object(factory, "mark_stopped", side_effect=OSError("no space")):
            code, out, _ = self.cmd(self.operator, "down", "lead-dev")
        self.assertEqual(code, 1)
        self.assertIn(f"its record {term} is kept. Run {CMD('down', 'lead-dev')} again.", out)
        code, _, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 2)
        self.assertIn(f"the last stop of @lead-dev was not recorded; run {CMD('down', 'lead-dev')} first", err)
        code, out, err = self.cmd(self.operator, "down", "lead-dev")
        self.assertEqual(code, 0, out + err)
        self.assertIn("stopped @lead-dev (was stopped)", out)
        self.assertEqual(factory.read_team(self.state_dir)["stopped"], [term])
        self.assertNotIn(term, [r["address"] for r in self.hc.list(self.team)])
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)

    def test_a_record_that_cannot_be_removed_still_sweeps_and_exits_1(self):
        self.cmd(self.operator, "up", "lead-dev")
        self.log.add("pm", ["lead-dev"], "for later")

        def refuse(hc, term):
            raise factory.HcError("live", "still there")
        with patch.object(factory.Hc, "rm", refuse):
            code, out, _ = self.cmd(self.operator, "down", "lead-dev")
        self.assertEqual(code, 1)
        self.assertIn("could not be removed (", out)
        self.assertIn("stopped @lead-dev (was idle); 1 queued messages dropped", out)

    def test_a_failed_sweep_keeps_the_records_so_up_waits(self):
        self.cmd(self.operator, "up", "lead-dev")
        term = self.member_terms()["lead-dev"]
        ident = self.add("lead-dev", "for later")
        with patch.object(factory.Log, "drop_queued", side_effect=OSError("disk full")):
            code, out, _ = self.cmd(self.operator, "down", "lead-dev")
        self.assertEqual(code, 1)
        self.assertIn(f"their records are kept. Run {CMD('down', 'lead-dev')} again.", out)
        self.assertIn(term, [r["address"] for r in self.hc.list(self.team)])
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 2)          # no replacement yet
        code, out, err = self.cmd(self.operator, "down", "lead-dev")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.outcome(ident)["o"], "dropped")
        self.assertNotIn(term, [r["address"] for r in self.hc.list(self.team)])
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)
        self.assertFalse(any("for later" in text for text in self.fake.sent(self.member_terms()["lead-dev"])))

    def test_a_fresh_launch_never_falls_back_to_the_old_conversation(self):
        old = self.terminal("lead-dev")[0]
        factory.record_session(self.cfg, self.state_dir, "lead-dev", old, {"CODEX_THREAD_ID": "old-conversation"})
        self.fake.finish(old)
        with patch.object(factory, "wait_briefs", return_value={"lead-dev": {"o": "queued", "why": "waiting"}}):
            code, out, _ = self.cmd(self.operator, "up", "lead-dev", "--fresh")
        self.assertEqual(code, 3)                                      # its brief is still in flight
        self.assertIn("ready or pickup report before assigning them work", out)
        new = self.member_terms()["lead-dev"]
        self.deliver()                                                 # delivered after up gave up waiting
        self.fake.finish(new)                                          # and it ends before any say
        entry = factory.saved_sessions(self.state_dir)[0]["lead-dev"]
        self.assertEqual((entry["term"], entry["how"], entry["value"]), (new, "new", None))
        m = factory.plan(self.cfg, "lead-dev", self.state_dir)
        self.assertFalse(factory.session_plan(m, self.state_dir, entry, fresh=False)["resume"])

    def test_a_fresh_launch_that_cannot_be_recorded_is_stopped(self):
        old = self.terminal("lead-dev")[0]
        factory.record_session(self.cfg, self.state_dir, "lead-dev", old, {"CODEX_THREAD_ID": "old-conversation"})
        self.fake.finish(old)
        with patch.object(factory, "launch_entry", side_effect=OSError("disk full")):
            code, _, err = self.cmd(self.operator, "up", "lead-dev", "--fresh")
        self.assertEqual(code, 3)
        self.assertIn("its fresh launch could not be recorded (disk full), so up stopped it", err)
        self.assertIn("then " + CMD("up", "lead-dev", "--fresh"), err)                # the retry stays fresh
        self.assertEqual(self.member_terms(), {})                               # nothing runs unrecorded
        self.assertIn(old, [r["address"] for r in self.hc.list(self.team)])     # the old record stays
        self.assertFalse([m for m in self.log.read_box()[1].msgs.values() if m["kind"] == "brief"])

    def test_the_launch_entry_gives_way_to_say_in_either_order(self):
        m = {**factory.plan(self.cfg, "frontend-dev", self.state_dir), "model": "claude-opus-5-5"}
        for order in ("say first", "say after"):
            with self.subTest(order=order):
                term = f"t-{order[4:9]}"
                factory.launch_entry(self.state_dir, m, term, "new", None)            # at its start
                if order == "say first":
                    factory.record_session(self.cfg, self.state_dir, "frontend-dev", term,
                                           {"CLAUDE_CODE_SESSION_ID": "from-say"})
                factory.launch_entry(self.state_dir, m, term, "id", "assigned-1")       # at its delivery
                if order == "say after":
                    factory.record_session(self.cfg, self.state_dir, "frontend-dev", term,
                                           {"CLAUDE_CODE_SESSION_ID": "from-say"})
                entry = factory.saved_sessions(self.state_dir)[0]["frontend-dev"]
                self.assertEqual((entry["term"], entry["how"], entry["value"]), (term, "env", "from-say"))
        factory.launch_entry(self.state_dir, m, "t-plain", "new", None)
        factory.launch_entry(self.state_dir, m, "t-plain", "id", "assigned-2")          # no say: the ID wins
        factory.launch_entry(self.state_dir, m, "t-plain", "id", "assigned-2")          # and is not repeated
        factory.launch_entry(self.state_dir, m, "t-plain", "new", None)                 # nor undone by a late new
        lines = (self.state_dir / factory.SESSIONS).read_text().splitlines()
        self.assertEqual(sum('"assigned-2"' in line for line in lines), 1)
        self.assertEqual(factory.saved_sessions(self.state_dir)[0]["frontend-dev"]["value"], "assigned-2")

    def test_brief_send_does_not_wait_for_a_missing_keeper(self):
        self.cmd(self.operator, "up", "lead-dev")
        with patch.object(factory, "ensure_keeper", side_effect=factory.Problem("no keeper", "fix")), \
                patch.object(factory, "wait_briefs", wraps=self.wait_briefs) as waited:
            code, _, err = self.cmd(self.operator, "brief", "--send", "lead-dev")
        self.assertEqual(code, 1)
        self.assertIn("the keeper could not be checked (no keeper)", err)
        self.assertEqual(waited.call_args.args[3], waited.call_args.args[4])
        self.assertLessEqual(waited.call_args.args[3], time.monotonic())

    def test_agy_trust_recovery_checks_settings_before_briefing(self):
        self.assertEqual(factory.TABLE["agy"]["dialogs"], [["Do you trust the contents of this project?", []]])
        self.env.write_brief(formation({"pm": {"harness": "agy"}}))
        self.fake.on_run("pm", status="idle", screen="Do you trust the contents of this project?")
        code, out, err = self.cmd(self.operator, "up")
        self.assertEqual(code, 3, out + err)
        term = self.member_terms()["pm"]
        code, retry, retry_err = self.cmd(self.operator, "brief", "--send", "pm")
        self.assertEqual(code, 1, retry + retry_err)
        brief = CMD("brief", "--send", "pm")
        handoff = (f"ask the owner to answer the trust prompt in {term}. Do not press keys there. "
                   "After the owner answers, compare agy's trustedWorkspaces with the backup and restore missing "
                   "entries, keeping the new entry. See [the Launch guide]"
                   "(https://github.com/pkieltyka/factory/blob/master/docs/getting-started.md#launch). Then run ")
        for output in (err, retry):
            self.assertIn(handoff + brief, output)
            self.assertEqual(output.count(brief), 1)
        self.assertFalse(self.fake.calls("terminal.keys"))
        self.assertFalse([m for m in self.log.read_box()[1].msgs.values() if m["kind"] == "brief"])

    def test_a_codex_trust_prompt_waits_for_the_owner_even_during_brief_retry(self):
        self.assertEqual(factory.TABLE["codex"]["dialogs"], [["Trust and continue", []]])
        self.fake.on_run("lead-dev", status=None, screen="Folder access\n1. Trust and continue")
        with patch.dict(os.environ, CODEX_HOME=str(self.env.home / ".codex")):
            code, _, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 3, err)
        term = self.member_terms()["lead-dev"]
        brief = CMD("brief", "--send", "lead-dev")
        handoff = (f"ask the owner to answer the trust prompt in {term}. Do not press keys there. "
                   f"After the owner answers, run {brief}")
        self.assertIn(handoff, err)
        self.assertEqual(err.count(brief), 1)
        code, out, _ = self.cmd(self.operator, "brief", "--send", "lead-dev")
        self.assertEqual(code, 1, out)
        self.assertIn(handoff, out)
        self.assertNotIn("trustedWorkspaces", err + out)
        self.assertNotIn("getting-started.md#launch", err + out)
        self.assertFalse(self.fake.calls("terminal.keys"))
        self.assertFalse(self.log.read_box()[1].msgs)

    def test_codex_launch_trust_survives_down_up_and_fresh_transitions(self):
        subprocess.run([GIT, "-C", str(self.root), "init", "-q"], capture_output=True, check=True)
        with patch.dict(os.environ, CODEX_HOME=str(self.env.home / ".codex")), \
                patch.object(factory, "CODEX_SYSTEM_DIR", self.env.root / "system"):
            for permission in ("guarded", "full"):
                self.env.write_brief(formation({
                    "lead-dev": {"harness": "codex", "model": self.cfg.members["lead-dev"]["model"],
                                 "permissions": permission}}))
                for options, resume in (([], False), ([], True), (["--fresh"], False)):
                    with self.subTest(permission=permission, options=options, resume=resume):
                        code, out, err = self.cmd(self.operator, "up", "lead-dev", *options)
                        self.assertEqual(code, 0, out + err)
                        request = self.fake.calls("terminal.run")[-1]["params"]
                        argv = request["argv"]
                        self.assertEqual(argv[1:3] == ["resume", "thread-a"], resume)
                        self.assertIn("--approve-for-me" if permission == "guarded"
                                      else "--dangerously-bypass-approvals-and-sandbox", argv)
                        self.assertEqual(request["env"]["CODEX_HOME"], str(self.env.home / ".codex"))
                        value, = [arg for arg in argv if arg.startswith("projects=")]
                        self.assertEqual(tomllib.loads(value), {
                            "projects": {str(self.root): {"trust_level": "trusted"}}})
                        term = self.member_terms()["lead-dev"]
                        factory.record_session(self.cfg, self.state_dir, "lead-dev", term,
                                               {"CODEX_THREAD_ID": "thread-a"})
                        code, out, err = self.cmd(self.operator, "down", "lead-dev")
                        self.assertEqual(code, 0, out + err)
                (self.state_dir / factory.SESSIONS).unlink()

    def test_a_resume_that_exits_is_retried_fresh_once(self):
        old = self.terminal("lead-dev")[0]
        factory.record_session(self.cfg, self.state_dir, "lead-dev", old, {"CODEX_THREAD_ID": "thread-a"})
        self.fake.finish(old)
        results = iter([{"lead-dev": "exited (code 1): no such session"}, {"lead-dev": None}])
        with patch.object(factory, "await_ready", lambda *args, **kwargs: next(results)):
            code, out, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 0, out + err)
        self.assertIn("its saved conversation could not be resumed (exited (code 1): no such session); starting fresh",
                      out)
        first, second = [c["params"]["argv"] for c in self.fake.calls("terminal.run")]
        self.assertEqual(first[1:3], ["resume", "thread-a"])
        self.assertNotIn("resume", second)
        self.assertEqual(len(self.member_terms()), 1)
        edits = [c["params"]["value"] for c in self.fake.calls("doc.set")]
        original, fresh = (next(p for p in factory.blocks(doc).values() if p["title"] == "@lead-dev")
                           for doc in edits)
        self.assertEqual(fresh["id"], original["id"])
        self.assertNotEqual(fresh["content"]["terminal"], original["content"]["terminal"])

    def test_members_already_running_hear_who_joined(self):
        lead = self.terminal("lead-dev")[0]
        self.briefed("lead-dev", lead)
        code, out, err = self.cmd(self.operator, "up", "reviewer")
        self.assertEqual(code, 0, out + err)
        news = [m for m in self.log.read_box()[1].msgs.values() if m.get("text", "").startswith("Joined the team:")]
        self.assertEqual([m["to"] for m in news], [["lead-dev"]])
        self.assertIn("reviewer (reviewer, Codex gpt-6-luna)", news[0]["text"])

    def launch_fact(self, terminal, how, value, *, fresh=True, harness="claude", model=None):
        raw = json.dumps({"how": how, "value": value, "fresh": fresh, "harness": harness, "model": model})
        self.hc.label(terminal, {"factory.launch": raw})

    def test_late_briefed_member_that_exited_keeps_its_conversation(self):
        folder = factory.session_folder(self.state_dir, {"name": "pm", "harness": "pi"})
        with patch.dict(factory.TABLE["pi"], session="dir"):
            with patch.object(factory, "wait_briefs", return_value={"pm": {"o": "queued", "why": "waiting"}}):
                self.assertEqual(self.cmd(self.operator, "up", "pm")[0], 3)
            old = self.member_terms()["pm"]
            self.assertEqual(factory.saved_sessions(self.state_dir)[0]["pm"]["how"], "new")
            self.deliver()
            self.fake.finish(old)
            code, out, err = self.cmd(self.operator, "up", "pm")
        self.assertEqual(code, 0, out + err)
        self.assertIn("resumed @pm", out)
        self.assertIn("ready or pickup report before assigning them work", out)
        self.assertIn("--continue", self.fake.calls("terminal.run")[-1]["params"]["argv"])
        new = self.member_terms()["pm"]
        entry = factory.saved_sessions(self.state_dir)[0]["pm"]
        self.assertEqual((entry["term"], entry["how"], entry["value"]), (new, "dir", str(folder)))
        self.assertFalse(self.hc.get(new)["labels"].get("factory.launch"))

    def test_a_fresh_launch_without_a_journal_entry_blocks_an_older_resume(self):
        lead = self.terminal("lead-dev")[0]
        factory.record_session(self.cfg, self.state_dir, "lead-dev", "previous", {"CODEX_THREAD_ID": "old-id"})
        self.launch_fact(lead, "new", None, harness="codex")
        self.fake.finish(lead)
        code, out, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 0, out + err)
        self.assertIn("none was recorded for it", out)
        self.assertNotIn("resume", self.fake.calls("terminal.run")[-1]["params"]["argv"])

    def test_up_does_not_restart_a_member_whose_launch_cannot_be_saved(self):
        term = self.terminal("lead-dev")[0]
        self.launch_fact(term, "id", "old-id", harness="codex")
        self.briefed("lead-dev", term)
        self.fake.finish(term)
        with patch.object(factory, "launch_entry", side_effect=OSError("no space")):
            code, out, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 3, out + err)
        self.assertIn("conversation could not be saved (no space); not restarted", err)
        self.assertFalse(self.fake.calls("terminal.run"))
        self.assertTrue(self.hc.get(term)["labels"]["factory.launch"])
        code, out, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 0, out + err)
        self.assertIn("resumed @lead-dev", out)
        self.assertEqual(self.fake.calls("terminal.run")[-1]["params"]["argv"][1:3], ["resume", "old-id"])

    def test_rebrief_saves_the_original_model_and_preserves_a_ready_line_session(self):
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)
        term = self.terminal("frontend-dev")[0]
        for from_say in (False, True):
            with self.subTest(from_say=from_say):
                self.launch_fact(term, "id", "from-launch", harness="claude", model=None)
                if from_say:
                    factory.record_session(self.cfg, self.state_dir, "frontend-dev", term,
                                           {"CLAUDE_CODE_SESSION_ID": "from-say"})
                code, out, err = self.cmd(self.operator, "brief", "--send", "frontend-dev")
                self.assertEqual(code, 0, out + err)
                entry = factory.saved_sessions(self.state_dir)[0]["frontend-dev"]
                self.assertEqual(entry["value"], "from-say" if from_say else "from-launch")
                if not from_say:
                    self.assertIsNone(entry["model"])
                    self.assertEqual(entry["harness"], "claude")
                self.assertFalse(self.hc.get(term)["labels"].get("factory.launch"))

    def test_launch_fact_does_not_follow_a_formation_change(self):
        lead = self.terminal("lead-dev")[0]
        self.launch_fact(lead, "id", "claude-id", model="claude-opus-5-5")
        self.briefed("lead-dev", lead)
        code, out, err = self.cmd(self.operator, "up", "lead-dev")  # no launches needed
        self.assertEqual(code, 0, out + err)
        entry = factory.saved_sessions(self.state_dir)[0]["lead-dev"]
        m = factory.plan(self.cfg, "lead-dev", self.state_dir)
        self.assertIn("saved conversation is for claude claude-opus-5-5",
                      factory.session_plan(m, self.state_dir, entry, False)["notice"])
        self.launch_fact(lead, "dir", str(self.root), harness="pi", model="openai/gpt-6-astra")
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)
        entry = factory.saved_sessions(self.state_dir)[0]["lead-dev"]
        with patch.dict(factory.TABLE["pi"], session="dir", resume_model="provider"):
            m = {**m, "harness": "pi", "model": "deepseek/some-model"}
            self.assertIn("saved conversation is for pi openai/gpt-6-astra",
                          factory.session_plan(m, self.state_dir, entry, False)["notice"])

    def test_down_preserves_live_or_finished_members_whose_launch_cannot_be_saved(self):
        for finished in (False, True):
            with self.subTest(finished=finished):
                self.assertEqual(self.cmd(self.operator, "up", "lead-dev", "reviewer")[0], 0)
                term = self.member_terms()["lead-dev"]
                self.launch_fact(term, "id", "assigned", harness="codex")
                if finished:
                    self.fake.finish(term)
                with patch.object(factory, "launch_entry", side_effect=OSError("no space")):
                    code, out, err = self.cmd(self.operator, "down")
                self.assertEqual(code, 1, out + err)
                self.assertIn("@lead-dev's record kept" if finished else "@lead-dev left running", out)
                self.assertIn("stopped @reviewer", out)
                self.assertTrue(self.hc.get(term)["labels"]["factory.launch"])
                self.assertEqual(self.cmd(self.operator, "down")[0], 0)
                self.assertEqual(factory.saved_sessions(self.state_dir)[0]["lead-dev"]["value"], "assigned")

    def test_malformed_or_unclearable_launch_label_is_only_a_warning(self):
        lead = self.terminal("lead-dev")[0]
        self.hc.label(lead, {"factory.launch": '{"how":"new","fresh":true,"harness":"codex","value":null}'})
        code, out, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 0, out + err)
        self.assertIn("malformed factory.launch label", err)
        self.launch_fact(lead, "new", None, harness="codex")
        label = factory.Hc.label

        def refuse_clear(hc, address, labels):
            if labels == {"factory.launch": ""}:
                raise factory.HcDown("terminal.label", "test")
            return label(hc, address, labels)

        with patch.object(factory.Hc, "label", refuse_clear):
            code, out, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 0, out + err)
        self.assertIn("launch label could not be cleared", err)
        data = (self.state_dir / factory.SESSIONS).read_bytes()
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)
        self.assertEqual((self.state_dir / factory.SESSIONS).read_bytes(), data)
        self.assertFalse(self.hc.get(lead)["labels"].get("factory.launch"))

    def test_cold_up_lists_undelivered_files_and_warm_up_leaves_them_alone(self):
        folder = self.state_dir / "messages" / "pm"
        folder.mkdir(parents=True)
        delivered, pending = folder / "lead-dev-done-1.md", folder / "lead-dev-later-2.md"
        delivered.write_text("done")
        pending.write_text("later")
        ident = self.add("lead-dev", "done", file=str(delivered))
        box = self.log.read_box()[1]
        self.log.out(box, ident, "lead-dev", "sending", term="old")
        self.log.out(box, ident, "lead-dev", "delivered", term="old", started=True, turn=1)
        self.add("lead-dev", "later", file=str(pending))
        code, out, err = self.cmd(self.operator, "up", "reviewer")
        self.assertEqual(code, 0, out + err)
        self.assertIn(str(pending), out)
        self.assertNotIn(str(delivered), out)
        self.assertTrue(pending.exists())
        self.assertFalse(delivered.exists())
        code, out, err = self.cmd(self.operator, "up", "reviewer")
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("leftover message file", out)

    def test_down_records_the_stop_then_removes_and_drops(self):
        self.cmd(self.operator, "up", "lead-dev")
        term = self.member_terms()["lead-dev"]
        self.log.add("pm", ["lead-dev"], "for later")
        before = len(self.mutations())
        code, out, err = self.cmd(self.operator, "down")
        self.assertEqual(code, 0, out + err)
        self.assertIn("stopped @lead-dev (was idle); 1 queued messages dropped", out)
        self.assertIn("@reviewer was not running", out)
        self.assertIn(f"run {CMD('up')} to bring members back", out)
        calls = [(c["method"], c["params"].get("labels")) for c in self.mutations()[before:]
                 if c["params"].get("terminal") == term]
        self.assertEqual(calls, [("terminal.label", {"factory.down": "1"}), ("terminal.kill", None),
                                 ("terminal.rm", None)])
        team = factory.read_team(self.state_dir)
        self.assertEqual((team["stopped"], team["up"]), ([term], False))
        _, box = self.log.read_box()
        late = max(box.msgs)
        self.assertEqual(box.outcome(late, "lead-dev"), {**box.outcome(late, "lead-dev"), "o": "dropped",
                                                          "why": "stopped by down"})

    def test_down_refuses_or_stops_nobody(self):
        self.cmd(self.operator, "up", "lead-dev")
        member = self.member_terms()["lead-dev"]
        code, _, err = self.cmd(member, "down")
        self.assertEqual(code, 2)
        self.assertIn("run down from the operator's pane", err)
        with patch.object(factory, "sessions_writable", return_value="No space left on device"):
            code, out, _ = self.cmd(self.operator, "down")
        self.assertEqual(code, 1)
        self.assertIn("sessions cannot be saved (No space left on device): members left running", out)
        self.assertEqual(self.member_terms(), {"lead-dev": member})

    def test_down_keeps_the_keeper_pane_until_the_last_member(self):
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev", "reviewer")[0], 0)
        terms = self.member_terms()
        self.assertEqual(self.cmd(self.operator, "down", "lead-dev")[0], 0)
        doc, _ = self.hc.doc_get()
        self.assertEqual(set(factory.blocks(doc)), {"keeper", terms["reviewer"]})
        self.assertTrue(factory.read_team(self.state_dir)["up"])
        self.assertEqual(self.cmd(self.operator, "down", "reviewer")[0], 0)
        self.assertEqual(self.hc.doc_get()[0], {"spaces": []})
        self.assertEqual(factory.read_team(self.state_dir)["layout"], {"made_space": False})

    def test_last_down_removes_the_saved_keeper_pane_after_a_headless_replacement(self):
        owner = LayoutTests.space("owner", LayoutTests.tab("home", LayoutTests.pane(self.operator)))
        self.hc.doc_set({"spaces": [owner]}, 0)
        self.hc.label(self.operator, {"herdr.space": "owner", "herdr.tab": "home", "herdr.seen": "7"})
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)
        replacement = self.terminal("keeper", kind="keeper")[0]
        self.assertNotIn(replacement, factory.blocks(self.hc.doc_get()[0]))
        code, out, err = self.cmd(self.operator, "down")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.hc.doc_get()[0], {"spaces": [owner]})
        self.assertEqual(factory.read_team(self.state_dir)["layout"], {"space": "owner", "made_space": False})
        self.assertEqual(self.hc.get(self.operator)["labels"]["herdr.seen"], "7")

    def test_layout_failure_does_not_change_down_exit_code(self):
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)
        original = self.hc.doc_get()
        self.fake.doc_conflicts(factory.CAS_TRIES)
        code, out, err = self.cmd(self.operator, "down")
        self.assertEqual(code, 0, out + err)
        self.assertIn("close the panes of @lead-dev in your client", err)
        self.assertEqual(self.hc.doc_get()[0], original[0])
        self.assertFalse(factory.read_team(self.state_dir)["up"])

    def test_status_shows_the_team(self):
        self.cmd(self.operator, "up", "lead-dev", "reviewer")
        reviewer = self.member_terms()["reviewer"]
        self.fake.finish(reviewer, exit_code=1)
        self.log.add("lead-dev", ["operator"], "a report")
        code, out, err = self.cmd(self.operator, "status")
        self.assertEqual(code, 0, out + err)
        lines = out.splitlines()
        self.assertEqual(lines[0], f"factory {factory.VERSION} ({factory.SCRIPT}), hc 0.1.20, team {self.team}")
        self.assertRegex(out, r"@lead-dev +lead-dev +codex +gpt-6-astra +high +idle +0 +t\d+")
        self.assertRegex(out, rf"@reviewer +reviewer +codex +gpt-6-luna +high +gone +{reviewer}")
        self.assertIn("@operator's row is from factory.toml; Factory cannot see what its pane runs.\n", out)   # #277
        self.assertIn("@reviewer interrupted: exited (code 1)", out)
        self.assertIn("pending: @operator 1", out)
        self.assertIn("read them with: " + CMD("inbox", "--for", "operator"), out)
        self.assertIn("keeper: starting (keeper)\n", out)                  # placed, no heartbeat yet
        self.assertIn("operator: reachable", out)
        self.assertIn(f"@reviewer gone: run `{CMD('up', 'reviewer')}` to bring them back.", out)

    def test_brief_previews_offline_with_placeholders(self):
        with patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.env.root / "elsewhere")}):
            code, out, err = self.cmd(None, "brief", "reviewer")
        self.assertEqual(code, 0, err)
        self.assertIn("paths are final after " + CMD("up"), err)
        self.assertIn("<state>/messages/reviewer/FILENAME", out)
        self.assertIn("<state>/reviewer.md", out)
        code, out, err = self.cmd(None, "brief", "reviewer")             # the team's state exists: real paths
        self.assertNotIn("paths are final", err)
        self.assertIn(str(self.state_dir / "messages" / "reviewer"), out)

    def test_status_reports_unplaced_terminals_and_an_unconfirmed_brief(self):
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)
        reviewer = self.terminal("reviewer")[0]
        starting = self.terminal("frontend-dev", status=None)[0]
        code, out, err = self.cmd(self.operator, "status")
        self.assertEqual(code, 0, err)
        self.assertIn(f"no pane: @frontend-dev, @reviewer (run {CMD('up')})", out)
        self.assertIn("@reviewer has no confirmed brief: run " + CMD("brief", "--send", "reviewer"), out)
        self.assertNotIn("@frontend-dev has no confirmed brief", out)
        self.assertNotIn("@lead-dev has no confirmed brief", out)
        self.assertIsNone(factory.where(self.hc.doc_get()[0], reviewer))
        self.assertIsNone(factory.where(self.hc.doc_get()[0], starting))
        with patch.object(factory, "ensure_keeper", return_value="replacement"):
            code, out, err = self.cmd(self.operator, "status")
        self.assertEqual(code, 0, err)
        self.assertIn(f"keeper: starting (replacement), no pane (run {CMD('up')})", out)

    def test_status_survives_a_malformed_doc_and_a_damaged_log(self):
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)
        self.terminal("reviewer")
        self.hc.doc_set({"unexpected": []}, self.hc.doc_get()[1])
        with self.log.path.open("ab") as f:
            f.write(b"invalid\n")
        code, out, err = self.cmd(self.operator, "status")
        self.assertEqual(code, 0, out + err)
        self.assertIn("message log needs repair:", out)
        self.assertNotIn("no pane", out)
        self.assertNotIn("has no confirmed brief", out)

    def test_gone_member_gets_the_up_hint_instead_of_a_brief_hint(self):
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)
        term = self.terminal("reviewer")[0]
        self.fake.set_status(term, None)                      # the terminal survives, but its harness is gone
        code, out, err = self.cmd(self.operator, "status")
        self.assertEqual(code, 0, out + err)
        self.assertIn(f"@reviewer gone: run `{CMD('up', 'reviewer')}`", out)
        self.assertNotIn("brief --send reviewer", out)

    def test_brief_send_reaches_a_replacement_resting_in_done(self):
        """Claude Code member case 8 at 97afeec: the replacement answered its unconfirmed brief and rested in done,
        and brief --send refused it because only idle counted as ready. A dialog still stops it, and up's own
        launch still waits for idle."""
        self.cmd(self.operator, "up", "lead-dev")
        term = self.terminal("reviewer")[0]
        self.fake.set_status(term, "working")
        self.fake.set_status(term, "done")                    # it took a turn, and the owner has not looked
        code, out, err = self.cmd(self.operator, "brief", "--send", "reviewer")
        self.assertEqual(code, 0, out + err)
        self.assertIn("mention any work you have already picked up", self.fake.sent(term)[-1])
        record = {"address": term}
        clock = types.SimpleNamespace(t=0.0)
        clock.monotonic = lambda: clock.t
        clock.sleep = lambda s: setattr(clock, "t", clock.t + s)
        hc = types.SimpleNamespace(get=lambda a: {"state": "live", "status": {"state": "done"}},
                                   read=lambda a: "", keys=lambda a, k: None)
        self.assertEqual(factory.await_ready(hc, {"x": (record, {})}, timeout=1, clock=clock),
                         {"x": "not ready after 1 s (done)"})
        self.assertEqual(factory.await_ready(hc, {"x": (record, {})}, timeout=1, clock=clock, ready=("idle", "done")),
                         {"x": None})
        hc.read = lambda a: "Do you trust the contents of this project?"
        profile = {"dialogs": [["Do you trust the contents of this project?", []]]}
        self.assertIn(f"ask the owner to answer the trust prompt in {term}",
                      factory.await_ready(hc, {"x": (record, profile)}, timeout=1, clock=clock,
                                          ready=("idle", "done"))["x"])

    def test_brief_send_closes_by_whether_the_terminal_was_briefed(self):
        self.cmd(self.operator, "up", "lead-dev")
        unbriefed = self.terminal("reviewer")[0]
        code, out, err = self.cmd(self.operator, "brief", "--send", "lead-dev", "reviewer")
        self.assertEqual(code, 0, out + err)
        lead = self.member_terms()["lead-dev"]
        self.assertTrue(self.fake.sent(lead)[-1].rstrip().endswith("No reply needed."))
        self.assertIn("mention any work you have already picked up", self.fake.sent(unbriefed)[-1])
        self.assertIn("Send operator one line saying `ready`", self.fake.sent(unbriefed)[-1])
        self.assertNotIn("Send @operator", self.fake.sent(unbriefed)[-1])
        code, _, err = self.cmd(self.operator, "brief", "--send", "pm")
        self.assertEqual(code, 2)
        self.assertIn("not running: @pm", err)

    def test_status_and_brief_send_keep_a_pending_first_brief(self):
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)
        term = self.terminal("reviewer")[0]
        first, _, _ = self.log.add("operator", ["reviewer"], "original startup brief", kind="brief")
        for pending in ("queued (waiting)", "sending"):
            with self.subTest(pending=pending):
                if pending == "sending":
                    self.keeper.tick()                         # the original worker has not typed anything yet
                    self.assertEqual(len(self.jobs), 1)
                before = self.log.path.read_bytes()
                code, out, err = self.cmd(self.operator, "status")
                self.assertEqual(code, 0, out + err)
                self.assertIn(f"@reviewer: first brief {first} is still {pending}", out)
                self.assertNotIn("brief --send reviewer", out)
                code, out, err = self.cmd(self.operator, "brief", "--send", "reviewer")
                self.assertEqual(code, 1, out + err)
                self.assertIn(f"@reviewer: first brief {first} is still {pending}", out)
                self.assertEqual(self.log.path.read_bytes(), before)
                self.assertFalse(self.fake.sent(term))
        self.deliver()
        self.assertEqual(self.outcome(first, "reviewer")["o"], "delivered")
        self.assertEqual(len(self.fake.sent(term)), 1)
        self.assertIn("original startup brief", self.fake.sent(term)[0])
        code, out, err = self.cmd(self.operator, "brief", "--send", "reviewer")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(len(self.fake.sent(term)), 2)
        self.assertTrue(self.fake.sent(term)[1].rstrip().endswith("No reply needed."))

    def test_brief_settlement_cannot_overlap_a_fresh_replacement(self):
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)
        old = self.terminal("frontend-dev")[0]
        self.launch_fact(old, "id", "old-session", model="claude-opus-5-5")
        real = factory.settle_launches
        fresh = ("up", "frontend-dev", "--fresh")

        def interleave(cfg, state, hc, view, box):
            self.assertEqual(view.terminal("frontend-dev")["address"], old)
            self.assertIn(old, box.briefed())
            self.fake.finish(old)
            code, out, err = self.cmd(self.operator, *fresh)
            self.assertEqual(code, 2, out + err)
            self.assertIn("another up, down or brief --send is running for this team", err)
            self.assertFalse(self.fake.calls("terminal.rm"))
            return real(cfg, state, hc, view, box)

        with patch.dict(factory.TABLE["claude"], session="id"):
            with patch.object(factory, "settle_launches", interleave):
                code, out, err = self.cmd(self.operator, "brief", "--send", "frontend-dev")
            self.assertEqual(code, 0, out + err)
            self.assertEqual(factory.saved_sessions(self.state_dir)[0]["frontend-dev"]["value"], "old-session")
            code, out, err = self.cmd(self.operator, *fresh)
        self.assertEqual(code, 0, out + err)
        entry = factory.saved_sessions(self.state_dir)[0]["frontend-dev"]
        self.assertEqual(entry["term"], self.member_terms()["frontend-dev"])
        self.assertNotEqual(entry["term"], old)
        self.assertEqual(entry["how"], "id")
        self.assertNotEqual(entry["value"], "old-session")


@real_only
class IntegratedTeamTests(TeamCase):
    """phase_5a.md §5: check, up, say, status, down and up again from the real command entry points, on the private
    real core, with a real keeper and fake OSC agents standing in for Codex."""

    def setUp(self):
        super().setUp()
        bin_ = self.directory / "bin"
        bin_.mkdir()
        agent = pathlib.Path(__file__).resolve().with_name("fake_agent.py")
        codex = bin_ / "codex"                       # any arguments: the fake agent takes none of Codex's
        codex.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(agent))} reports\n")
        codex.chmod(0o755)
        self.enterContext(patch.dict(os.environ, {"PATH": f"{bin_}:{os.environ.get('PATH', '')}",
                                                  "HOME": self.env.env["HOME"]}))
        self.operator = self.hc.run([sys.executable, str(agent), "reports"], str(self.directory), {}, {})["address"]
        self.addCleanup(self.remove, self.operator)
        self.state(self.operator, "idle")
        self.addCleanup(self.stop_everything)
        previous, _ = self.hc.doc_get()
        self.addCleanup(lambda: self.hc.doc_set(previous, self.hc.doc_get()[1]))

    def stop_everything(self):
        for record in self.hc.list(self.team):
            self.remove(record["address"])

    def cmd(self, *argv):
        out, err, code = io.StringIO(), io.StringIO(), 0
        with (patch.dict(os.environ, {"HC_TERMINAL_ID": self.operator, "HC_BIN": self.hc.bin}),
              patch.object(factory, "HC", self.hc.bin),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            try:
                factory.main([*argv, "--cwd", str(self.root)] if argv[0] != "say" else list(argv))
            except SystemExit as error:
                code = error.code or 0
        return code, out.getvalue(), err.getvalue()

    def members(self):
        return {r["labels"]["factory.member"]: r["address"] for r in self.hc.list(self.team)
                if r["labels"].get("factory.kind") == "member" and r["state"] == "live"}

    def new_operator(self, name):
        term, log = self.launch("reports", name=name)
        self.hc.label(term, {"factory.team": "", "factory.kind": "", "factory.member": ""})
        return term, log

    def test_new_operator_adopts_team_tab_and_queue(self):
        code, out, err = self.cmd("up", "lead-dev", "reviewer")
        self.assertEqual(code, 0, out + err)
        members = self.members()
        saved = factory.read_team(self.state_dir)["layout"]
        doc, version = self.hc.doc_get()
        term, log = self.new_operator("replacement-operator")
        op_space = LayoutTests.space("another-space", LayoutTests.tab("operator-home", LayoutTests.pane(term)))
        doc["spaces"].append(op_space)
        self.hc.doc_set(doc, version)
        self.hc.label(term, {"herdr.space": "another-space", "herdr.tab": "operator-home"})
        self.hc.kill(self.operator)
        self.until(lambda: self.hc.get(self.operator)["state"] == "finished", "old operator to finish")
        first = self.add("operator", "first queued report")
        second = self.add("operator", "second queued report")
        self.until(lambda: self.outcome(first, "operator").get("why") == "gone", "old operator's queued message")
        self.assertEqual([m["id"] for m, _ in self.log.read_box()[1].pending("operator")], [first, second])
        before = self.hc.doc_get()
        self.operator = term
        code, out, err = self.cmd("up", "lead-dev", "reviewer")
        self.assertEqual(code, 0, out + err)
        self.assertIn("already running: @lead-dev, @reviewer", out)
        self.assertEqual(self.members(), members)
        self.assertEqual(self.hc.doc_get(), before)
        self.assertEqual(factory.read_team(self.state_dir)["layout"], saved)
        self.until(lambda: self.outcome(second, "operator")["o"] == "delivered", "second report to reach new operator")
        self.assertEqual(self.outcome(second, "operator")["term"], term)
        self.assertEqual(self.outcome(first, "operator")["term"], term)
        self.assertEqual([text.splitlines()[-1] for text in self.inputs(term, log)],
                         ["first queued report", "second queued report"])

    def test_two_teams_have_separate_tabs_and_stops(self):
        code, out, err = self.cmd("up", "lead-dev")
        self.assertEqual(code, 0, out + err)
        home = self.members()["lead-dev"]
        first_doc, _ = self.hc.doc_get()
        other_root = self.directory / "another-checkout"
        other_root.mkdir()
        for name in ("factory.toml", "FACTORY.md"):
            (other_root / name).write_bytes((self.root / name).read_bytes())
        term, _ = self.new_operator("other-team-operator")
        with patch.object(self, "root", other_root), patch.object(self, "operator", term):
            other_team = factory.team_key(other_root)
            self.addCleanup(lambda: [self.remove(r["address"]) for r in self.hc.list(other_team)])
            code, out, err = self.cmd("up", "lead-dev")
            self.assertEqual(code, 0, out + err)
            other_members = factory.team_view(self.hc, other_team)
            other = other_members.terminal("lead-dev")["address"]
            both, _ = self.hc.doc_get()
            self.assertEqual(factory.where(both, home), factory.where(first_doc, home))
            self.assertNotEqual(factory.where(both, home), factory.where(both, other))
            code, out, err = self.cmd("down", "lead-dev")
            self.assertEqual(code, 0, out + err)
            self.assertEqual(self.hc.doc_get()[0], first_doc)
        self.assertEqual(self.hc.get(home)["state"], "live")

    def test_down_can_stop_the_keeper_after_a_member_is_removed_from_formation(self):
        code, out, err = self.cmd("up", "lead-dev", "reviewer")
        self.assertEqual(code, 0, out + err)
        members = self.members()
        keeper = factory.team_view(self.hc, self.team).keeper["address"]
        self.env.write_brief(formation({"lead-dev": CATALOG_MEMBERS["lead-dev"]}))
        code, out, err = self.cmd("down")
        self.assertEqual(code, 1, out + err)
        self.assertIn(f"run {CMD('up')} to bring members back", out)
        old = members["reviewer"]
        self.assertIn(f"@reviewer ({old}) is still running outside factory.toml.", err)
        self.assertIn(f"Run hc kill {old} to stop it.", err)
        self.assertEqual(self.members(), {"reviewer": old})
        self.assertFalse(factory.read_team(self.state_dir)["up"])
        self.until(lambda: self.hc.get(keeper)["state"] == "finished", "the keeper to exit")
        self.hc.kill(old)
        self.until(lambda: self.hc.get(old)["state"] == "finished", "the removed member to exit")
        code, out, err = self.cmd("down")
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("still running", err)

    def test_a_long_brief_starts_an_omp_member_s_turn(self):
        """#316: omp's paste menu takes the Enter after a paste of 100 lines or more, so a brief stayed unsent until a
        person pressed Enter. The fake omp holds such a paste unless its --config turns the menu off; with Factory's
        overlay the brief starts a turn, and with the menu on (the control) it stays unsent, as omp's did."""
        bin_, py = self.directory / "bin", shlex.quote(sys.executable)
        agent = pathlib.Path(__file__).resolve().with_name("fake_agent.py")
        (bin_ / "omp-models").write_text(FAKE_OMP)
        log = self.directory / "omp.log"
        (bin_ / "omp").write_text(textwrap.dedent(f"""\
            #!/bin/sh
            if [ "$1" = models ]; then exec {py} {shlex.quote(str(bin_ / "omp-models"))} "$@"; fi
            menu=100 previous=
            for arg in "$@"; do
                if [ "$previous" = --config ] && grep -q '^  largeMenuThreshold: 0$' "$arg"; then menu=; fi
                previous=$arg
            done
            FAKE_APP=omp FAKE_PASTE_MENU=$menu FAKE_LOG={shlex.quote(str(log))} exec {py} {shlex.quote(str(agent))} reports
            """))
        (bin_ / "omp").chmod(0o755)
        self.env.write_brief(formation({"pm": {"harness": "omp", "model": "z-ai/glm-5.3", "thinking": "low"}}))
        with (self.root / "FACTORY.md").open("a") as stream:
            stream.writelines(f"Note {n}: this line only makes the brief long; it asks for nothing.\n" for n in range(120))
        menu_on = self.directory / "menu-on.yml"
        menu_on.write_text("paste:\n  largeMenuThreshold: 100\n")
        for overlay, started in ((factory.OMP_CONFIG, True), (menu_on, False)):
            with (self.subTest(overlay=overlay.name), patch.object(factory, "OMP_CONFIG", overlay),
                  patch.dict(os.environ, {"FAKE_MODELS": MODELS})):
                log.unlink(missing_ok=True)
                code, out, err = self.cmd("up", "pm")
                self.assertEqual(code, 0, out + err)
                _, box = self.log.read_box()
                brief = max((m for m in box.msgs.values() if m["kind"] == "brief" and m["to"] == ["pm"]),
                            key=lambda m: m["id"])
                brief = next({**brief, **r} for r in self.log.read()[0] if r.get("id") == brief["id"] and "text" in r)
                self.assertGreaterEqual(len(factory.pane_message(brief, "pm").splitlines()), 100)
                outcome = box.outcome(brief["id"], "pm")
                self.assertEqual((outcome["o"], outcome.get("started")), ("delivered", started))
                typed = [json.loads(line)["text"] for line in log.read_text().splitlines()] if log.exists() else []
                self.assertEqual(any(brief["text"] in text for text in typed), started)
                self.assertFalse([m for m in box.msgs.values() if (m.get("meta") or {}).get("what") == "unstarted"
                                  and (m.get("meta") or {}).get("id") == brief["id"] and started])
                code, out, err = self.cmd("down", "pm")
                self.assertEqual(code, 0, out + err)

    def test_a_team_runs_end_to_end(self):
        code, out, err = self.cmd("check", "lead-dev", "reviewer")
        self.assertEqual(code, 0, out + err)
        code, out, err = self.cmd("up", "lead-dev", "reviewer")
        self.assertEqual(code, 0, out + err)
        for name in ("lead-dev", "reviewer"):
            self.assertRegex(out, rf"@{name}: brief \d+ delivered")
        first = self.members()
        _, box = self.log.read_box()
        self.assertEqual(box.briefed(), set(first.values()))
        code, out, err = self.cmd("say", "lead-dev", "a task")
        self.assertEqual(code, 0, out + err)
        self.assertRegex(out, r"message \d+\n@lead-dev: delivered\n")
        task = int(out.split()[1])
        code, out, _ = self.cmd("up")                              # a second up leaves live members alone
        self.assertIn("already running: @lead-dev, @reviewer", out)
        self.assertEqual(self.members(), first)
        self.state(first["lead-dev"], "idle")                         # the fake agent's turn for the task ends
        code, out, err = self.cmd("status")
        self.assertEqual(code, 0, err)
        self.assertRegex(out, r"@lead-dev +lead-dev +codex +gpt-6-astra +high +idle")
        self.assertIn("keeper: running", out)
        self.assertIn("operator: reachable", out)
        doc, _ = self.hc.doc_get()
        for terminal in first.values():
            record = self.hc.get(terminal)
            self.assertEqual(factory.where(doc, terminal), (record["labels"]["herdr.space"], record["labels"]["herdr.tab"]))
            self.assertNotIn("herdr.seen", record["labels"])
        code, out, err = self.cmd("down", "lead-dev")
        self.assertEqual(code, 0, out + err)
        self.assertIn("stopped @lead-dev (was idle)", out)
        self.assertEqual(set(self.members()), {"reviewer"})
        keeper = factory.team_view(self.hc, self.team).keeper["address"]
        self.assertEqual(set(factory.blocks(self.hc.doc_get()[0])), {first["reviewer"], keeper})
        code, out, err = self.cmd("down")
        self.assertEqual(code, 0, out + err)
        self.assertIn(f"run {CMD('up')} to bring members back", out)
        self.assertFalse(factory.blocks(self.hc.doc_get()[0]))
        self.until(lambda: self.hc.get(keeper)["state"] == "finished", "the keeper's exit after the last down")
        code, out, err = self.cmd("up", "lead-dev")
        self.assertEqual(code, 0, out + err)
        self.assertIn("@lead-dev starts in a new conversation: none was recorded for it", out)
        _, box = self.log.read_box()
        self.assertEqual(sum(1 for m in box.msgs.values() if m["kind"] == "brief" and m["to"] == ["lead-dev"]), 2)
        self.assertEqual(box.outcome(task, "lead-dev")["o"], "delivered")      # the team's history persists


@fake_only
class MemberNoteTests(TeamCase):
    """keeper.md §5 and phase_6.md §2: one note per observed episode, housekeeping on briefed members."""

    def setUp(self):
        super().setUp()
        self.operator = self.terminal("operator", kind="operator")[0]
        self.lead = self.terminal("lead-dev")[0]
        self.briefed("lead-dev", self.lead)

    def notes(self):
        _, box = self.log.read_box()
        return [m for m in box.msgs.values() if m["kind"] == "note"]

    def status(self, term, state, kind=None, msg=None):
        time.sleep(0.003)                    # a new status_ms for a re-entered state
        self.fake.set_status(term, state, kind, msg)
        self.keeper.tick()

    def test_each_blocked_episode_is_noted_once(self):
        self.status(self.lead, "blocked", "permission", "run tests?")
        self.keeper.tick()
        self.status(self.lead, "blocked", "question")
        self.status(self.lead, "blocked", "permission")
        self.status(self.lead, "idle")
        self.status(self.lead, "blocked", "permission")
        notes = self.notes()
        self.assertEqual([n["meta"]["what"] for n in notes],
                         ["blocked:permission", "blocked:question", "blocked:permission", "blocked:permission"])
        self.assertEqual(notes[0]["text"], "lead-dev is blocked (permission): run tests?. It needs an answer in"
                                           " its pane.")
        self.assertEqual((notes[0]["from"], notes[0]["to"], notes[0]["meta"]["about"], notes[0]["meta"]["term"]),
                         ("factory", ["operator"], "lead-dev", self.lead))
        self.assertNotEqual(notes[2]["meta"]["since"], notes[3]["meta"]["since"])

    def test_a_restarted_keeper_repeats_nothing(self):
        self.status(self.lead, "blocked", "permission")
        again = factory.Keeper(self.state_dir, self.hc, self.clock, self.pane.append, self.jobs.append)
        again.tick()
        again.tick()
        self.assertEqual(len(self.notes()), 1)

    def test_an_unstarted_delivery_is_noted_once_when_the_member_stays_idle(self):
        """@operator (#175, omp's 29 KB message at 19b4fd8): hc typed it but no turn started. The operator gets one
        note naming the message and the pane, after the member is seen still idle at that turn; nothing is typed
        into the member's pane, and a member that started meanwhile gets no note."""
        self.enterContext(patch.dict(factory.TABLE["codex"], unstarted="note"))
        self.fake.set_status(self.lead, "idle", app="codex")
        self.fake.rule("send", **{self.lead: {"started": False}})
        ident = self.log.add("operator", ["lead-dev"], "a long message")[0]
        for _ in range(3):
            self.keeper.tick()
            self.run_jobs()
        self.assertEqual(self.notes(), [])                               # not before the grace
        self.clock.sleep(factory.UNSTARTED_GRACE + 1)
        self.keeper.tick()
        notes = self.notes()
        self.assertEqual([n["meta"] for n in notes], [{"what": "unstarted", "about": "lead-dev", "term": self.lead,
                                                       "id": ident}])
        self.assertIn(f"lead-dev did not start a turn: message #{ident} was typed into {self.lead}", notes[0]["text"])
        self.assertIn(f"Find #{ident} with {CMD('inbox', '--for', 'lead-dev', '--id', ident)}"
                      f", and give its sender and exact text to a person, who compares them with the input"
                      f" in {self.lead}", notes[0]["text"])
        argv = shlex.split(notes[0]["text"].split(" with ", 1)[1].split(", and give", 1)[0])
        self.assertEqual(argv[:3], ["python3", str(factory.SCRIPT), "inbox"])
        self.assertEqual(argv[-2:], ["--cwd", str(self.root.resolve())])       # the team's checkout (#234)
        self.assertEqual(self.fake.sent(self.lead), self.wires(ident))   # nothing more typed
        self.clock.sleep(factory.UNSTARTED_GRACE + 1)
        self.keeper.tick()
        self.assertEqual(len(self.notes()), 1)                           # once
        second = self.log.add("operator", ["lead-dev"], "another")[0]
        for _ in range(3):
            self.keeper.tick()
            self.run_jobs()
        self.status(self.lead, "working")                                # it started after all
        self.clock.sleep(factory.UNSTARTED_GRACE + 1)
        self.keeper.tick()
        self.assertEqual([n["meta"].get("id") for n in self.notes()], [ident])
        self.assertTrue(second)

    def unstarted_send(self, text="a long message"):
        self.fake.rule("send", **{self.lead: {"started": False}})
        ident = self.log.add("operator", ["lead-dev"], text)[0]
        for _ in range(3):
            self.keeper.tick()
            self.run_jobs()
        return ident

    def test_an_unstarted_note_survives_a_failed_write_and_a_restart(self):
        """@architect-2 at 663adaf: the one notice must not be lost before it is stored. A failed write is
        retried; a keeper restart (a drain's re-exec) during the grace still gives exactly one notice."""
        self.enterContext(patch.dict(factory.TABLE["codex"], unstarted="note"))
        self.fake.set_status(self.lead, "idle", app="codex")
        ident = self.unstarted_send()
        again = factory.Keeper(self.state_dir, self.hc, self.clock, self.pane.append, self.jobs.append)
        again.tick()                                                     # the new image, mid-grace
        self.clock.sleep(factory.UNSTARTED_GRACE + 1)
        real, calls = again.log.add, []

        def failing(*args, **kwargs):
            calls.append(kwargs.get("kind"))
            if len(calls) == 1:
                raise OSError("disk full")
            return real(*args, **kwargs)
        with patch.object(again.log, "add", failing):
            again.tick()                                                 # the write fails
            self.assertEqual(self.notes(), [])
            self.clock.sleep(61)                                         # the keeper retries the log
            again.tick()
            again.tick()
        self.assertEqual([n["meta"]["id"] for n in self.notes()], [ident])
        self.clock.sleep(factory.UNSTARTED_GRACE + 1)
        again.tick()
        self.keeper.tick()                                               # neither image repeats it
        self.assertEqual(len(self.notes()), 1)

    def test_two_unstarted_receipts_at_one_turn_are_each_noted_once(self):
        """@architect-2 at 0092272: #6 and #7 both typed with no turn started, t3 still idle at that turn; after a
        restart both get exactly one notice, and another pass adds none."""
        self.enterContext(patch.dict(factory.TABLE["codex"], unstarted="note"))
        self.fake.set_status(self.lead, "idle", app="codex")
        self.fake.rule("send", **{self.lead: {"started": False}})
        first = self.log.add("operator", ["lead-dev"], "one")[0]
        second = self.log.add("operator", ["lead-dev"], "two")[0]
        for _ in range(6):
            self.keeper.tick()
            self.run_jobs()
        again = factory.Keeper(self.state_dir, self.hc, self.clock, self.pane.append, self.jobs.append)
        again.tick()
        self.clock.sleep(factory.UNSTARTED_GRACE + 1)
        for _ in range(3):
            again.tick()
        self.assertEqual(sorted(n["meta"]["id"] for n in self.notes()), [first, second])

    def test_an_unstarted_note_follows_the_live_app_not_the_formation(self):
        """@architect-2: a live omp in a pane formed as Codex gets the notice, a Claude Code one in a pane formed
        as a harness with the setting does not."""
        self.fake.set_status(self.lead, "idle", app="omp")
        ident = self.unstarted_send()
        self.clock.sleep(factory.UNSTARTED_GRACE + 1)
        self.keeper.tick()
        notes = self.notes()
        self.assertEqual([n["meta"]["id"] for n in notes], [ident])
        self.assertIn("omp can hold", notes[0]["text"])
        with patch.dict(factory.TABLE["codex"], unstarted="note"):
            self.fake.set_status(self.lead, "idle", app="claude-code")
            second = self.unstarted_send("another")
            self.clock.sleep(factory.UNSTARTED_GRACE + 1)
            self.keeper.tick()
        self.assertEqual([n["meta"]["id"] for n in self.notes()], [ident])
        self.assertTrue(second)

    def test_an_unstarted_note_falls_back_to_the_formation_without_an_app(self):
        self.enterContext(patch.dict(factory.TABLE["codex"], unstarted="note"))
        self.fake.set_status(self.lead, "idle")
        with self.fake.state() as state:                                # a status with no app reported
            state["terminals"][self.lead]["status"].pop("app", None)
        ident = self.unstarted_send()
        self.clock.sleep(factory.UNSTARTED_GRACE + 1)
        self.keeper.tick()
        self.assertEqual([n["meta"]["id"] for n in self.notes()], [ident])

    def test_status_shows_an_operator_s_unstarted_delivery(self):
        """For the operator the case is shown by status, never typed into its input (@operator)."""
        def box(*receipts):
            outcomes = {(i, "operator"): {"o": "delivered", "started": s, "turn": 2, "term": "t1"}
                        for i, s, _ in receipts}
            return types.SimpleNamespace(outcomes=outcomes, msgs={i: {"kind": k} for i, _, k in receipts})
        cfg = types.SimpleNamespace(operator={"name": "operator", "harness": "omp"})
        idle = {"address": "t1", "turn": 2, "status": {"state": "idle", "app": "omp"}}
        lines = factory.operator_unstarted(idle, box((4, False, "say")), cfg)
        self.assertEqual(len(lines), 1)
        self.assertIn("operator: unstarted message #4 in t1: typed but did not start a turn; find #4 with", lines[0])
        # @reviewer on #235: a later receipt with started=null, or two unstarted ones, must not hide the earlier one
        self.assertEqual(len(factory.operator_unstarted(idle, box((4, False, "say"), (5, None, "say")), cfg)), 1)
        both = factory.operator_unstarted(idle, box((4, False, "say"), (5, False, "say")), cfg)
        self.assertEqual([line.split()[3] for line in both], ["#4", "#5"])
        self.assertEqual(factory.operator_unstarted(idle, box((4, False, "note")), cfg), [])     # notes excepted
        for terminal in ({**idle, "turn": 3}, {**idle, "status": {"state": "working", "app": "omp"}},
                         {**idle, "status": {"state": "idle", "app": "codex"}}):
            self.assertEqual(factory.operator_unstarted(terminal, box((4, False, "say")), cfg), [])

    def test_errors_and_exits_are_noted_with_their_facts(self):
        self.status(self.lead, "working")
        task = self.log.add("operator", ["lead-dev"], "do it")[0]
        _, box = self.log.read_box()
        self.log.out(box, task, "lead-dev", "sending", term=self.lead)
        self.log.out(box, task, "lead-dev", "delivered", term=self.lead, started=True, turn=1)
        self.status(self.lead, "error", msg="login expired")
        self.fake.finish(self.lead, exit_code=1)
        self.keeper.tick()
        self.clock.sleep(factory.EXIT_GRACE)
        self.keeper.tick()
        error, exit_note = self.notes()
        self.assertEqual(error["text"], "lead-dev hit an error: login expired.")
        self.assertEqual(exit_note["meta"], {"what": "exit", "about": ["lead-dev"], "terms": [self.lead]})
        self.assertEqual(exit_note["text"], f"lead-dev exited (code 1) while error. Its last message from you was"
                                            f" #{task}. Run: {CMD('up', 'lead-dev')}")

    def test_lost_members_share_one_note_after_the_grace(self):
        """#275: after a restart every lost member used to get its own note at once, while the operator was already
        running up. Exits wait EXIT_GRACE, members lost together share one note and one up command, and a restarted
        keeper repeats nothing."""
        reviewer = self.terminal("reviewer")[0]
        self.briefed("reviewer", reviewer)
        self.fake.finish(self.lead, reason="server_stop")
        self.fake.finish(reviewer, reason="server_stop")
        self.keeper.tick()
        self.clock.sleep(factory.EXIT_GRACE - 1)
        self.keeper.tick()
        self.assertEqual(self.notes(), [])
        self.clock.sleep(1)
        self.keeper.tick()
        [note] = self.notes()
        self.assertEqual(note["meta"], {"what": "exit", "about": ["lead-dev", "reviewer"],
                                        "terms": [self.lead, reviewer]})
        self.assertEqual(note["text"], "lead-dev hc stopped (state unknown). Its last message from you was #1."
                                       " reviewer hc stopped (state unknown). Its last message from you was #2."
                                       f" Run: {CMD('up', 'lead-dev', 'reviewer')}")
        again = factory.Keeper(self.state_dir, self.hc, self.clock, self.pane.append, self.jobs.append)
        again.tick()
        self.clock.sleep(factory.EXIT_GRACE)
        again.tick()
        self.assertEqual(len(self.notes()), 1)

    def test_a_member_brought_back_within_the_grace_gets_no_exit_note(self):
        """#275: up brought every member back within about 15 s in qa1; no note tells the operator to run it."""
        self.fake.finish(self.lead, reason="server_stop")
        self.keeper.tick()
        self.clock.sleep(factory.EXIT_GRACE / 2)
        back = self.terminal("lead-dev")[0]
        self.briefed("lead-dev", back)
        self.keeper.tick()
        self.clock.sleep(factory.EXIT_GRACE)
        self.keeper.tick()
        self.assertEqual(self.notes(), [])

    def test_the_exit_note_runs_its_own_copy_from_any_directory(self):
        """#173 pi member case 8 at a198b9c: an operator ran the note's bare 'factory.py up lead-dev' and went
        searching. The note names python3 and the running script's absolute path, quoted, so it works from another
        directory and from a path with a space (@architect-2)."""
        with tempfile.TemporaryDirectory() as tmp:
            skill = pathlib.Path(tmp) / "a b" / "skill"
            shutil.copytree(SCRIPT.parent.parent, skill, ignore=shutil.ignore_patterns("__pycache__"))
            copy = skill / "scripts" / "factory.py"
            spec = importlib.util.spec_from_file_location("factory_copy", copy)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            module.TEAM_ROOT = pathlib.Path(tmp) / "my project"          # a team checkout with a space as well
            line = module.factory_command("up", "lead-dev")             # the exit note's Run: command
            self.assertEqual(shlex.split(line), ["python3", str(copy.resolve()), "up", "lead-dev", "--cwd",
                                                 str(module.TEAM_ROOT)])
            self.assertIn(shlex.quote(str(copy.resolve())), line)

    def test_nothing_for_unbriefed_stopping_or_unwatched_members(self):
        reviewer = self.terminal("reviewer")[0]                          # never briefed
        self.status(reviewer, "blocked", "permission")
        self.hc.label(self.lead, {"factory.down": "1"})
        self.status(self.lead, "blocked", "permission")
        self.assertEqual(self.notes(), [])
        self.hc.label(self.lead, {"factory.down": ""})
        self.fake.set_status(self.operator, None)                         # no reachable operator
        self.keeper.tick()
        self.assertEqual(self.notes(), [])
        self.fake.set_status(self.operator, "idle")                       # back: the current episode
        self.keeper.tick()
        self.assertEqual([n["meta"]["what"] for n in self.notes()], ["blocked:permission"])

    def test_housekeeping_changes_only_what_changed(self):
        self.hc.call("terminal.keep", {"terminal": self.lead, "keep": True})
        self.status(self.lead, "working")
        self.keeper.tick()
        labels = [c["params"] for c in self.fake.calls("terminal.label") if c["params"]["terminal"] == self.lead]
        keeps = [c["params"] for c in self.fake.calls("terminal.keep") if c["params"]["terminal"] == self.lead]
        self.assertEqual(labels, [{"terminal": self.lead, "labels": {"factory.last": "working"}}])
        self.assertEqual(keeps[-1], {"terminal": self.lead, "keep": False})
        self.assertFalse(self.hc.get(self.lead)["keep"])

    def test_the_operator_cannot_be_named_factory(self):
        self.env.write_brief(formation({"lead-dev": CATALOG_MEMBERS["lead-dev"]}, operator={"name": "factory"}))
        with self.assertRaisesRegex(SystemExit, "'factory' is reserved for Factory's own notes"):
            factory.Config(self.root)

    def test_the_note_reaches_the_operator_from_factory(self):
        self.status(self.lead, "blocked", "permission")
        self.keeper.tick()
        self.run_jobs()
        self.keeper.tick()
        self.assertEqual(self.fake.sent(self.operator), self.wires(self.notes()[0]["id"], recipient="operator"))

    def test_the_delivery_count_replays_the_same(self):
        ident = self.log.add("pm", ["lead-dev", "reviewer"], "two recipients")[0]
        note = self.log.add("factory", ["operator"], "a note", kind="note", meta={"what": "quiet"})[0]
        _, box = self.log.read_box()
        base = box.deliveries
        for to, term in (("lead-dev", self.lead), ("reviewer", "t-r")):
            self.log.out(box, ident, to, "sending", term=term)
            self.log.out(box, ident, to, "delivered", term=term, started=True, turn=0)
        self.log.out(box, note, "operator", "sending", term=self.operator)
        self.log.out(box, note, "operator", "delivered", term=self.operator, started=True, turn=0)
        self.assertEqual(box.deliveries, base + 2)                       # notes never count
        self.assertEqual(self.log.read_box()[1].deliveries, base + 2)     # a full replay counts the same
        partial = factory.Box.for_message(self.log.path, ident, ["lead-dev"], 0)
        self.assertEqual(partial.deliveries, 0)


@fake_only
class QuietTests(TeamCase):
    """keeper.md §6 and phase_6.md §3: the team-quiet note, its re-arming and its freshness at hand-off."""

    def setUp(self):
        super().setUp()
        self.operator = self.terminal("operator", kind="operator")[0]
        self.lead = self.terminal("lead-dev")[0]
        self.reviewer = self.terminal("reviewer")[0]
        for name, term in (("lead-dev", self.lead), ("reviewer", self.reviewer)):
            self.briefed(name, term)

    def quiet_notes(self):
        """The quiet notes as written, text included (a box drops the text once every recipient is final)."""
        records = [json.loads(line) for line in self.log.path.read_bytes().splitlines()]
        return [r for r in records if r["t"] == "msg" and r["kind"] == "note" and r["meta"].get("what") == "quiet"]

    def run_for(self, seconds, step=10):
        for _ in range(int(seconds / step)):
            self.clock.sleep(step)
            self.keeper.tick()
            self.run_jobs()
        self.keeper.tick()

    def deliver(self, sender, to, text, term):
        ident = self.log.add(sender, [to], text)[0]
        _, box = self.log.read_box()
        self.log.out(box, ident, to, "sending", term=term)
        self.log.out(box, ident, to, "delivered", term=term, started=True, turn=0)
        return ident

    def test_stall_member_without_report(self):
        self.keeper.tick()
        self.run_for(110)
        self.assertEqual(self.quiet_notes(), [])                         # inside the grace
        self.run_for(20)
        notes = self.quiet_notes()
        self.assertEqual(len(notes), 1)
        text = notes[0]["text"]
        self.assertEqual(text.splitlines()[0], "team quiet for 2m: nobody is working and nothing is waiting to be delivered.")
        self.assertIn("lead-dev idle", text)
        self.assertIn("Last received #1 from operator.", text)
        self.assertNotIn("may owe a reply", text)                      # a startup brief is outside reply tracking
        self.assertEqual(self.outcome(notes[0]["id"], "operator")["o"], "delivered")
        self.run_for(15 * 60, step=30)                                    # no loop while nothing happens
        self.assertEqual(len(self.quiet_notes()), 1)

    def test_unflagged_ordinary_say_keeps_a_tentative_hint(self):
        self.log.add("operator", ["lead-dev"], "an ordinary question")
        self.run_for(160)
        text = self.quiet_notes()[-1]["text"]
        self.assertIn("may owe a reply.", text)
        self.assertNotIn("has not sent a linked reply", text)

    def test_deferred_arrivals_do_not_restart_the_grace_or_repeat_a_quiet_note(self):
        self.keeper.tick()
        self.run_for(110)
        first = self.log.add("pm", ["operator"], "routine update", no_wake=True)[0]
        self.run_for(20)
        note, = self.quiet_notes()
        self.assertIn(f"nothing is waiting to be delivered except 1 update for you (#{first}, oldest", note["text"])
        self.assertIn(CMD("inbox", "--for", "operator", "--id", first), note["text"])
        self.assertEqual(self.outcome(note["id"], "operator")["o"], "delivered")
        second = self.log.add("pm", ["operator"], "another update", no_wake=True)[0]
        self.run_for(600, step=30)
        self.assertEqual([n["id"] for n in self.quiet_notes()], [note["id"]])
        for ident in (first, second):
            self.assertEqual(self.outcome(ident, "operator")["o"], "queued")

    def test_quiet_waits_for_a_member_copy_of_a_no_wake_message(self):
        view = factory.team_view(self.hc, self.team)
        for recipients in (["operator"], ["operator", "lead-dev"]):
            with self.subTest(recipients=recipients):
                self.log.add("pm", recipients, "routine update", no_wake=True)
                box = self.log.read_box()[1]
                self.assertEqual(factory.quiet_now(view, box, self.cfg, self.clock.time(), self.clock.monotonic(),
                                                   {}, None), recipients == ["operator"])

    def test_stall_operator_ended_early_or_mutual_wait(self):
        self.run_for(130)
        self.assertEqual(len(self.quiet_notes()), 1)
        self.fake.set_status(self.operator, "working")                    # the operator's own turn
        self.run_for(30)
        self.fake.set_status(self.operator, "idle")
        self.run_for(300)
        self.assertEqual(len(self.quiet_notes()), 1)                      # told once
        self.deliver("lead-dev", "reviewer", "over to you", self.reviewer)   # real activity
        self.run_for(130)
        self.assertEqual(len(self.quiet_notes()), 2)

    def test_working_or_young_members_keep_the_team_busy(self):
        self.fake.set_status(self.lead, "working")
        self.run_for(300)
        self.assertEqual(self.quiet_notes(), [])
        self.fake.set_status(self.lead, "idle")
        self.fake.add({"factory.team": self.team, "factory.kind": "member", "factory.member": "pm",
                       "factory.dir": str(self.state_dir)}, None)          # starting, never reported
        self.run_for(30)
        self.assertEqual(self.quiet_notes(), [])                          # younger than LAUNCH_TIMEOUT
        self.run_for(160)
        self.assertEqual(len(self.quiet_notes()), 1)

    def test_a_member_turn_new_terminal_or_receipt_rearms(self):
        self.run_for(130)
        for change in ("turn", "terminal", "receipt"):
            with self.subTest(change=change):
                before = len(self.quiet_notes())
                if change == "turn":
                    self.fake.set_status(self.lead, "working")
                    self.keeper.tick()
                    self.fake.set_status(self.lead, "idle")
                elif change == "terminal":
                    self.fake.finish(self.reviewer)
                    self.reviewer = self.terminal("reviewer")[0]
                    self.briefed("reviewer", self.reviewer)
                else:
                    self.deliver("operator", "lead-dev", "next", self.lead)
                self.run_for(130)
                self.assertEqual(len(self.quiet_notes()), before + 1)

    def test_a_held_older_message_delivered_after_the_note_rearms(self):
        self.fake.set_status(self.reviewer, "blocked", "permission")
        held = self.log.add("lead-dev", ["reviewer"], "held for a blocked member")[0]
        self.run_for(150)                                                 # the blocked note goes first
        self.assertEqual(len(self.quiet_notes()), 1)                      # a queued, undeliverable pair is quiet
        self.assertLess(held, self.quiet_notes()[0]["id"])
        self.fake.set_status(self.reviewer, "idle")
        self.keeper.tick()
        self.run_jobs()
        self.keeper.tick()
        self.assertEqual(self.outcome(held, "reviewer")["o"], "delivered")
        self.run_for(130)
        self.assertEqual(len(self.quiet_notes()), 2)                      # by the count, not by message ID

    def pending_quiet_note(self):
        self.run_for(10)
        self.keeper._quiet(factory.team_view(self.hc, self.team), self.clock.monotonic() + 1000)
        return self.quiet_notes()[0]["id"]

    def test_a_quiet_note_for_a_blocked_operator_is_dropped_not_queued(self):
        note = self.pending_quiet_note()
        self.fake.set_status(self.operator, "blocked", "question")
        self.keeper.tick()
        self.assertEqual(self.outcome(note, "operator")["o"], "dropped")

    def test_a_quiet_note_for_a_stopped_team_is_dropped_not_sent(self):
        note = self.pending_quiet_note()
        factory.update_team(self.state_dir, up=False)
        self.keeper.tick()
        self.assertEqual(self.outcome(note, "operator")["o"], "dropped")
        self.assertEqual(self.fake.sent(self.operator), [])

    def test_work_that_starts_in_the_same_tick_drops_the_note(self):
        real = factory.Keeper._quiet

        def quiet_then_work(keeper, view, now):
            real(keeper, view, now)
            self.fake.set_status(self.lead, "working")          # after the note is appended, before the hand-off
        self.run_for(10)
        self.clock.sleep(1000)
        with patch.object(factory.Keeper, "_quiet", quiet_then_work):
            self.keeper.tick()
        note = self.quiet_notes()[0]["id"]
        self.assertEqual(self.outcome(note, "operator")["o"], "dropped")
        self.assertEqual(self.fake.sent(self.operator), [])

    def test_work_committed_after_freshness_check_invalidates_note_claim(self):
        note = self.pending_quiet_note()
        claim = self.log.claim_many
        reports = []

        def interleave(box, recipient, messages, term, **options):
            reports.append(self.log.add("lead-dev", ["operator"], "ready to integrate")[0])
            return claim(box, recipient, messages, term, **options)

        with patch.object(self.keeper.log, "claim_many", side_effect=interleave):
            self.keeper.tick()
        self.assertEqual(len(reports), 1)
        self.assertEqual(self.outcome(note, "operator")["o"], "queued")
        self.assertEqual(self.jobs, [])
        self.keeper.tick()
        self.run_jobs()
        self.keeper.tick()
        self.assertEqual(self.outcome(note, "operator")["why"], "no longer true")
        self.assertEqual(self.fake.sent(self.operator), self.wires(*reports, recipient="operator"))

    def test_a_note_goes_to_the_operator_the_fresh_view_names(self):
        real = factory.Keeper._quiet

        def quiet_then_move(keeper, view, now):
            real(keeper, view, now)
            self.hc.label(self.operator, {"factory.kind": "operator-lost"})   # a new operator pane took over
            self.moved = self.terminal("operator", kind="operator")[0]
        self.run_for(10)
        self.clock.sleep(1000)
        with patch.object(factory.Keeper, "_quiet", quiet_then_move):
            self.keeper.tick()
        note = self.quiet_notes()[0]["id"]
        self.assertEqual(self.outcome(note, "operator")["o"], "queued")
        self.assertEqual(self.jobs, [])
        self.keeper.tick()
        self.run_jobs()
        self.keeper.tick()
        outcome = self.outcome(note, "operator")
        self.assertEqual((outcome["o"], outcome["term"]), ("delivered", self.moved))
        self.assertEqual(self.fake.sent(self.operator), [])

    def test_a_quiet_note_no_longer_true_at_hand_off_is_dropped(self):
        self.fake.set_status(self.operator, "blocked", "question")
        self.run_for(130)
        self.assertEqual(self.quiet_notes(), [])                          # not added for a blocked operator
        self.fake.set_status(self.operator, "idle")
        self.clock.sleep(1)
        self.keeper._quiet(factory.team_view(self.hc, self.team), self.clock.monotonic())
        note = self.quiet_notes()[0]
        self.fake.set_status(self.lead, "working")                        # work resumes before the hand-off
        self.keeper.tick()
        self.assertEqual(self.outcome(note["id"], "operator"), {**self.outcome(note["id"], "operator"),
                                                               "o": "dropped", "why": "no longer true"})
        self.assertEqual(self.fake.sent(self.operator), [])

    def test_a_quiet_note_is_never_queued_behind_another_head(self):
        self.run_for(10)
        self.keeper._quiet(factory.team_view(self.hc, self.team), self.clock.monotonic() + 1000)
        note = self.quiet_notes()[0]
        ordinary = self.log.add("lead-dev", ["operator"], "a report")[0]
        self.fake.finish(self.operator)                                   # the operator is gone
        self.keeper.tick()
        self.keeper.tick()
        self.assertEqual(self.outcome(ordinary, "operator")["why"], "gone")
        self.assertEqual(self.outcome(note["id"], "operator")["o"], "dropped")


@fake_only
class ReadyCheckTests(TeamCase):
    """keeper.md §6 step 4 and phase_6.md §4: the owner's ready check while the team is quiet."""

    def setUp(self):
        super().setUp()
        self.operator = self.terminal("operator", kind="operator")[0]
        self.lead = self.terminal("lead-dev")[0]
        self.briefed("lead-dev", self.lead)
        self.board = self.root / "board.txt"
        self.board.write_text("T-1 ship it\n")
        self.check(f"cat {shlex.quote(str(self.board))}")

    def check(self, command):
        conf = self.root / "factory.toml"
        body = re.sub(r'(?m)^ready_check(_every)? = .*\n', "", conf.read_text())
        conf.write_text(f"ready_check = {json.dumps(command)}\nready_check_every = 60\n" + body)

    def records(self, what):
        records = [json.loads(line) for line in self.log.path.read_bytes().splitlines()]
        return [r for r in records if r["t"] == "msg" and r["kind"] == "note" and r["meta"].get("what") == what]

    def run_for(self, seconds, step=10):
        for _ in range(int(seconds / step)):
            self.clock.sleep(step)
            self.keeper.tick()
            self.run_jobs()
        self.keeper.tick()

    def test_stall_ready_work_while_idle(self):
        self.run_for(150)
        self.assertEqual(len(self.records("quiet")), 1)
        self.assertEqual(self.records("ready"), [])                       # the first check waits a full period
        self.run_for(70)
        ready = self.records("ready")
        self.assertEqual([r["text"] for r in ready], ["ready work:\nT-1 ship it"])
        self.assertEqual(ready[0]["meta"]["quiet_id"], self.records("quiet")[0]["id"])
        self.assertTrue(any(text.partition("\n")[2].startswith("ready work:") for text in self.fake.sent(self.operator)))
        self.run_for(200)
        self.assertEqual(len(self.records("ready")), 1)                   # unchanged output: told once

    def test_new_output_wakes_and_none_then_the_same_wakes_again(self):
        self.run_for(220)
        self.board.write_text("T-1 ship it\nT-2 docs\n")
        self.run_for(70)
        self.assertEqual(len(self.records("ready")), 2)
        self.board.write_text("")                                         # no ready work: the report clears
        self.run_for(70)
        self.assertEqual(factory.read_team(self.state_dir)["ready_clear"], self.keeper.box.highest)
        self.board.write_text("T-1 ship it\nT-2 docs\n")                   # the same work comes back
        self.run_for(70)
        self.assertEqual(len(self.records("ready")), 3)

    def test_unknown_results_change_nothing(self):
        for command, line in (("exit 2", "ready check: exit 2"), ("printf '\\377'", "ready check: failed")):
            with self.subTest(command=command):
                self.check(command)
                self.pane.clear()
                self.run_for(300)
                self.assertTrue(any(p.startswith(line) for p in self.pane), self.pane)
                self.assertEqual(self.records("ready"), [])
        with patch.object(factory.subprocess, "run", side_effect=factory.subprocess.TimeoutExpired("sh", 30)):
            self.run_for(70)
        self.assertIn("ready check: timed out", self.pane)

    def test_the_check_runs_in_the_main_checkout_with_output_trimmed(self):
        self.check("pwd; seq 1 30")
        self.run_for(220)
        text = self.records("ready")[0]["text"]
        self.assertEqual(text.splitlines()[1], str(self.root))
        self.assertEqual(len(text.splitlines()), 21)                     # the heading and the first 20 lines

    def test_a_check_that_outlived_an_operator_turn_is_dropped(self):
        self.run_for(150)
        for _ in range(20):
            self.clock.sleep(10)
            self.keeper.tick()
            if self.keeper.ready_job is not None:
                break
            self.run_jobs()
        job = self.jobs.pop()
        self.board.write_text("OLD BEFORE OPERATOR ACTIVITY\n")
        self.fake.set_status(self.operator, "working")               # an operator-only turn
        self.keeper.tick()
        self.fake.set_status(self.operator, "idle")
        self.keeper.tick()
        self.assertIsNotNone(self.keeper.ready_job)                   # the slot stays: no second check yet
        job()
        self.keeper.tick()
        self.assertEqual(self.records("ready"), [])
        self.assertNotIn("ready_clear", factory.read_team(self.state_dir))

    def test_a_failed_config_load_ends_the_interval(self):
        self.run_for(220)
        self.assertEqual(len(self.records("ready")), 1)                    # a report stands
        for _ in range(20):
            self.clock.sleep(10)
            self.keeper.tick()
            if self.keeper.ready_job is not None:
                break
            self.run_jobs()
        job = self.jobs.pop()
        conf = self.root / "factory.toml"
        stamp = conf.stat().st_mtime_ns
        aside = conf.rename(self.root / "factory.toml.aside")
        self.keeper.tick()
        self.assertTrue(self.keeper._cfg_failed)
        aside.rename(conf)
        os.utime(conf, ns=(stamp, stamp))                                  # back unchanged: the same stamp
        self.board.write_text("")                                          # the old check says none
        job()
        self.keeper.tick()
        self.assertNotIn("ready_clear", factory.read_team(self.state_dir))

    def test_a_late_result_for_another_interval_is_dropped(self):
        self.run_for(150)
        for _ in range(20):                                               # until the check is spawned, not run
            self.clock.sleep(10)
            self.keeper.tick()
            if self.keeper.ready_job is not None:
                break
            self.run_jobs()
        self.assertIsNotNone(self.keeper.ready_job)
        job = self.jobs.pop()
        self.fake.set_status(self.lead, "working")                        # real activity: a new interval
        self.keeper.tick()
        self.fake.set_status(self.lead, "idle")
        job()
        self.keeper.tick()
        self.assertEqual(self.records("ready"), [])

    def test_a_broken_factory_toml_stops_the_check(self):
        self.run_for(150)
        conf = self.root / "factory.toml"
        conf.write_text(conf.read_text() + "[broken\n")
        self.run_for(300)
        self.assertEqual(self.records("ready"), [])
        self.assertTrue(any("factory.toml" in p for p in self.pane))

    def test_stall_member_blocked(self):
        self.fake.set_status(self.lead, "blocked", "permission")
        self.keeper.tick()
        self.assertEqual([r["meta"]["what"] for r in self.records("blocked:permission")], ["blocked:permission"])

    def test_stall_member_error(self):
        self.fake.set_status(self.lead, "error", msg="rate limited")
        self.keeper.tick()
        self.assertEqual(self.records("error")[0]["text"], "lead-dev hit an error: rate limited.")

    def test_stall_member_lost(self):
        self.fake.finish(self.lead, reason="server_stop")
        self.keeper.tick()
        self.clock.sleep(factory.EXIT_GRACE)
        self.keeper.tick()
        self.assertTrue(self.records("exit")[0]["text"].startswith("lead-dev hc stopped (state unknown)."))


@fake_only
class KeeperUpgradeTests(TeamCase):
    """phase_6.md §5: the pane title, and draining for a newer build before re-executing in the same terminal."""

    def setUp(self):
        super().setUp()
        self.operator = self.terminal("operator", kind="operator")[0]
        self.lead = self.terminal("lead-dev")[0]
        self.briefed("lead-dev", self.lead)
        self.execs = []
        self.keeper._execv = lambda path, argv: self.execs.append((path, argv))
        self.enterContext(patch.object(factory, "VERSION", "000000000000"))   # the build on disk is newer

    def test_the_title_changes_only_when_it_has_to(self):
        self.keeper._version_at = float("inf")
        first = self.add("lead-dev", "one")
        self.keeper.tick()
        self.keeper.tick()
        self.assertEqual(self.title.getvalue(), "\x1b]2;keeper · 1 pending\x07")
        self.run_jobs()
        self.keeper.tick()
        self.assertEqual(self.outcome(first)["o"], "delivered")
        self.assertEqual(self.title.getvalue(), "\x1b]2;keeper · 1 pending\x07\x1b]2;keeper\x07")

    def test_a_newer_build_drains_then_execs_the_same_keeper(self):
        first = self.add("lead-dev", "one")
        self.keeper._version_at = float("inf")
        self.keeper.tick()                                           # claims the first; its send is held
        self.assertEqual(self.outcome(first)["o"], "sending")
        self.keeper._version_at = 0
        self.clock.sleep(30)
        self.keeper.tick()
        self.assertTrue(self.keeper.draining)
        self.assertTrue(any("installed: finishing what is in flight" in line for line in self.pane))
        second = self.add("lead-dev", "two")
        self.keeper.tick()
        self.assertFalse(self.keeper._drained())                    # the held send is still in flight
        self.assertEqual(self.outcome(second)["why"], "waiting")      # no new claim while draining
        self.run_jobs()
        self.keeper.tick()
        self.assertEqual(self.outcome(first)["o"], "delivered")
        self.assertTrue(self.keeper._drained())
        self.keeper._reexec()
        self.assertEqual(self.execs, [(sys.executable, [sys.executable, str(factory.SCRIPT), "keeper", "--state",
                                                        str(self.keeper.state)])])
        self.assertEqual(self.outcome(second)["why"], "waiting")      # for the new image
        self.assertEqual(self.fake.sent(self.lead).count(self.wires(first)[0]), 1)

    def test_a_withheld_result_or_a_running_check_holds_the_exec(self):
        self.keeper.draining = "new"
        self.keeper.unsettled = [("lead-dev", 1, self.lead, {"turn": 0})]
        self.assertFalse(self.keeper._drained())
        self.keeper.unsettled, self.keeper.ready_job = [], (1, None, "true")
        self.assertFalse(self.keeper._drained())
        self.keeper.ready_job = None
        self.assertTrue(self.keeper._drained())

    def test_a_failed_exec_goes_on_serving(self):
        def refuse(path, argv):
            raise OSError(8, "Exec format error")
        self.keeper._execv = refuse
        self.keeper.draining = "new"
        self.keeper._reexec()
        self.assertIsNone(self.keeper.draining)
        self.assertTrue(any("could not restart itself" in line for line in self.pane))
        ident = self.add("lead-dev", "after")
        self.keeper.tick()
        self.assertEqual(self.outcome(ident)["o"], "sending")         # claims again

    def test_an_unreadable_build_keeps_the_keeper(self):
        with patch.object(factory.pathlib.Path, "read_bytes", side_effect=OSError("gone")):
            self.keeper.tick()
        self.assertIsNone(self.keeper.draining)


@real_only
class RealMemberNoteTests(TeamCase):
    """phase_6.md §6.4: an actual member episode on the private real core, noted and delivered."""

    def test_a_blocked_member_is_noted_to_the_operator(self):
        operator, operator_log = self.terminal("operator", kind="operator")
        lead, _ = self.terminal("lead-dev")
        self.briefed("lead-dev", lead)
        self.hc.send(lead, "first line\nFAKE: blocks")
        self.state(lead, "blocked")
        self.keeper.tick()
        self.run_jobs()
        self.keeper.tick()
        records = [json.loads(line) for line in self.log.path.read_bytes().splitlines()]
        notes = [r for r in records if r["t"] == "msg" and r["kind"] == "note"]
        self.assertEqual([n["meta"]["what"] for n in notes], ["blocked:permission"])
        self.until(lambda: any(text.partition("\n")[2].startswith("lead-dev is blocked (permission)")
                               for text in self.inputs(operator, operator_log)), "the note in the operator's pane")


class KeeperTests(TeamCase):
    def deliver(self):
        for _ in range(2):
            self.keeper.tick()
            self.run_jobs()
        self.keeper.tick()

    def member(self, *, status="idle", briefed=True):
        term, agent_log = self.terminal("lead-dev", status=status)
        if briefed:
            self.briefed("lead-dev", term)
        return term, agent_log

    @fake_only
    def test_update_rides_in_full_with_the_next_ordinary_say_after_restart(self):
        term, agent_log = self.terminal("operator", kind="operator")
        self.fake.set_status(term, "idle", app="omp")
        first = self.add("operator", "deferred private body", no_wake=True)
        second = self.add("operator", "another deferred body", no_wake=True)
        before = self.hc.get(term)["turn"]
        self.deliver()
        self.assertEqual(self.inputs(term, agent_log), [])
        self.assertEqual(self.hc.get(term)["turn"], before)
        self.assertEqual(self.outcome(first, "operator")["o"], "queued")
        self.assertFalse(self.keeper.inflight)
        self.keeper.box = self.log.read_box()[1]  # rebuild the delivery view from durable records
        deliveries_before = self.keeper.box.deliveries
        wake = self.add("operator", "ordinary waking task")
        self.deliver()
        wire, = self.inputs(term, agent_log)
        self.assertEqual(wire, "\n".join(self.wires(first, second, wake, recipient="operator")))
        for ident in (first, second, wake):
            outcome = self.outcome(ident, "operator")
            self.assertEqual((outcome["o"], outcome["term"], outcome["turn"]),
                             ("delivered", term, self.outcome(wake, "operator")["turn"]))
        rows = {m["id"]: o for m, o in factory.inbox_rows(self.log, "operator", operator="operator")}
        self.assertEqual(factory.inbox_outcome(rows[first]), "delivered")
        self.assertEqual(self.log.read_box()[1].deliveries, deliveries_before + 3)
        self.deliver()
        self.assertEqual(self.inputs(term, agent_log), [wire])

    @fake_only
    def test_update_newer_than_an_unselected_ordinary_message_waits(self):
        operator, _ = self.terminal("operator", kind="operator")
        self.fake.set_status(operator, "idle", app="claude-code")
        old = self.add("operator", "old update", no_wake=True)
        wake = self.add("operator", "one wake")
        later = self.add("operator", "next wake")
        newest = self.add("operator", "new update", no_wake=True)
        self.keeper.tick()
        self.run_jobs()
        self.keeper.tick()
        first, = self.inputs(operator, None)
        self.assertTrue(first.startswith("\n".join(self.wires(old, wake, recipient="operator"))))
        self.assertIn(f"1 more message (#{newest})", first)
        self.assertNotIn(f"#{later}", first.partition("was waiting at this send")[0])
        self.assertEqual(self.outcome(wake, "operator")["o"], "delivered")
        self.assertEqual(self.outcome(newest, "operator")["o"], "sending")
        self.run_jobs()
        _, second = self.inputs(operator, None)
        self.assertEqual(second, "\n".join(self.wires(later, newest, recipient="operator")))

    @fake_only
    def test_steering_operator_overflow_notice_only_names_waiting_updates(self):
        operator, _ = self.terminal("operator", kind="operator")
        self.fake.set_status(operator, "idle", app="claude-code")
        for body in ("short update", "u" * 8000):
            with self.subTest(size=len(body)):
                update = self.add("operator", body, no_wake=True)
                anchor = self.add("operator", "a" * 1000)
                later = self.add("operator", "second ordinary message")
                previous = len(self.inputs(operator, None))
                self.deliver()
                wire = self.inputs(operator, None)[previous]
                if len(body) < 8000:
                    self.assertEqual(wire, "\n".join(self.wires(update, anchor, recipient="operator")))
                else:
                    self.assertIn(f"1 more message (#{update})", wire)
                    self.assertNotIn(f"#{later}", wire)
                    self.assertEqual(self.outcome(anchor, "operator")["missed"], [update])
                self.deliver()
                for ident in (update, anchor, later):
                    self.assertEqual(self.outcome(ident, "operator")["o"], "delivered")

    @fake_only
    def test_keeper_note_carries_no_update(self):
        operator, _ = self.terminal("operator", kind="operator")
        update = self.add("operator", "waiting update", no_wake=True)
        note = self.log.add("factory", ["operator"], "standalone note", kind="note")[0]
        self.deliver()
        self.assertEqual(self.inputs(operator, None), self.wires(note, recipient="operator"))
        self.assertEqual(self.outcome(note, "operator")["o"], "delivered")
        self.assertEqual(self.outcome(update, "operator")["o"], "queued")

    @fake_only
    def test_hold_at_claim_keeps_a_mixed_messages_member_copy_queued(self):
        term, agent_log = self.member()
        operator, _ = self.terminal("operator", kind="operator")
        update = self.log.add("pm", ["lead-dev", "operator"], "mixed message", no_wake=True)[0]
        claim = self.keeper.log.claim_many

        def held_before_claim(*args, **kwargs):
            factory.set_held(self.state_dir, ["lead-dev"], True)
            return claim(*args, **kwargs)

        with patch.object(self.keeper.log, "claim_many", side_effect=held_before_claim):
            self.deliver()
        self.assertEqual(self.inputs(term, agent_log), [])
        self.assertEqual(self.outcome(update)["o"], "queued")
        self.assertEqual(self.outcome(update, "operator")["o"], "queued")
        self.assertFalse(self.keeper.inflight)
        factory.set_held(self.state_dir, ["lead-dev"], False)
        self.deliver()
        self.assertEqual(self.inputs(term, agent_log), self.wires(update))
        self.assertEqual(self.inputs(operator, None), [])
        self.assertEqual(self.outcome(update)["o"], "delivered")

    @fake_only
    def test_mixed_send_with_a_lost_result_becomes_unconfirmed_once(self):
        term, agent_log = self.terminal("operator", kind="operator")
        update = self.add("operator", "full update body", no_wake=True)
        wake = self.add("operator", "waking message")
        original = self.keeper.hc.send

        def send_then_lose_reply(*args, **kwargs):
            original(*args, **kwargs)
            raise factory.HcDown(True, "send result lost")

        with patch.object(self.keeper.hc, "send", side_effect=send_then_lose_reply):
            self.deliver()
        self.assertEqual([self.outcome(ident, "operator")["o"] for ident in (update, wake)],
                         ["unconfirmed", "unconfirmed"])
        self.add("operator", "another ordinary wake")
        self.deliver()
        first, second = self.inputs(term, agent_log)
        self.assertIn("full update body", first)
        self.assertNotIn("full update body", second)

    @fake_only
    def test_a_dropped_anchor_cannot_leave_an_update_only_claim(self):
        term, agent_log = self.terminal("operator", kind="operator")
        update = self.add("operator", "full update body", no_wake=True)
        anchor = self.add("operator", "waking message")
        claim = self.keeper.log.claim_many

        def drop_before_claim(*args, **kwargs):
            self.log.drop_queued(self.log.read_box()[1], ["operator"], "dropped by operator", ids={anchor})
            return claim(*args, **kwargs)

        with patch.object(self.keeper.log, "claim_many", side_effect=drop_before_claim):
            self.deliver()
        self.assertEqual(self.inputs(term, agent_log), [])
        self.assertEqual(self.outcome(anchor, "operator")["o"], "dropped")
        self.assertEqual(self.outcome(update, "operator")["o"], "queued")

    @fake_only
    def test_update_that_misses_its_ride_becomes_ordinary(self):
        operator, _ = self.terminal("operator", kind="operator")
        self.fake.set_status(operator, "idle", app="codex")
        update = self.add("operator", "u" * 8000, no_wake=True)
        anchor = self.add("operator", "a" * 1000)
        self.keeper.tick()
        self.run_jobs()
        self.fake.set_status(operator, "working", app="codex")
        self.keeper.tick()
        wire, = self.inputs(operator, None)
        self.assertLessEqual(len(wire.encode("utf-8")), factory.BATCH_BYTES)
        self.assertTrue(wire.startswith(self.wires(anchor, recipient="operator")[0]))
        self.assertIn(f"1 more message (#{update})", wire)
        self.assertIn(CMD("inbox", "--for", "operator", "--id", update), wire)
        self.assertNotIn("uuuuu", wire)
        self.assertEqual(self.outcome(anchor, "operator")["missed"], [update])
        self.assertEqual(self.outcome(update, "operator")["why"], "busy")
        self.assertIn(f"#{update} missed its ride with #{anchor}: now ordinary", self.pane)

        # A new keeper recovers from the receipt and later busy record.
        replayed = self.log.read_box()[1]
        self.assertIn((update, "operator"), replayed.converted)
        self.keeper = factory.Keeper(self.state_dir, self.hc, self.clock, self.pane.append, self.jobs.append)
        self.keeper.title_out = io.StringIO()
        self.fake.set_status(operator, "idle", app="codex")
        view = factory.team_view(self.hc, self.team)
        quiet = {"meta": {"turns": {}, "deliveries": replayed.deliveries}}
        self.assertFalse(factory.rearmed(quiet, view, replayed, self.cfg))
        self.deliver()
        _, delivered = self.inputs(operator, None)
        self.assertEqual(delivered, self.wires(update, recipient="operator")[0])
        self.assertEqual(self.outcome(update, "operator")["o"], "delivered")
        self.assertTrue(factory.rearmed(quiet, view, self.log.read_box()[1], self.cfg))

    @fake_only
    def test_oversized_ordinary_anchor_converts_every_waiting_update(self):
        operator, _ = self.terminal("operator", kind="operator")
        updates = [self.add("operator", body, no_wake=True) for body in ("alpha update", "beta update")]
        anchor = self.add("operator", "A" * (factory.BATCH_BYTES + 1))
        self.keeper.tick()
        self.run_jobs()
        # Stop between the receipt and the next claim, as after a keeper crash.
        self.keeper._drain_results()
        wire, = self.inputs(operator, None)
        self.assertTrue(wire.startswith(self.wires(anchor, recipient="operator")[0]))
        self.assertNotIn("alpha update", wire)
        self.assertNotIn("beta update", wire)
        self.assertEqual(self.outcome(anchor, "operator")["missed"], updates)
        self.assertEqual(self.log.read_box()[1].converted, {(ident, "operator") for ident in updates})
        self.keeper = factory.Keeper(self.state_dir, self.hc, self.clock, self.pane.append, self.jobs.append)
        self.keeper.title_out = io.StringIO()
        self.deliver()
        self.assertTrue(all(self.outcome(ident, "operator")["o"] == "delivered" for ident in updates))

    @fake_only
    def test_refused_or_unconfirmed_paste_converts_nothing(self):
        self.terminal("operator", kind="operator")
        update = self.add("operator", "u" * 8000, no_wake=True)
        errors = (factory.HcError("status_mismatch", "busy"), factory.HcDown(True, "reply lost"))
        for error, expected in zip(errors, ("queued", "unconfirmed")):
            with self.subTest(error=error):
                anchor = self.add("operator", "a" * 1000)
                self.keeper.tick()
                with patch.object(self.keeper.hc, "send", side_effect=error):
                    self.run_jobs()
                self.keeper._drain_results()
                box = self.log.read_box()[1]
                self.assertEqual(box.outcome(anchor, "operator")["o"], expected)
                self.assertNotIn("missed", box.outcome(anchor, "operator"))
                self.assertFalse(box.converted)
                self.assertEqual(box.outcome(update, "operator")["o"], "queued")
                self.log.drop_queued(box, ["operator"], why="dropped by operator", ids={anchor})

    def test_queued_jobs_keep_their_own_recipient_and_text(self):
        lead, lead_log = self.member()
        reviewer, reviewer_log = self.terminal("reviewer")
        self.briefed("reviewer", reviewer)
        a = self.add("lead-dev", "first")
        b = self.add("reviewer", "second\n\n")
        self.keeper.tick()
        self.assertEqual(self.outcome(a)["o"], "sending")
        self.assertEqual(self.outcome(b, "reviewer")["o"], "sending")
        self.assertEqual(len(self.jobs), 2)
        self.run_jobs(reverse=True)
        self.keeper.tick()
        for term, agent_log, ident, recipient in ((lead, lead_log, a, "lead-dev"),
                                                  (reviewer, reviewer_log, b, "reviewer")):
            wanted = self.wires(ident, recipient=recipient)
            self.until(lambda term=term, agent_log=agent_log, wanted=wanted: self.inputs(term, agent_log) == wanted,
                       "one exact input")
        self.assertEqual(self.outcome(a)["o"], "delivered")
        self.assertEqual(self.outcome(b, "reviewer")["o"], "delivered")
        self.assertEqual(self.keeper.inflight, {})
        self.assertEqual(len(self.pane), 2)
        self.assertRegex(self.pane[0], rf"^\d\d:\d\d:\d\d #{b} @pm -> @reviewer delivered$")
        self.assertNotIn("second", "\n".join(self.pane))

    @fake_only
    def test_between_turns_batches_the_backlog_and_leaves_steering_alone(self):
        operator, _ = self.terminal("operator", kind="operator")
        member, _ = self.member()
        reviewer, _ = self.terminal("reviewer")
        self.briefed("reviewer", reviewer)
        self.fake.set_status(operator, "working", app="codex")
        self.fake.set_status(member, "working", app="omp")
        self.fake.set_status(reviewer, "working", app="claude-code")
        bodies = ("54 review again", "55 first update", "58 second update", "67 already merged", "70 next task")
        ids = tuple(self.log.add("pm", ["operator", "lead-dev", "reviewer"], body)[0] for body in bodies)
        self.keeper.tick()
        self.run_jobs()
        self.assertEqual(self.inputs(operator, None), [])
        self.assertEqual(self.inputs(member, None), [])
        self.assertEqual(self.inputs(reviewer, None), self.wires(ids[0], recipient="reviewer"))
        self.fake.set_status(operator, "done", app="codex")
        self.fake.set_status(member, "idle", app="omp")
        self.deliver()
        for terminal, name in ((operator, "operator"), (member, "lead-dev")):
            receipts = [self.outcome(ident, name) for ident in ids]
            self.assertEqual(self.inputs(terminal, None), ["\n".join(self.wires(*ids, recipient=name))])
            self.assertTrue(all(r["o"] == "delivered" and r["term"] == terminal for r in receipts))
            self.assertEqual(len({r["turn"] for r in receipts}), 1)

    @fake_only
    def test_stale_quiet_and_ready_notes_never_enter_a_batch(self):
        operator, _ = self.terminal("operator", kind="operator")
        self.fake.set_status(operator, "idle", app="codex")
        quiet = self.log.add("factory", ["operator"], "team quiet", kind="note", meta={"what": "quiet"})[0]
        first = self.add("operator", "there is work")
        middle = self.log.add("factory", ["operator"], "ready old work", kind="note",
                              meta={"what": "ready", "quiet_id": quiet})[0]
        second = self.add("operator", "different work")
        tail = self.log.add("factory", ["operator"], "ready still older work", kind="note",
                            meta={"what": "ready", "quiet_id": quiet})[0]
        self.deliver()
        self.assertEqual(self.inputs(operator, None), ["\n".join(self.wires(first, second, recipient="operator"))])
        for ident in (quiet, middle, tail):
            self.assertEqual(self.outcome(ident, "operator")["why"], "no longer true")

    @fake_only
    def test_lost_batch_reply_never_retypes_and_leaves_later_arrivals_independent(self):
        term, _ = self.member()
        self.fake.set_status(term, "idle", app="codex")
        ids = tuple(self.add("lead-dev", text) for text in ("first", "second", "third"))
        self.keeper.tick()
        self.assertEqual(self.keeper.inflight, {"lead-dev": ids})
        later = self.add("lead-dev", "arrived after claim")
        self.jobs.clear()
        self.hc.send(term, self.wires(ids[0])[0])
        self.keeper.results.put(("lead-dev", ids, term, factory.HcDown(True, "lost reply after typing a prefix")))
        self.deliver()
        self.assertEqual([self.outcome(i)["o"] for i in (*ids, later)],
                         ["unconfirmed", "unconfirmed", "unconfirmed", "delivered"])
        self.assertEqual(self.inputs(term, None), self.wires(ids[0], later))

    @fake_only
    def test_failed_claim_never_types_a_partial_batch(self):
        term, _ = self.member()
        self.fake.set_status(term, "idle", app="codex")
        first, second, third = (self.add("lead-dev", text) for text in ("first", "second", "third"))
        append = self.keeper.log._append

        def fail_last(record):
            if json.loads(record)["id"] == third:
                raise OSError("last claim could not be written")
            return append(record)

        with patch.object(self.keeper.log, "_append", side_effect=fail_last):
            self.keeper.tick()
        self.assertTrue(self.keeper.damaged)
        self.assertEqual(self.jobs, [])
        self.assertEqual(self.inputs(term, None), [])
        self.assertEqual([self.outcome(i)["o"] for i in (first, second, third)], ["sending", "sending", "queued"])
        self.clock.sleep(60)
        self.deliver()
        self.assertEqual([self.outcome(i)["o"] for i in (first, second, third)],
                         ["unconfirmed", "unconfirmed", "delivered"])
        self.assertEqual(self.inputs(term, None), self.wires(third))

    @fake_only
    def test_batch_claim_without_checkpoint_and_receipts_without_started_true(self):
        term, _ = self.member()
        self.fake.set_status(term, "idle", app="omp")
        ids = tuple(self.add("lead-dev", text) for text in ("first", "second", "third"))
        self.log.check_path.unlink()
        self.fake.rule("send", **{term: {"started": False}})
        with patch.object(factory.Log, "_write_checkpoint"):
            self.deliver()
        self.assertFalse(self.log.check_path.exists())
        self.assertEqual(self.inputs(term, None), ["\n".join(self.wires(*ids))])
        self.assertTrue(all(self.outcome(i)["o"] == "delivered" and self.outcome(i)["started"] is False for i in ids))

    @fake_only
    def test_overflow_names_and_preserves_the_whole_contiguous_tail(self):
        term, _ = self.member()
        self.fake.set_status(term, "idle", app="codex")
        first = self.add("lead-dev", "é" * 3500)
        middle = self.add("lead-dev", "ø" * 1000)
        rest = tuple(self.add("lead-dev", str(n)) for n in range(11))
        self.keeper.tick()
        queued = [self.outcome(i)["o"] for i in (middle, *rest)]
        self.assertEqual(queued, ["queued"] * 12)
        self.run_jobs()
        wire = self.inputs(term, None)[0]
        self.assertLessEqual(len(wire.encode("utf-8")), factory.BATCH_BYTES)
        self.assertTrue(wire.startswith(self.wires(first)[0] + "\n"))
        self.assertIn(f"12 more messages (#{middle} to #{rest[-1]})", wire)
        self.assertIn(CMD("inbox", "--for", "lead-dev", "--id", f"{middle}-{rest[-1]}"), wire)
        self.fake.set_status(term, "idle", app="codex")
        self.deliver()
        self.assertEqual(self.inputs(term, None)[1], "\n".join(self.wires(middle, *rest)))

    @fake_only
    def test_batch_settlement_retries_without_overwriting_a_committed_receipt(self):
        term, _ = self.member()
        self.fake.set_status(term, "idle", app="omp")
        first, second = (self.add("lead-dev", text) for text in ("first", "second"))
        self.keeper.tick()
        self.run_jobs()
        append = self.keeper.log._append

        def fail_second(record):
            if json.loads(record)["id"] == second:
                raise OSError("second receipt could not be written")
            return append(record)

        with patch.object(self.keeper.log, "_append", side_effect=fail_second):
            self.keeper.tick()
        self.assertFalse(self.keeper._drained())
        self.assertEqual((self.outcome(first)["o"], self.outcome(second)["o"]), ("delivered", "sending"))
        self.clock.sleep(60)
        self.keeper.tick()
        self.assertTrue(self.keeper._drained())
        self.assertEqual(self.outcome(second)["o"], "delivered")
        self.assertEqual(self.inputs(term, None), ["\n".join(self.wires(first, second))])
        outcome_rows = [r for r in self.log.read()[0] if r["t"] == "out" and r["id"] == first]
        self.assertEqual([r["o"] for r in outcome_rows], ["sending", "delivered"])

    @fake_only
    def test_held_head_does_not_delay_other_recipients_and_preserves_order(self):
        term, _ = self.member(status="working")
        operator, _ = self.terminal("operator", kind="operator")
        first = self.add("lead-dev")
        second = self.add("lead-dev", "second")
        other = self.log.add("factory", ["operator"], "heads up", kind="note", meta={"what": "error"})[0]
        self.keeper.tick()
        held = self.jobs.pop(0)
        self.run_jobs()
        self.keeper.tick()
        self.keeper.tick()
        self.assertEqual(self.outcome(other, "operator")["o"], "delivered")
        self.assertEqual(self.inputs(operator, None), self.wires(other, recipient="operator"))
        self.assertEqual(self.outcome(first)["o"], "sending")
        self.assertEqual(self.outcome(second)["why"], "waiting")
        self.assertEqual(sum("sending (held)" in line for line in self.pane), 1)
        self.assertEqual(self.inputs(term, None), [])
        held()
        self.keeper.tick()
        self.run_jobs()
        self.keeper.tick()
        self.assertEqual(self.inputs(term, None), self.wires(first, second))

    @fake_only
    def test_a_working_codex_operator_gets_both_messages_after_its_turn(self):
        """keeper.md §9 (#173): nothing is typed while a Codex operator works; the head reads busy once, the next
        waiting; both are delivered in one input when it is idle, through hc's idle guard."""
        operator, _ = self.terminal("operator", kind="operator")
        self.fake.set_status(operator, "working", app="codex")
        sends = []
        real_send = self.keeper.hc.send
        self.enterContext(patch.object(self.keeper.hc, "send",
                                       lambda term, text, cond=None: sends.append(cond) or real_send(term, text, cond)))
        first = self.add("operator", "first")
        second = self.add("operator", "second")
        for _ in range(3):
            self.keeper.tick()
        self.assertEqual((self.outcome(first, "operator")["why"], self.outcome(second, "operator")["why"]),
                         ("busy", "waiting"))
        self.assertEqual(sum(f"#{first} @pm -> @operator queued: busy" in line for line in self.pane), 1)
        self.assertEqual((self.jobs, self.inputs(operator, None)), ([], []))
        self.fake.set_status(operator, "idle", app="codex")
        self.deliver()
        outcomes = [self.outcome(ident, "operator") for ident in (first, second)]
        self.assertTrue(all(o["o"] == "delivered" and o["term"] == operator for o in outcomes), outcomes)
        self.assertEqual(outcomes[0]["turn"], outcomes[1]["turn"])
        self.assertEqual(self.inputs(operator, None), ["\n".join(self.wires(first, second, recipient="operator"))])
        self.assertEqual(sends, ["idle"])

    @fake_only
    def test_a_refused_idle_guard_requeues_the_same_message(self):
        """The operator starts working between the decision and the typing: hc refuses (status_mismatch, nothing
        typed), the same ID is queued busy, and it is delivered once when the turn ends."""
        operator, _ = self.terminal("operator", kind="operator")
        self.fake.set_status(operator, "idle", app="codex")
        ident = self.add("operator", "report")
        self.keeper.tick()
        self.assertEqual(self.outcome(ident, "operator")["o"], "sending")
        self.fake.set_status(operator, "working", app="codex")
        self.run_jobs()
        self.keeper.tick()
        self.assertEqual(self.outcome(ident, "operator"), {**self.outcome(ident, "operator"), "o": "queued",
                                                            "why": "busy"})
        self.assertEqual(self.inputs(operator, None), [])
        self.fake.set_status(operator, "done", app="codex")
        self.deliver()
        self.assertEqual(self.outcome(ident, "operator")["o"], "delivered")
        self.assertEqual(self.inputs(operator, None), self.wires(ident, recipient="operator"))

    @fake_only
    def test_a_codex_operator_in_done_is_sent_unguarded_and_a_codex_member_waits_its_turn(self):
        operator, _ = self.terminal("operator", kind="operator")
        self.fake.set_status(operator, "done", app="codex")
        term, _ = self.member()
        self.fake.set_status(term, "working", app="codex")
        sends = []
        real_send = self.keeper.hc.send
        self.enterContext(patch.object(self.keeper.hc, "send",
                                       lambda t, text, cond=None: sends.append((t, cond)) or real_send(t, text, cond)))
        to_operator, to_member = self.add("operator", "a"), self.add("lead-dev", "b")
        self.deliver()
        self.assertEqual(self.outcome(to_operator, "operator")["o"], "delivered")
        self.assertEqual(self.outcome(to_member)["why"], "busy")        # both roles (#173)
        self.assertEqual(self.inputs(term, None), [])
        self.fake.set_status(term, "idle", app="codex")
        self.deliver()
        self.assertEqual(self.outcome(to_member)["o"], "delivered")
        self.assertEqual(sorted(sends), sorted([(operator, None), (term, "idle")]))

    @fake_only
    def test_a_claude_code_member_still_takes_messages_mid_turn(self):
        term, _ = self.member()
        self.fake.set_status(term, "working", app="claude-code")
        ident = self.add("lead-dev", "steer")
        self.deliver()
        self.assertEqual(self.outcome(ident)["o"], "delivered")          # the steering control

    @fake_only
    def test_blocked_queues_the_head_once_then_delivers(self):
        term, _ = self.member(status="blocked")
        first = self.add("lead-dev")
        second = self.add("lead-dev", "second")
        self.keeper.tick()
        self.keeper.tick()
        self.assertEqual(self.outcome(first)["why"], "blocked")
        self.assertEqual(self.outcome(second)["why"], "waiting")
        self.assertEqual(len(self.pane), 1)
        self.fake.set_status(term, "idle")
        self.keeper.tick()
        self.run_jobs()
        self.keeper.tick()
        self.assertEqual(self.outcome(first)["o"], "delivered")
        self.assertEqual(self.outcome(second)["o"], "sending")

    @fake_only
    def test_shell_is_gone_and_never_receives_input(self):
        term, _ = self.member()
        self.fake.set_status(term, None)
        ident = self.add("lead-dev")
        self.keeper.tick()
        self.assertEqual(self.outcome(ident)["why"], "gone")
        self.assertFalse(self.jobs)

    @fake_only
    def test_operator_null_holds_then_latches_until_marked_again(self):
        operator, _ = self.terminal("operator", kind="operator", status=None)
        first = self.add("operator")
        second = self.add("operator", "second")
        self.keeper.tick()
        self.clock.sleep(factory.LATCH_AFTER - 1)
        self.keeper.tick()
        self.assertEqual(self.outcome(first, "operator")["why"], "waiting")
        self.fake.set_status(operator, "working")
        self.keeper.tick()
        self.assertEqual(self.hc.get(operator)["labels"]["factory.kind"], "operator")
        # Re-observe a new null episode while the first claim is outstanding.
        self.fake.set_status(operator, None)
        self.keeper.tick()
        self.clock.sleep(factory.LATCH_AFTER)
        self.jobs.clear()
        self.keeper.results.put(("operator", (first,), operator, factory.HcError("finished", "gone")))
        self.keeper.tick()
        self.assertEqual(self.outcome(first, "operator")["why"], "gone")
        self.assertEqual(self.outcome(second, "operator")["why"], "gone")
        self.assertEqual(self.hc.get(operator)["labels"]["factory.kind"], "operator-lost")
        self.fake.set_status(operator, "idle")
        self.keeper = factory.Keeper(self.state_dir, self.hc, self.clock, self.pane.append, self.jobs.append)
        self.keeper.tick()
        self.assertFalse(self.jobs)
        self.hc.label(operator, {"factory.kind": "operator"})
        self.keeper.tick()
        self.run_jobs()
        self.keeper.tick()
        self.run_jobs()
        self.keeper.tick()
        self.assertEqual(self.inputs(operator, None), self.wires(first, second, recipient="operator"))

    @fake_only
    def test_newest_brief_goes_first_and_redelivery_releases_not_ready(self):
        term, _ = self.member(status=None, briefed=False)
        message = self.add("lead-dev")
        superseded = self.add("lead-dev", "old brief", kind="brief")
        brief = self.add("lead-dev", "new brief", kind="brief")
        self.keeper.tick()
        self.assertEqual(self.outcome(superseded)["why"], "superseded")
        self.assertEqual(self.outcome(brief)["why"], "waiting")
        self.assertFalse(self.jobs)
        self.fake.set_status(term, "idle")
        self.keeper.tick()
        self.finish_job(term, brief, factory.HcDown(True, "lost reply"))
        self.keeper.tick()
        self.assertEqual(self.outcome(brief)["o"], "unconfirmed")
        self.assertEqual(self.outcome(message)["why"], "not ready")
        again = self.add("lead-dev", "try brief again", kind="brief")
        self.keeper.tick()
        self.run_jobs()
        self.keeper.tick()
        self.assertEqual(self.outcome(again)["o"], "delivered")
        self.assertEqual(self.outcome(message)["o"], "sending")
        self.run_jobs()
        self.keeper.tick()
        self.assertEqual(self.inputs(term, None), self.wires(again, message))

    def finish_job(self, term, ident, outcome, name="lead-dev"):
        self.assertEqual(len(self.jobs), 1)
        self.jobs.clear()
        self.keeper.results.put((name, (ident,), term, outcome))

    @fake_only
    def test_pretyping_failure_retries_without_reordering(self):
        term, _ = self.member()
        first = self.add("lead-dev")
        second = self.add("lead-dev", "later")
        self.keeper.tick()
        self.fake.set_status(term, "blocked")
        self.run_jobs()  # hc refuses, although the earlier view was ready
        self.keeper.tick()
        self.assertEqual(self.outcome(first)["why"], "blocked")
        self.assertEqual(self.outcome(second)["why"], "waiting")
        self.fake.set_status(term, "idle")
        self.keeper.tick()
        self.finish_job(term, first, factory.HcDown(False, "no bytes written"))
        self.keeper.tick()
        self.assertEqual(self.outcome(first)["o"], "sending")
        self.run_jobs()
        self.keeper.tick()
        self.run_jobs()
        self.keeper.tick()
        self.assertEqual(self.inputs(term, None), self.wires(first, second))

    @fake_only
    def test_note_result_blocked_is_dropped(self):
        operator, _ = self.terminal("operator", kind="operator")
        ident = self.log.add("factory", ["operator"], "quiet", kind="note", meta={"what": "quiet"})[0]
        self.keeper.tick()
        self.fake.set_status(operator, "blocked")
        self.run_jobs()
        self.keeper.tick()
        self.assertEqual(self.outcome(ident, "operator")["why"], "operator could not take it")
        self.assertFalse(self.inputs(operator, None))

    @fake_only
    def test_unsettled_terminal_refusal_requeues_and_the_next_send_delivers_once(self):
        """hc 0.1.20 refuses a fresh terminal whose output has not settled before typing anything (case 8 on a
        real Codex member): the pair waits and is sent again, never unconfirmed."""
        term, _ = self.member()
        refusal = factory.HcError("unavailable", f"{term} is still starting: its output has not settled",
                                  f"nothing was typed; check hc read {term}, then retry")
        ident = self.add("lead-dev")
        self.keeper.tick()
        with patch.object(self.hc, "send", side_effect=[refusal]):
            self.run_jobs()
        self.keeper.tick()                          # settles the refusal and claims the pair again
        records = [(r["o"], r.get("why")) for r in self.log.read_box()[0] if r["t"] == "out" and r["id"] == ident]
        self.assertEqual(records, [("sending", None), ("queued", "waiting"), ("sending", None)])
        self.assertFalse(self.inputs(term, None))
        self.run_jobs()
        self.keeper.tick()
        self.assertEqual(self.outcome(ident)["o"], "delivered")
        self.assertEqual(self.inputs(term, None), self.wires(ident))

    @fake_only
    def test_other_unavailable_replies_stay_unconfirmed(self):
        term, _ = self.member()
        for message in ("the core is shutting down", f"{term} is still starting",
                        "t999 is still starting: its output has not settled"):
            with self.subTest(message=message):
                ident = self.add("lead-dev")
                self.keeper.tick()
                with patch.object(self.hc, "send", side_effect=[factory.HcError("unavailable", message)]):
                    self.run_jobs()
                self.keeper.tick()
                self.assertEqual(self.outcome(ident)["o"], "unconfirmed")

    @fake_only
    def test_malformed_send_result_is_unconfirmed_and_frees_the_recipient(self):
        term, _ = self.member()
        results = ({}, {"turn": "1"}, {"turn": True}, {"turn": 1, "started": "yes"},
                   RuntimeError(), factory.HcDown(True, "lost reply"), {"turn": 2})
        for result in results:
            with self.subTest(result=result):
                ident = self.add("lead-dev")
                self.keeper.tick()
                with patch.object(self.hc, "send", side_effect=[result]):
                    self.run_jobs()
                self.keeper.tick()
                self.assertNotIn("lead-dev", self.keeper.inflight)
                expected = "delivered" if result == {"turn": 2} else "unconfirmed"
                self.assertEqual(self.outcome(ident)["o"], expected)
                if expected == "delivered":
                    self.assertIsNone(self.outcome(ident)["started"])

    @fake_only
    def test_refusal_before_stop_evidence_requeues_and_the_sweep_drops(self):
        term, _ = self.member()
        ident = self.add("lead-dev")
        self.keeper.tick()
        self.fake.finish(term)
        self.run_jobs()
        self.keeper.tick()
        self.assertEqual(self.outcome(ident)["why"], "gone")
        factory.mark_stopped(self.state_dir, [term], self.keeper.box)
        self.hc.rm(term)
        self.assertEqual(len(self.log.drop_queued(self.keeper.box, ["lead-dev"])), 1)
        self.assertEqual(self.outcome(ident)["o"], "dropped")

    @fake_only
    def test_refusal_after_stop_evidence_is_dropped_directly(self):
        for result in (factory.HcError("finished", "gone"), factory.HcError("not_found", "gone"),
                       factory.HcError("blocked", "permission"), factory.HcDown(False, "unsent")):
            with self.subTest(result=result):
                term, _ = self.member()
                ident = self.add("lead-dev")
                self.keeper.tick()
                self.fake.finish(term)
                factory.mark_stopped(self.state_dir, [term], self.keeper.box)
                self.hc.rm(term)
                self.assertEqual(self.log.drop_queued(self.keeper.box, ["lead-dev"]), [])
                replacement, _ = self.member()
                self.finish_job(term, ident, result)
                self.keeper.tick()
                self.assertEqual(self.outcome(ident)["why"], "stopped by down")
                self.assertFalse(self.inputs(replacement, None))
                self.assertFalse(self.jobs)
                self.fake.remove(replacement)

    @fake_only
    def test_replaced_terminal_without_stop_evidence_receives_the_message_after_brief(self):
        term, _ = self.member()
        ident = self.add("lead-dev")
        self.keeper.tick()
        self.fake.remove(term)
        replacement, _ = self.member(status=None, briefed=False)
        self.run_jobs()
        with patch.object(self.keeper.log, "locked", wraps=self.keeper.log.locked) as lock:
            self.keeper._drain_results()
            lock.assert_called_once_with(exclusive=True)
        self.assertEqual(self.outcome(ident)["why"], "gone")
        self.keeper.tick()
        self.assertFalse(self.jobs)
        self.briefed("lead-dev", replacement)
        self.fake.set_status(replacement, "idle")
        self.keeper.tick()
        self.run_jobs()
        self.keeper.tick()
        self.assertEqual(self.inputs(replacement, None), self.wires(ident))

    @fake_only
    def test_receipt_and_uncertain_results_ignore_stop_evidence(self):
        term, _ = self.member()
        for result, expected in (({"turn": 10, "started": True}, "delivered"),
                                 (factory.HcDown(True, "lost"), "unconfirmed")):
            ident = self.add("lead-dev")
            self.keeper.tick()
            factory.mark_stopped(self.state_dir, [term], self.keeper.box)
            self.finish_job(term, ident, result)
            self.keeper.tick()
            self.assertEqual(self.outcome(ident)["o"], expected)
        factory.mark_stopped(self.state_dir, ["t99"], self.keeper.box)
        self.assertEqual(factory.read_team(self.state_dir)["stopped"], ["t99"])

    @fake_only
    def test_missing_or_unreadable_metadata_withholds_settlement(self):
        for missing in (False, True):
            with self.subTest(missing=missing):
                term, _ = self.member()
                ident = self.add("lead-dev")
                self.keeper.tick()
                self.fake.finish(term)
                factory.mark_stopped(self.state_dir, [term], self.keeper.box)
                self.hc.rm(term)
                self.log.drop_queued(self.keeper.box, ["lead-dev"])
                replacement, _ = self.member()
                later = self.add("lead-dev", "later")
                path = self.state_dir / "team.json"
                data = path.read_bytes()
                if missing:
                    path.unlink()
                else:
                    path.write_text("{")
                self.finish_job(term, ident, factory.HcError("finished", "gone"))
                self.keeper.tick()
                self.keeper.tick()
                self.assertEqual(self.keeper.inflight, {"lead-dev": (ident,)})
                self.assertEqual(len(self.keeper.unsettled), 1)
                self.assertEqual(self.outcome(ident)["o"], "sending")
                self.assertEqual(self.outcome(later)["why"], "waiting")
                self.assertFalse(self.keeper.stop)
                self.assertFalse(self.jobs)
                path.write_bytes(data)
                self.keeper.tick()
                self.run_jobs()
                self.keeper.tick()
                self.assertEqual(self.outcome(ident)["o"], "dropped")
                self.assertEqual(self.outcome(later)["o"], "delivered")
                self.assertEqual(self.inputs(replacement, None), self.wires(later))
                self.fake.remove(replacement)

    @fake_only
    def test_withheld_result_becomes_unconfirmed_on_restart(self):
        term, _ = self.member()
        ident = self.add("lead-dev")
        self.keeper.tick()
        path = self.state_dir / "team.json"
        data = path.read_bytes()
        path.unlink()
        self.finish_job(term, ident, factory.HcError("finished", "gone"))
        self.keeper.tick()
        self.assertTrue(self.keeper.unsettled)
        path.write_bytes(data)
        restart = factory.Keeper(self.state_dir, self.hc, self.clock, self.pane.append, self.jobs.append)
        self.assertTrue(restart._load())
        restart._recover("keeper restarted during the send")
        restart.tick()
        self.assertEqual(self.outcome(ident)["o"], "unconfirmed")
        self.assertFalse(self.jobs)
        self.assertFalse(self.inputs(term, None))

    @fake_only
    def test_repaired_payload_is_reselected_before_the_claim(self):
        term, _ = self.member()
        ident = self.add("lead-dev")
        claim = self.keeper.log.claim_many

        def change_before_claim(box, recipient, messages, terminal, **options):
            before = self.log.path.stat()
            self.log.path.write_bytes(self.log.path.read_bytes().replace(b'"first"', b'"fixed"'))
            os.utime(self.log.path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000))
            return claim(box, recipient, messages, terminal, **options)

        with patch.object(self.keeper.log, "claim_many", side_effect=change_before_claim):
            self.keeper.tick()
        self.assertFalse(self.jobs)
        self.assertEqual(self.outcome(ident)["o"], "queued")
        self.keeper.tick()
        self.run_jobs()
        self.keeper.tick()
        self.assertEqual(self.inputs(term, None), self.wires(ident))

    @fake_only
    def test_failed_sending_record_recovers_without_restart(self):
        term, _ = self.member()
        first = self.add("lead-dev")
        second = self.add("lead-dev", "later")
        append = self.keeper.log._append

        def visible_but_unsynced(data):
            _, end = append(data)
            return "visible", end

        with patch.object(self.keeper.log, "_append", side_effect=visible_but_unsynced):
            self.keeper.tick()
        self.assertTrue(self.keeper.damaged)
        self.assertEqual(self.outcome(first)["o"], "sending")
        self.assertEqual(self.outcome(second)["why"], "waiting")
        self.assertFalse(self.jobs)
        self.clock.sleep(59)
        self.keeper.tick()
        self.assertFalse(self.jobs)
        self.clock.sleep(1)
        self.keeper.tick()
        self.assertEqual(self.outcome(first)["o"], "unconfirmed")
        self.assertEqual(self.outcome(second)["o"], "sending")
        self.run_jobs()
        self.keeper.tick()
        self.assertEqual(self.inputs(term, None), self.wires(second))

    @fake_only
    def test_managed_file_is_removed_after_its_last_delivery(self):
        lead, _ = self.member()
        reviewer, _ = self.terminal("reviewer")
        self.briefed("reviewer", reviewer)
        path = self.state_dir / "messages" / "pm" / "done.md"
        path.parent.mkdir(parents=True)
        path.write_text("exact")
        ident = self.log.add("pm", ["lead-dev", "reviewer"], "exact", file=str(path))[0]
        self.keeper.tick()
        held = self.jobs.pop()
        self.run_jobs()
        self.keeper.tick()
        self.assertTrue(path.exists())
        self.assertEqual(self.outcome(ident)["o"], "delivered")
        held()
        self.keeper.tick()
        self.assertFalse(path.exists())
        self.assertEqual(self.inputs(lead, None), self.wires(ident, recipient="lead-dev"))
        self.assertEqual(self.inputs(reviewer, None), self.wires(ident, recipient="reviewer"))

    @fake_only
    def test_bad_factory_toml_keeps_last_config(self):
        term, _ = self.member()
        self.keeper.tick()
        (self.root / factory.CONF).write_text("[invalid")
        ident = self.add("lead-dev")
        with contextlib.redirect_stderr(io.StringIO()):
            self.keeper.tick()
        self.run_jobs()
        with contextlib.redirect_stderr(io.StringIO()):
            self.keeper.tick()
        self.assertEqual(self.outcome(ident)["o"], "delivered")
        self.assertEqual(self.inputs(term, None), self.wires(ident))
        self.assertEqual(sum(line.startswith("factory.toml:") for line in self.pane), 1)

    @fake_only
    def test_keeper_touches_beat_during_hold_and_unknown_team(self):
        self.member()
        ident = self.add("lead-dev")
        beat = self.state_dir / "keeper.beat"
        path = self.state_dir / "team.json"
        data = path.read_bytes()
        with beat.open("wb") as stream:
            self.keeper._beat_fd = stream.fileno()
            self.keeper.tick()
            self.assertEqual(self.outcome(ident)["o"], "sending")
            path.write_text("{")
            for stamp in (1, 2):
                os.utime(beat, (stamp, stamp))
                self.keeper.tick()
                self.assertGreater(beat.stat().st_mtime, stamp)
                self.assertFalse(self.keeper.stop)
        self.keeper._beat_fd = None
        self.assertEqual(sum(line.startswith("team.json:") for line in self.pane), 1)
        path.write_bytes(data)
        self.run_jobs()
        self.keeper.tick()
        self.assertEqual(self.outcome(ident)["o"], "delivered")

    @fake_only
    def test_second_keeper_exits_without_taking_over(self):
        keeper_term, _ = self.terminal("keeper", kind="keeper")
        (self.state_dir / "keeper.beat").write_text("original")
        with (self.state_dir / "keeper.lock").open("wb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with patch.dict(os.environ, {"HC_TERMINAL_ID": keeper_term}):
                self.assertEqual(self.keeper.run(), 0)
        self.assertEqual(self.pane, ["keeper already running"])
        self.assertEqual((self.state_dir / "keeper.beat").read_text(), "original")
        self.assertFalse(self.hc._closed)

    @fake_only
    def test_startup_damage_keeps_the_beat_and_recovers_after_repair(self):
        keeper_term, _ = self.terminal("keeper", kind="keeper")
        self.member()
        ident = self.add("lead-dev")
        healthy = self.log.path.read_bytes()
        self.log.path.write_bytes(b"{}\n" + healthy)
        tick = self.keeper.tick

        def repair_then_continue():
            self.assertTrue(self.keeper.damaged)
            self.assertFalse(self.jobs)
            self.assertEqual((self.state_dir / "keeper.beat").read_text().split()[2], keeper_term)
            self.log.path.write_bytes(healthy)
            self.clock.sleep(60)
            tick()
            self.run_jobs()
            tick()
            self.keeper.stop = "test completed"

        with (patch.dict(os.environ, {"HC_TERMINAL_ID": keeper_term}),
              patch.object(self.keeper, "tick", side_effect=repair_then_continue),
              patch.object(self.keeper, "_recover", wraps=self.keeper._recover) as recovery):
            self.assertEqual(self.keeper.run(), 0)
        recovery.assert_called_once_with("keeper could not record the send")
        self.assertEqual(self.outcome(ident)["o"], "delivered")
        self.assertTrue(self.hc._closed)

    @fake_only
    def test_stop_prevents_sends_and_run_always_kills_children(self):
        term, _ = self.member()
        ident = self.add("lead-dev")
        self.keeper.stop = "signal"
        self.keeper.tick()
        self.assertEqual(self.outcome(ident)["why"], "waiting")
        self.assertFalse(self.jobs)
        self.keeper.stop = None
        self.keeper.tick()
        self.assertEqual(len(self.jobs), 1)
        self.keeper.stop = "signal"
        self.run_jobs()
        self.assertFalse(self.inputs(term, None))
        self.keeper.stop = None
        keeper_term, _ = self.terminal("keeper", kind="keeper")
        with (patch.dict(os.environ, {"HC_TERMINAL_ID": keeper_term}),
              patch.object(self.keeper, "tick", side_effect=RuntimeError("tick failed"))):
            self.assertEqual(self.keeper.run(), 0)
        self.assertTrue(self.hc._closed)
        self.assertEqual(self.pane[-1], "keeper stopping: tick failed")

    @fake_only
    def test_keeper_lock_and_beat_do_not_follow_links(self):
        keeper_term, _ = self.terminal("keeper", kind="keeper")
        outside = self.root / "outside"
        outside.write_text("keep")
        for filename in ("keeper.lock", "keeper.beat"):
            with self.subTest(filename=filename):
                path = self.state_dir / filename
                path.symlink_to(outside)
                keeper = factory.Keeper(self.state_dir, factory.Hc(), emit=self.pane.append)
                with patch.dict(os.environ, {"HC_TERMINAL_ID": keeper_term}):
                    self.assertEqual(keeper.run(), 0)
                self.assertTrue(path.is_symlink())
                self.assertIn(filename, self.pane[-1])
                self.assertEqual(outside.read_text(), "keep")
                path.unlink()

    @fake_only
    def test_stopped_team_keeps_running_for_reachable_operators_pending_messages(self):
        term, _ = self.terminal("operator", kind="operator", status="blocked")
        ident = self.add("operator")
        factory.update_team(self.state_dir, up=False)
        self.keeper.tick()
        self.assertIsNone(self.keeper.stop)
        self.assertEqual(self.outcome(ident, "operator")["why"], "blocked")
        self.fake.set_status(term, "idle")
        self.keeper.tick()
        self.run_jobs()
        self.keeper.tick()
        self.assertEqual(self.outcome(ident, "operator")["o"], "delivered")
        self.assertEqual(self.keeper.stop, "team is down")


@fake_only
class EnsureKeeperTests(TeamCase):
    def beat(self, terminal, version=factory.VERSION, age=0):
        path = self.state_dir / "keeper.beat"
        path.write_text(f"42 {version} {terminal}\n")
        stamp = self.clock.time() - age
        os.utime(path, (stamp, stamp))
        return path

    def ensure(self, **kwargs):
        return factory.ensure_keeper(self.cfg, self.state_dir, self.hc, factory.View([]), **kwargs)

    def test_starts_missing_keeper_with_labelled_terminal_and_waits_for_beat(self):
        run = self.hc.run

        def start(*args, **kwargs):
            result = run(*args, **kwargs)
            self.beat(result["address"])
            return result

        with (patch.object(factory, "time", self.clock),
              patch.object(self.hc, "run", side_effect=start),
              patch.dict(os.environ, {"HC_BIN": self.hc.bin or factory.HC})):
            terminal = self.ensure()
            self.assertEqual(factory.read_beat(self.state_dir), (42, factory.VERSION, terminal, 0))
        request = self.fake.calls("terminal.run")[0]["params"]
        self.assertEqual(request["argv"], [sys.executable, str(factory.SCRIPT), "keeper", "--state",
                                          str(self.state_dir)])
        self.assertEqual(request["labels"], {"factory.team": self.team, "factory.kind": "keeper",
                                             "factory.dir": str(self.state_dir), "factory.version": factory.VERSION,
                                             "name": "keeper"})
        self.assertEqual(request["cwd"], str(self.root))
        self.assertTrue(request["no_parent"])
        self.assertTrue(request["no_notify"])
        self.assertEqual(request["env"]["HC_BIN"], factory.HC)
        self.assertEqual(self.clock.now, 0)

    def test_leaves_young_keeper_alone_even_if_a_beat_is_missing_or_names_another_terminal(self):
        keeper, _ = self.terminal("keeper", kind="keeper", status=None)
        with patch.object(factory, "time", self.clock):
            self.assertEqual(self.ensure(), keeper)
            self.beat("t999")
            self.assertEqual(self.ensure(), keeper)
        self.assertEqual(self.fake.calls("terminal.run"), [])
        self.assertEqual(self.fake.calls("terminal.kill"), [])

    def test_other_version_is_alive_when_its_beat_is_fresh(self):
        keeper, _ = self.terminal("keeper", kind="keeper", status=None)
        self.clock.sleep(factory.BEAT_STALE + 1)
        self.beat(keeper, version="older")
        with patch.object(factory, "time", self.clock):
            self.assertEqual(self.ensure(), keeper)
        self.assertEqual(self.fake.calls("terminal.kill"), [])

    def test_kills_hung_keeper_by_terminal_id_and_removes_old_finished_records(self):
        keeper, _ = self.terminal("keeper", kind="keeper", status=None)
        finished, _ = self.terminal("keeper", kind="keeper", status=None)
        self.fake.finish(finished)
        unrelated, _ = self.terminal("lead-dev")
        self.clock.sleep(factory.BEAT_STALE + 1)
        self.beat(unrelated)
        with patch.object(factory, "time", self.clock):
            replacement = self.ensure()
        self.assertNotEqual(replacement, keeper)
        self.assertEqual(self.fake.calls("terminal.kill")[0]["params"], {"terminal": keeper})
        self.assertEqual({req["params"]["terminal"] for req in self.fake.calls("terminal.rm")}, {keeper, finished})
        self.assertEqual(self.hc.get(unrelated)["state"], "live")

    def test_reports_keeper_that_exits_at_start_and_removes_it(self):
        run = self.hc.run

        def start(*args, **kwargs):
            result = run(*args, **kwargs)
            self.fake.screen(result["address"], "older output\n\nobserved startup error\n\n")
            self.fake.finish(result["address"])
            return result

        with patch.object(self.hc, "run", side_effect=start):
            with self.assertRaisesRegex(factory.Problem, "the keeper did not start: observed startup error"):
                self.ensure()
        self.assertEqual(self.hc.list(self.team), [])

    def test_leaves_stopped_team_stopped_unless_forced_or_operator_has_pending(self):
        factory.update_team(self.state_dir, up=False)
        self.add("lead-dev")
        self.assertIsNone(self.ensure())
        self.assertFalse(self.fake.calls("terminal.run"))
        with patch.object(factory, "time", self.clock):
            first = self.ensure(force=True)
        self.fake.remove(first)
        self.add("operator")
        with patch.object(factory, "time", self.clock):
            self.assertNotEqual(self.ensure(), first)
        self.assertEqual(len(self.fake.calls("terminal.run")), 2)

    def test_serializes_two_starters(self):
        # Separate descriptors in separate processes, both initially with no keeper in their view.
        script = """import importlib.util, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("factory", sys.argv[1])
f = importlib.util.module_from_spec(spec)
spec.loader.exec_module(f)
f.KEEPER_START = 0.5
print(f.ensure_keeper(f.Config(sys.argv[2]), Path(sys.argv[3]), f.Hc(), f.View([])))
"""
        env = {**os.environ, "HC_BIN": factory.HC}
        argv = [sys.executable, "-c", script, str(SCRIPT), str(self.root), str(self.state_dir)]
        with (subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as first,
              subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as second):
            results = [child.communicate(timeout=10) for child in (first, second)]
            self.assertEqual((first.returncode, second.returncode), (0, 0), results)
        self.assertEqual(results[0], results[1])
        self.assertEqual(len(self.fake.calls("terminal.run")), 1)

    def test_start_lock_waits_at_most_fifteen_seconds(self):
        with (self.state_dir / "keeper.start").open("wb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with patch.object(factory, "time", self.clock):
                with self.assertRaisesRegex(factory.Problem, "another command is starting the keeper"):
                    self.ensure()
        self.assertGreaterEqual(self.clock.now, 15)
        self.assertLess(self.clock.now, 15.2)
        self.assertFalse(self.fake.calls("terminal.run"))

    def test_start_lock_refuses_a_symlink(self):
        outside = self.root / "outside"
        outside.write_text("keep")
        (self.state_dir / "keeper.start").symlink_to(outside)
        with self.assertRaisesRegex(OSError, "keeper.start"):
            self.ensure()
        self.assertEqual(outside.read_text(), "keep")
        self.assertFalse(self.fake.calls("terminal.run"))

    def test_read_beat_requires_the_full_record(self):
        self.assertIsNone(factory.read_beat(self.state_dir))
        path = self.beat("t1")
        for data in (b"", b"42 too short? too long", b"x version t1", b"\xff"):
            with self.subTest(data=data):
                path.write_bytes(data)
                self.assertIsNone(factory.read_beat(self.state_dir))


@fake_only
class LiveTeamCase(TeamCase):
    """A team whose operator pane runs commands and whose lead-dev is up."""

    deliver = TeamCommandTests.deliver
    drive_briefs = TeamCommandTests.drive_briefs
    cmd = TeamCommandTests.cmd
    member_terms = TeamCommandTests.member_terms

    def setUp(self):
        super().setUp()                                               # TeamCommandTests.setUp's environment
        bin_ = self.env.root / "bin"
        self.enterContext(patch.dict(os.environ, {"PATH": f"{bin_}:{os.environ.get('PATH', '')}",
                                                  "HOME": self.env.env["HOME"],
                                                  "FAKE_MODELS": self.env.env["FAKE_MODELS"]}))
        self.enterContext(patch.object(factory, "ensure_keeper", lambda *args, **kwargs: "keeper"))
        real = factory.wait_outcomes

        def wait(log, ident, recipients, offset, timeout=factory.SAY_WAIT):
            self.deliver()
            return real(log, ident, recipients, offset, 0)
        self.enterContext(patch.object(factory, "wait_outcomes", wait))
        self.drive_briefs()
        self.operator = self.fake.add({}, "working")
        for name in self.cfg.members:
            self.fake.on_run(name, status="idle")
        self.beat = (1, factory.VERSION, "keeper", 0.0)
        self.enterContext(patch.object(factory, "read_beat", lambda state: self.beat))
        code, _, self.first_up_err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 0)
        self.term = self.member_terms()["lead-dev"]


class CancelTests(LiveTeamCase):
    """cancel, down --cancel, up and brief --send for a held member, and release (#244, plan B §§5.3-5.5)."""

    def held(self):
        return factory.read_team(self.state_dir).get("held") or {}

    def interrupts(self):
        return [c for c in self.fake.calls("terminal.interrupt")]

    def notices(self):
        return [m for m in self.log.read()[0] if m["t"] == "msg" and m.get("meta") == {"what": "cancel"}]

    def test_cancel_and_down_cancel_list_the_scoped_reply_waiver(self):
        first = self.log.add("operator", ["lead-dev"], "question during first task", needs_reply=True)[0]
        self.deliver()
        self.assertEqual(self.outcome(first)["o"], "delivered")
        code, out, err = self.cmd(self.operator, "cancel", "lead-dev")
        self.assertEqual(code, 0, out + err)
        self.assertIn(f"Reply no longer requested from lead-dev for #{first}.", out)
        self.assertEqual(self.cmd(self.operator, "release", "lead-dev")[0], 0)
        second = self.log.add("operator", ["lead-dev"], "question on the next task", needs_reply=True)[0]
        self.deliver()
        waiting = self.log.add("operator", ["lead-dev"], "unclaimed question", needs_reply=True)[0]
        code, out, err = self.cmd(self.operator, "down", "lead-dev", "--cancel")
        self.assertEqual(code, 0, out + err)
        self.assertIn(f"Reply no longer requested from lead-dev for #{second}.", out)
        self.assertNotIn(f"Reply no longer requested from lead-dev for #{waiting}", out)
        self.assertEqual(factory.read_team(self.state_dir)["reply_waived"], {"lead-dev": [first, second]})
        self.assertEqual(self.outcome(waiting)["o"], "queued")

    def test_cancel_working_member_ends_turn_holds_and_notifies(self):
        self.fake.set_status(self.term, "working", app="claude-code")
        turn = self.hc.get(self.term)["turn"]
        during = self.log.add("pm", ["lead-dev"], "steered into the running turn")[0]
        self.deliver()
        self.assertEqual(self.outcome(during)["turn"], turn)
        code, out, err = self.cmd(self.operator, "cancel", "lead-dev", "wrong ticket")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(list(self.held()), ["lead-dev"])
        self.assertEqual(self.interrupts()[0]["params"], {"terminal": self.term, "timeout": 5})
        notice = self.notices()[-1]
        self.assertEqual(notice["text"], factory.cancel_text("operator", "wrong ticket", [during]))
        lines = out.splitlines()
        self.assertEqual(lines[0], "@lead-dev: its turn ended (stopped by cancel, or it finished as cancel pressed"
                                   " the stop key)")
        self.assertIn(f"cancel notice: message {notice['id']} delivered", out)
        self.assertIn(f"reached @lead-dev during that turn, it may still act on them: #{during}", out)
        self.assertIn("held: 0 messages waiting for @lead-dev; nothing was dropped", out)
        self.assertIn("Factory undid nothing. Check ", out)
        self.assertIn(CMD("release", "lead-dev"), out)

    def test_cancel_unconfirmed_says_so_and_exits_1(self):
        for scripted in ("still_working", "unknown", "stopped"):      # stopped with no turn change counts too
            with self.subTest(outcome=scripted):
                self.fake.set_status(self.term, "working", app="claude-code")
                with self.fake.state() as state:
                    state["rules"]["interrupt"] = {self.term: scripted}
                code, out, _ = self.cmd(self.operator, "cancel", "lead-dev")
                self.assertEqual(code, 1)
                self.assertIn(f"@lead-dev: could not confirm its turn ended ({scripted})", out)
                self.assertIn("lead-dev", self.held())
        with patch.object(factory.Hc, "interrupt", side_effect=factory.HcDown(False, "socket gone")):
            code, out, _ = self.cmd(self.operator, "cancel", "lead-dev")
        self.assertEqual(code, 1)
        self.assertIn("could not confirm its turn ended (hc is not reachable: socket gone)", out)
        code, out, _ = self.cmd(self.operator, "say", "lead-dev", "more work")   # @reviewer on #262: no claim
        self.assertIn("queued (held): a cancel was requested for @lead-dev, which may still be finishing its turn", out)
        self.assertNotIn("cancelled", out)

    def test_cancel_blocked_or_idle_member_presses_nothing(self):
        code, out, _ = self.cmd(self.operator, "cancel", "lead-dev")
        self.assertEqual(code, 0)
        self.assertIn("@lead-dev: was not working", out)
        self.fake.set_status(self.term, "blocked", app="claude-code")
        code, out, _ = self.cmd(self.operator, "cancel", "lead-dev")
        self.assertEqual(code, 1)
        self.assertIn("@lead-dev: is blocked on a dialog; Factory pressed nothing. Answer or dismiss it in its pane",
                      out)
        self.assertEqual(self.interrupts(), [])
        code, out, _ = self.cmd(self.operator, "say", "lead-dev", "more work")   # still no claim that it stopped
        self.assertIn("a cancel was requested for @lead-dev, which may still be finishing its turn", out)
        self.assertNotIn("cancelled", out)

    def test_cancel_between_turns_notice_waits_busy_when_turn_did_not_end(self):
        self.fake.set_status(self.term, "working", app="codex")
        with self.fake.state() as state:
            state["rules"]["interrupt"] = {self.term: "still_working"}
        code, out, _ = self.cmd(self.operator, "cancel", "lead-dev")
        self.assertEqual(code, 1)
        notice = self.notices()[-1]["id"]
        self.assertIn(f"cancel notice: message {notice} queued (busy): Factory will deliver it when @lead-dev's turn"
                      " ends.", out)
        self.fake.set_status(self.term, "idle", app="codex")
        self.deliver()
        self.assertEqual(self.outcome(notice)["o"], "delivered")      # the notice passes the hold

    def test_cancel_lists_messages_in_flight(self):
        flying = self.log.add("pm", ["lead-dev"], "claimed before the hold")[0]
        self.keeper.tick()                                            # claimed, not typed yet
        self.assertEqual(self.outcome(flying)["o"], "sending")
        jobs, self.jobs[:] = list(self.jobs), []
        with patch.object(factory, "wait_outcomes", lambda log, ident, names, offset, timeout=0:
                          {n: {"o": "queued", "why": "waiting"} for n in names}):
            code, out, _ = self.cmd(self.operator, "cancel", "lead-dev")
        self.assertIn(f"being delivered when the hold began, they may still arrive: #{flying}", out)
        for job in jobs:
            job()
        self.deliver()
        self.assertEqual(self.outcome(flying)["o"], "delivered")      # its claim came first: honest outcome

    def test_cancel_notice_not_stored_or_uncertain(self):
        add = factory.Log.add
        for error, expected, resend in (
                (factory.NotStored(False, "disk full"), "@lead-dev is held, but the cancel notice was not sent", True),
                (OSError("storage outcome unknown"), "@lead-dev is held. A cancel notice may have reached it", False)):
            with self.subTest(error=error):
                def failing(log, *args, **kwargs):
                    if kwargs.get("meta") == {"what": "cancel"}:
                        raise error
                    return add(log, *args, **kwargs)
                with patch.object(factory.Log, "add", failing):
                    code, out, _ = self.cmd(self.operator, "cancel", "lead-dev")
                self.assertEqual(code, 1)
                self.assertIn(expected, out)
                self.assertEqual(f"Run {CMD('cancel', 'lead-dev')} again" in out, resend)
                self.assertIn("lead-dev", self.held())

    def test_cancel_again_resends_notice_without_a_second_press_when_idle(self):
        self.fake.set_status(self.term, "working", app="claude-code")
        self.assertEqual(self.cmd(self.operator, "cancel", "lead-dev")[0], 0)
        since = self.held()["lead-dev"]
        code, out, _ = self.cmd(self.operator, "cancel", "lead-dev")
        self.assertEqual(code, 0)
        self.assertEqual(len(self.interrupts()), 1)
        self.assertEqual(len(self.notices()), 2)
        self.assertEqual(self.held()["lead-dev"], since)

    def test_cancel_and_down_cancel_refused_while_an_older_keeper_serves(self):
        self.fake.set_status(self.term, "working", app="claude-code")
        self.beat = (1, "0123456789ab", "keeper", 0.0)
        for argv in (("cancel", "lead-dev"), ("down", "lead-dev", "--cancel")):
            with self.subTest(argv=argv):
                code, out, err = self.cmd(self.operator, *argv)
                self.assertEqual(code, 2, out + err)
                self.assertIn("the keeper still runs Factory 0123456789ab", err)
        self.assertEqual((self.held(), self.interrupts(), self.notices()), ({}, [], []))
        self.assertEqual(self.member_terms(), {"lead-dev": self.term})

    def test_cancel_refusals(self):
        code, _, err = self.cmd(self.term, "cancel", "lead-dev")
        self.assertEqual((code, "run cancel from the operator's pane" in err), (2, True))
        code, _, err = self.cmd(self.operator, "cancel", "nobody")
        self.assertEqual((code, "@nobody is not on the team" in err), (2, True))
        self.assertEqual(self.cmd(self.operator, "down", "lead-dev")[0], 0)
        code, _, err = self.cmd(self.operator, "cancel", "lead-dev")
        self.assertEqual(code, 2)
        self.assertIn(f"@lead-dev is not running; to hold its queue run {CMD('down', 'lead-dev', '--cancel')}", err)
        self.assertEqual(self.held(), {})

    def test_cancel_reason_from_file(self):
        reason = self.root / "why.md"
        reason.write_text("the plan changed\n")
        self.assertEqual(self.cmd(self.operator, "cancel", "lead-dev", "--file", str(reason))[0], 0)
        self.assertIn("\nthe plan changed\n", self.notices()[-1]["text"])

    def test_down_cancel_keeps_queue_and_up_resumes_with_the_cancelled_closing(self):
        waiting = self.log.add("pm", ["lead-dev"], "for later")[0]
        self.fake.set_status(self.term, "working", app="codex")       # it waits for the turn to end
        self.deliver()
        code, out, err = self.cmd(self.operator, "down", "lead-dev", "--cancel")
        self.assertEqual(code, 0, out + err)
        self.assertIn(f"stopped @lead-dev (was working); 1 queued messages held ({CMD('release', 'lead-dev')}", out)
        self.assertEqual(self.outcome(waiting)["o"], "queued")
        code, out, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 0, out + err)
        new = self.member_terms()["lead-dev"]
        brief = self.fake.sent(new)[0]
        cancelled = factory.cancel_closings("operator")
        self.assertIn(cancelled[0] if "resumed @lead-dev" in out else cancelled[1], brief)
        self.assertNotIn("picking up where we left off", brief)
        self.assertIn(f"@lead-dev is held after a cancel: 1 messages waiting. Read its report, then"
                      f" {CMD('release', 'lead-dev')}.", out)
        self.deliver()
        self.assertEqual(self.outcome(waiting), {**self.outcome(waiting), "o": "queued", "why": "held"})

    def test_up_fresh_after_cancel_sends_cancelled_fresh_closing_and_stays_held(self):
        self.assertEqual(self.cmd(self.operator, "down", "lead-dev", "--cancel")[0], 0)
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev", "--fresh")[0], 0)
        brief = self.fake.sent(self.member_terms()["lead-dev"])[0]
        self.assertIn(factory.cancel_closings("operator")[1], brief)
        self.assertIn("lead-dev", self.held())

    def test_plain_down_still_drops_and_plain_resume_keeps_pickup_text(self):
        self.log.add("pm", ["lead-dev"], "for later")
        code, out, _ = self.cmd(self.operator, "down", "lead-dev")
        self.assertIn("stopped @lead-dev (was idle); 1 queued messages dropped", out)
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)
        brief = self.fake.sent(self.member_terms()["lead-dev"])[0]
        self.assertNotIn(factory.cancel_closings("operator")[0], brief)

    def test_release_delivers_in_order(self):
        self.assertEqual(self.cmd(self.operator, "cancel", "lead-dev")[0], 0)
        first, second = (self.log.add("pm", ["lead-dev"], t)[0] for t in ("one", "two"))
        self.deliver()
        self.assertEqual(self.outcome(first)["why"], "held")
        code, out, _ = self.cmd(self.operator, "release", "lead-dev")
        self.assertEqual((code, out.strip()), (0, f"released @lead-dev: 2 messages will be delivered in order"
                                                  f" (#{first}, #{second})"))
        self.deliver()
        self.assertEqual([self.outcome(i)["o"] for i in (first, second)], ["delivered", "delivered"])
        self.assertEqual(self.held(), {})

    def test_release_refusals(self):
        code, _, err = self.cmd(self.operator, "release", "lead-dev")
        self.assertEqual((code, "@lead-dev is not held" in err), (2, True))
        self.log.add("pm", ["lead-dev"], "for later")
        self.assertEqual(self.cmd(self.operator, "down", "lead-dev", "--cancel")[0], 0)
        code, _, err = self.cmd(self.operator, "release", "lead-dev")
        self.assertEqual(code, 2)
        self.assertIn("@lead-dev is stopped; released now, its 1 waiting messages would be dropped. Run"
                      f" {CMD('up', 'lead-dev')} first, or {CMD('release', 'lead-dev', '--drop-queued')}", err)
        self.assertIn("lead-dev", self.held())

    def test_release_drop_queued_drops_exactly_the_listed(self):
        self.assertEqual(self.cmd(self.operator, "cancel", "lead-dev")[0], 0)
        listed = self.log.add("pm", ["lead-dev"], "stale work\nsecond line")[0]
        drop = factory.Log.drop_queued
        late = []

        def arrive_first(log, box, names, **kwargs):
            late.append(log.add("pm", ["lead-dev"], "arrived after the list")[0])
            return drop(log, box, names, **kwargs)

        with patch.object(factory.Log, "drop_queued", arrive_first):
            code, out, _ = self.cmd(self.operator, "release", "lead-dev", "--drop-queued")
        self.assertEqual(code, 0, out)
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith(f"message {listed} from @pm at "), lines)
        self.assertTrue(lines[0].endswith(": stale work"))
        self.assertEqual(lines[1:], [f"dropped: #{listed}", "released @lead-dev"])
        self.deliver()
        self.assertEqual(self.outcome(listed)["why"], "dropped by @operator")
        self.assertEqual(self.outcome(late[0])["o"], "delivered")    # not listed, not dropped

    def test_release_drop_queued_of_stopped_member_keeps_hold_for_a_late_or_flying_copy(self):
        """lead-dev at 5acf7b5: between the final read and clearing the hold, a refused claim comes back as queued
        (held); clearing would let M1 drop it unseen. Judged under the lock that clears the hold."""
        flying = self.log.add("pm", ["lead-dev"], "claimed before the stop")[0]
        self.keeper.tick()
        self.assertEqual(self.outcome(flying)["o"], "sending")
        self.jobs.clear()
        self.assertEqual(self.cmd(self.operator, "down", "lead-dev", "--cancel")[0], 0)
        code, out, _ = self.cmd(self.operator, "release", "lead-dev", "--drop-queued")
        self.assertEqual(code, 1)                                     # still being delivered
        self.assertIn(f"@lead-dev stays held: #{flying} is still being delivered.", out)
        set_held = factory.set_held

        def refusal_first(state, names, on, guard=None):
            if not on:                                                # the refusal settles just before the clear
                self.keeper.results.put(("lead-dev", (flying,), self.term, factory.HcError("finished", "gone")))
                self.keeper.tick()
            return set_held(state, names, on, guard)

        with patch.object(factory, "set_held", refusal_first):
            code, out, _ = self.cmd(self.operator, "release", "lead-dev", "--drop-queued")
        self.assertEqual(code, 1)
        self.assertIn(f"@lead-dev stays held: 1 more messages are waiting (#{flying}).", out)
        self.assertEqual(self.outcome(flying), {**self.outcome(flying), "o": "queued", "why": "held"})
        self.assertIn("lead-dev", self.held())
        self.deliver()
        self.assertEqual(self.outcome(flying)["why"], "held")         # not dropped as stopped by down
        code, out, _ = self.cmd(self.operator, "release", "lead-dev", "--drop-queued")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.outcome(flying)["why"], "dropped by @operator")
        self.assertEqual(self.held(), {})

    def test_down_cancel_that_stops_nobody_says_the_member_is_held(self):
        with patch.object(factory, "sessions_writable", return_value="No space left on device"):
            code, out, _ = self.cmd(self.operator, "down", "lead-dev", "--cancel")
        self.assertEqual(code, 1)
        self.assertIn(f"@lead-dev was not stopped and is held: {CMD('release', 'lead-dev')}", out)
        self.assertIn("lead-dev", self.held())

    def test_failed_resume_of_held_member_falls_back_to_cancelled_fresh(self):
        factory.record_session(self.cfg, self.state_dir, "lead-dev", self.term, {"CODEX_THREAD_ID": "thread-a"})
        self.assertEqual(self.cmd(self.operator, "down", "lead-dev", "--cancel")[0], 0)
        results = iter([{"lead-dev": "exited (code 1): no such session"}, {"lead-dev": None}])
        with patch.object(factory, "await_ready", lambda *args, **kwargs: next(results)):
            code, out, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 0, out + "\n---\n" + err)
        self.assertIn("its saved conversation could not be resumed (exited (code 1): no such session); starting fresh",
                      out)
        brief = self.fake.sent(self.member_terms()["lead-dev"])[0]
        self.assertIn(factory.cancel_closings("operator")[1], brief)
        self.assertIn("lead-dev", self.held())

    def test_up_keeps_a_hold_after_one_failed_read_and_warns_when_rebuilt(self):
        self.assertEqual(self.cmd(self.operator, "down", "lead-dev", "--cancel")[0], 0)
        read, failures = factory.read_team, [1]

        def flaky(state):
            if failures:
                failures.pop()
                raise factory.Problem("team.json cannot be read: transient", "x")
            return read(state)

        with patch.object(factory, "read_team", flaky):
            code, out, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 0, out + err)
        self.assertIn("lead-dev", self.held())                        # kept: read again under the write lock
        self.assertNotIn("was rebuilt", err)
        self.assertNotIn("cannot vouch", self.first_up_err)           # a first up, with no log yet, says nothing
        for damage, how in ((lambda path: path.write_text("{not json"), "could not be read and was rebuilt"),
                            (lambda path: path.unlink(), "was missing and was written again")):
            with self.subTest(how=how):
                self.assertEqual(self.cmd(self.operator, "down", "lead-dev", "--cancel")[0], 0)
                damage(self.state_dir / "team.json")
                code, out, err = self.cmd(self.operator, "up", "lead-dev")
                self.assertIn(f"team.json {how}, so Factory cannot vouch that @lead-dev", err)
                self.assertIn("Check " + CMD("status"), err)
                self.assertEqual(self.held(), {})                     # the documented exception: no auto-hold

    def test_cancel_names_a_copy_claimed_before_the_hold_that_lands_before_its_read(self):
        """architect-2 at 5acf7b5: in flight is captured under the hold's own lock."""
        flying = self.log.add("pm", ["lead-dev"], "claimed")[0]
        self.keeper.tick()
        jobs, self.jobs[:] = list(self.jobs), []
        set_held = factory.set_held

        def land_after(state, names, on, guard=None, **kwargs):
            held = set_held(state, names, on, guard, **kwargs)
            for job in jobs:                                         # delivered before cancel reads the box again
                job()
            self.keeper.tick()
            return held

        with patch.object(factory, "set_held", land_after):
            code, out, _ = self.cmd(self.operator, "cancel", "lead-dev")
        self.assertEqual(self.outcome(flying)["o"], "delivered")
        self.assertIn(f"being delivered when the hold began, they may still arrive: #{flying}", out)

    def test_up_stops_on_a_read_error_and_keeps_the_hold(self):
        """architect-2 at 895d135: EAGAIN on every read of a valid team.json is no proof of damage."""
        waiting = self.log.add("pm", ["lead-dev"], "for later")[0]
        self.fake.set_status(self.term, "working", app="codex")
        self.deliver()
        self.assertEqual(self.cmd(self.operator, "down", "lead-dev", "--cancel")[0], 0)
        before = (self.state_dir / "team.json").read_bytes()
        opened = factory.private_open

        def eagain(name, flags, *args, **kwargs):
            if name == "team.json" and not flags & (os.O_WRONLY | os.O_RDWR):
                raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
            return opened(name, flags, *args, **kwargs)

        with patch.object(factory, "private_open", eagain):
            code, out, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 3, out + err)
        self.assertIn("team.json could not be read ([Errno 11] Resource temporarily unavailable); it was left as it"
                      " is and no member was started. Run " + CMD("up") + " again", err)
        self.assertEqual((self.state_dir / "team.json").read_bytes(), before)
        self.assertEqual(self.member_terms(), {})
        self.assertEqual(self.outcome(waiting)["o"], "queued")        # the queue is untouched
        code, out, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 0, out + err)
        self.assertIn("lead-dev", self.held())                        # the fault cleared: the hold is kept
        self.assertNotIn("cannot vouch", err)

    def test_up_keeps_a_valid_waiver_when_rebuilding_malformed_hold_metadata(self):
        question = self.log.add("operator", ["lead-dev"], "question before cancellation", needs_reply=True)[0]
        self.deliver()
        self.assertEqual(self.outcome(question)["o"], "delivered")
        self.assertEqual(self.cmd(self.operator, "down", "lead-dev", "--cancel")[0], 0)
        team = factory.read_team(self.state_dir)
        self.assertEqual(team["reply_waived"], {"lead-dev": [question]})
        team["held"] = []
        (self.state_dir / "team.json").write_text(json.dumps(team))

        code, out, err = self.cmd(self.operator, "up", "lead-dev")
        self.assertEqual(code, 0, out + err)
        self.assertIn("team.json could not be read and was rebuilt", err)
        self.assertEqual(self.held(), {})
        self.assertEqual(factory.read_team(self.state_dir)["reply_waived"], {"lead-dev": [question]})

    def test_cancel_of_a_member_with_no_status_yet_says_so(self):
        set_held = factory.set_held

        def no_status_after(state, names, on, guard=None, **kwargs):  # it reports no status when cancel reads it
            held = set_held(state, names, on, guard, **kwargs)
            self.fake.set_status(self.term, None)
            return held

        with patch.object(factory, "set_held", no_status_after):
            code, out, err = self.cmd(self.operator, "cancel", "lead-dev")
        self.assertEqual(code, 1, out + err)
        self.assertIn("@lead-dev: its state is not known yet; Factory pressed nothing", out)
        self.assertEqual(self.interrupts(), [])

    def test_cancel_reads_the_terminal_after_the_hold(self):
        """architect-2 at 5acf7b5: a member that went idle during preflight is not pressed."""
        self.fake.set_status(self.term, "working", app="claude-code")
        set_held = factory.set_held

        def idle_after(state, names, on, guard=None, **kwargs):
            held = set_held(state, names, on, guard, **kwargs)
            self.fake.set_status(self.term, "idle", app="claude-code")
            return held

        with patch.object(factory, "set_held", idle_after):
            code, out, _ = self.cmd(self.operator, "cancel", "lead-dev")
        self.assertEqual(code, 0)
        self.assertIn("@lead-dev: was not working", out)
        self.assertEqual(self.interrupts(), [])

    def test_release_drop_error_keeps_hold(self):
        self.assertEqual(self.cmd(self.operator, "cancel", "lead-dev")[0], 0)
        self.log.add("pm", ["lead-dev"], "stale")
        with patch.object(factory.Log, "drop_queued", side_effect=OSError("disk full")):
            code, out, _ = self.cmd(self.operator, "release", "lead-dev", "--drop-queued")
        self.assertEqual(code, 1)
        self.assertIn("@lead-dev stays held: the drop failed (disk full); dropped so far: none", out)
        self.assertIn("lead-dev", self.held())

    def test_cancel_then_keeper_restart_then_down_up_stays_held(self):
        waiting = self.log.add("pm", ["lead-dev"], "for later")[0]
        self.assertEqual(self.cmd(self.operator, "cancel", "lead-dev")[0], 0)
        self.keeper = factory.Keeper(self.state_dir, self.hc, self.clock, self.pane.append, self.jobs.append)
        self.keeper.title_out = io.StringIO()
        self.deliver()
        self.assertEqual(self.cmd(self.operator, "down", "lead-dev")[0], 0)
        self.assertEqual(self.cmd(self.operator, "up", "lead-dev")[0], 0)
        self.deliver()
        self.assertEqual(self.outcome(waiting), {**self.outcome(waiting), "o": "queued", "why": "held"})
        self.assertIn("lead-dev", self.held())


class OnStartUpTests(LiveTeamCase):
    """up puts the scheduler's timer setup ahead of its ready, pickup or new-conversation closing (agents#16)."""
    brief_toml = formation({n: CATALOG_MEMBERS[n] for n in ("lead-dev", "reviewer", "scheduler")})

    def brief_of(self, *args):
        code, out, err = self.cmd(self.operator, "up", "scheduler", *args)
        self.assertEqual(code, 0, out + err)
        return out, self.fake.sent(self.member_terms()["scheduler"])[0]

    def step(self):
        return f"Before the report below, {factory.plan(self.cfg, 'scheduler')['on_start']}. Put the result in that report. "

    def test_first_up_and_resumed_up_lead_with_the_setup(self):
        ready, pickup, fresh = factory.closings("operator")
        _, brief = self.brief_of()
        self.assertIn(self.step() + ready, brief)
        self.assertEqual(self.cmd(self.operator, "down", "scheduler")[0], 0)
        out, brief = self.brief_of()
        self.assertIn(self.step() + (pickup if "resumed @scheduler" in out else fresh), brief)

    def test_fresh_up_leads_with_the_setup_and_other_roles_keep_their_closing(self):
        self.assertEqual(self.cmd(self.operator, "up", "scheduler")[0], 0)
        self.assertEqual(self.cmd(self.operator, "down", "scheduler")[0], 0)
        _, brief = self.brief_of("--fresh")
        self.assertIn(self.step() + factory.closings("operator")[2], brief)
        self.assertNotIn("Before the report below", self.fake.sent(self.term)[0])

    def test_held_scheduler_gets_only_the_cancel_closing(self):
        self.assertEqual(self.cmd(self.operator, "up", "scheduler")[0], 0)
        self.assertEqual(self.cmd(self.operator, "down", "scheduler", "--cancel")[0], 0)
        _, brief = self.brief_of()
        self.assertNotIn("Before the report below", brief)

    def test_brief_send_leads_with_the_setup(self):
        unbriefed = self.terminal("scheduler")[0]
        code, out, err = self.cmd(self.operator, "brief", "--send", "scheduler")
        self.assertEqual(code, 0, out + err)
        self.assertIn(self.step() + "Send operator one line saying `ready`", self.fake.sent(unbriefed)[-1])


@fake_only
class StateAccessTests(TeamCase):
    def setUp(self):
        super().setUp()
        self.operator, _ = self.terminal("operator", kind="operator")
        self.term, _ = self.terminal("lead-dev")

    def deny_open(self, name, *, after=0, read=False):
        real_open = factory.private_open
        attempts = 0

        def denied(path, flags, *args, **kwargs):
            nonlocal attempts
            reading = flags & os.O_ACCMODE == os.O_RDONLY
            if path == name and reading == read:
                attempts += 1
                if attempts > after:
                    number = errno.EACCES if read else errno.EROFS
                    raise OSError(number, os.strerror(number), path)
            return real_open(path, flags, *args, **kwargs)

        return patch.object(factory, "private_open", denied)

    def assert_access(self, output, number=errno.EROFS):
        self.assertIn(f"this command needs read and write access to Factory's state directory at"
                      f" {self.state_dir} and its files", output)
        self.assertIn(os.strerror(number), output)
        self.assertNotIn("Traceback", output)
        self.assertNotIn("Check the disk", output)
        self.assertNotIn("30 s", output)

    def test_keeper_start_lock_denial_reports_an_unchecked_keeper(self):
        keeper, _ = self.terminal("keeper", kind="keeper", status=None)
        factory.set_held(self.state_dir, ["lead-dev"], True)
        commands = (
            (("status",), 0, "keeper: could not be checked"),
            (("say", "lead-dev", "waiting"), 0, "the keeper could not be checked"),
            (("brief", "--send", "lead-dev"), 1, "the keeper could not be checked"),
            (("up", "lead-dev"), 3, "the keeper could not be checked or started"),
            (("release", "lead-dev"), 0, "The keeper could not be checked"),
        )
        for argv, expected_code, diagnostic in commands:
            with self.subTest(command=argv), self.deny_open("keeper.start"):
                code, out, err = self.cmd(self.operator, *argv)
                self.assertEqual(code, expected_code, out + err)
                self.assertIn(diagnostic, out + err)
                self.assertNotIn("not running", out + err)
                self.assert_access(out + err)
            self.assertEqual(self.hc.get(keeper)["state"], "live")
        self.assertEqual(self.outcome(1)["o"], "queued")
        self.assertEqual(self.outcome(2)["o"], "queued")
        self.assertNotIn("lead-dev", factory.read_team(self.state_dir).get("held", {}))

    def test_status_handles_an_unreadable_heartbeat_at_either_read(self):
        keeper, _ = self.terminal("keeper", kind="keeper", status=None)
        (self.state_dir / "keeper.beat").write_text(f"42 {factory.VERSION} {keeper}\n")
        for after in (0, 1):
            with self.subTest(after=after), self.deny_open("keeper.beat", read=True, after=after):
                code, out, err = self.cmd(self.operator, "status")
                self.assertEqual((code, err), (0, ""), out)
                self.assertIn("keeper: could not be checked", out)
                self.assertIn("keeper.beat", out)
                self.assert_access(out, errno.EACCES)
        self.assertEqual(self.hc.get(keeper)["state"], "live")

    def test_status_reports_unchecked_keeper_when_team_metadata_cannot_be_read(self):
        with self.deny_open("team.json", read=True):
            code, out, err = self.cmd(self.operator, "status")
        self.assertEqual((code, out), (2, ""), err)
        self.assertIn("keeper: could not be checked", err)
        self.assertIn("team.json", err)
        self.assert_access(err, errno.EACCES)

    def test_status_reports_an_hc_error_reply_as_a_refusal(self):
        refusal = factory.HcError("denied", "terminal list denied")
        with patch.object(factory.Hc, "list", side_effect=refusal):
            code, out, err = self.cmd(self.operator, "status")
        self.assertEqual((code, out), (2, ""), err)
        self.assertIn("keeper: could not be checked (hc refused the status check: denied: terminal list denied)", err)

    def test_status_distinguishes_a_stopped_team_from_an_absent_keeper(self):
        factory.update_team(self.state_dir, up=False)
        keeper, _ = self.terminal("keeper", kind="keeper", status=None)
        (self.state_dir / "keeper.beat").write_text(f"42 {factory.VERSION} {keeper}\n")
        code, out, err = self.cmd(self.operator, "status")
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("keeper: running", out)
        self.hc.kill(keeper)
        code, out, err = self.cmd(self.operator, "status")
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("keeper: not running", out)

    def test_lifecycle_lock_denial_changes_no_team_state(self):
        factory.set_held(self.state_dir, ["lead-dev"], True)
        self.add("lead-dev", "waiting")
        team, log = self.state_dir / "team.json", self.log.path
        original = team.read_bytes(), log.read_bytes()
        for command in (["cancel"], ["down"], ["down", "--cancel"], ["up"], ["release"]):
            with self.subTest(command=command), self.deny_open("up.lock"):
                code, out, err = self.cmd(self.operator, *command, "lead-dev")
                self.assertEqual((code, out), (2, ""), err)
                self.assert_access(err)
                self.assertIn("Nothing was changed.", err)
            self.assertEqual((team.read_bytes(), log.read_bytes()), original)
        for method in ("terminal.run", "terminal.kill", "terminal.interrupt", "terminal.label", "terminal.send"):
            self.assertFalse(self.fake.calls(method))

    def test_plain_say_denied_at_log_append_uses_the_shared_message(self):
        self.add("lead-dev", "earlier")
        before = self.log.path.read_bytes()
        with self.deny_open(factory.Log.LOG):
            code, out, err = self.say(self.operator, "lead-dev", "new message")
        self.assertEqual((code, out), (2, ""), err)
        self.assertIn("not stored:", err)
        self.assert_access(err)
        self.assertEqual(self.log.path.read_bytes(), before)

    def test_drop_denied_on_initial_team_read_is_a_refusal(self):
        ident = self.add("lead-dev", "still waiting")
        before = self.log.path.read_bytes()
        with self.deny_open("team.json", read=True):
            code, out, err = self.cmd(self.operator, "drop", str(ident))
        self.assertEqual((code, out), (2, ""), err)
        self.assertIn("nothing dropped:", err)
        self.assertNotIn("may be incomplete", err)
        self.assert_access(err, errno.EACCES)
        self.assertEqual(self.log.path.read_bytes(), before)

    def test_down_leaves_the_member_running_when_the_log_cannot_be_read(self):
        self.add("lead-dev", "still waiting")
        before = self.log.path.read_bytes()
        with self.deny_open(factory.Log.LOG, read=True):
            code, out, err = self.cmd(self.operator, "down", "lead-dev")
        self.assertEqual(code, 1, out + err)
        self.assert_access(out, errno.EACCES)
        self.assertIn(factory.Log.LOG, out)
        self.assertIn("members left running", out)
        self.assertFalse(self.fake.calls("terminal.kill"))
        self.assertEqual(self.hc.get(self.term)["state"], "live")
        self.assertEqual(self.log.path.read_bytes(), before)

    def test_drop_keeps_report_for_each_copy_after_read_only_failure(self):
        first, second = self.add("lead-dev", "first"), self.add("lead-dev", "second")
        with self.deny_open(factory.Log.LOG, after=1):
            code, out, err = self.cmd(self.operator, "drop", str(first), "--for", "lead-dev", str(second))
        self.assertEqual(code, 1, out + err)
        self.assertIn("the drop may be incomplete", err)
        self.assert_access(err)
        self.assertIn(f"message {first} for @lead-dev: dropped", out)
        self.assertIn(f"message {second} for @lead-dev: not dropped", out)
        self.assertEqual((self.outcome(first)["o"], self.outcome(second)["o"]), ("dropped", "queued"))

    def test_release_keeps_hold_after_one_of_two_drops(self):
        factory.set_held(self.state_dir, ["lead-dev"], True)
        first, second = self.add("lead-dev", "first"), self.add("lead-dev", "second")
        with self.deny_open(factory.Log.LOG, after=1):
            code, out, err = self.cmd(self.operator, "release", "lead-dev", "--drop-queued")
        self.assertEqual(code, 1, out + err)
        self.assert_access(out)
        self.assertIn("@lead-dev stays held", out)
        self.assertIn(f"dropped so far: #{first}", out)
        self.assertEqual((self.outcome(first)["o"], self.outcome(second)["o"]), ("dropped", "queued"))
        self.assertIn("lead-dev", factory.read_team(self.state_dir)["held"])

    def test_release_reports_the_drop_when_the_final_hold_write_is_uncertain(self):
        factory.set_held(self.state_dir, ["lead-dev"], True)
        ident = self.add("lead-dev", "waiting")
        set_held = factory.set_held

        def write_then_fail(*args, **kwargs):
            set_held(*args, **kwargs)
            raise OSError(errno.EROFS, os.strerror(errno.EROFS))

        with patch.object(factory, "set_held", side_effect=write_then_fail):
            code, out, err = self.cmd(self.operator, "release", "lead-dev", "--drop-queued")
        self.assertEqual(code, 1, out + err)
        self.assertIn(f"dropped: #{ident}", out)
        self.assertNotIn("stays held", out + err)
        self.assertNotIn("Nothing was changed", out + err)
        self.assert_access(err)
        self.assertEqual(self.outcome(ident)["o"], "dropped")
        self.assertNotIn("held", factory.read_team(self.state_dir))


class CliTests(TeamCase):
    def prepare_sender(self, name="operator", *, kind="operator"):
        terminal, _ = self.terminal(name, kind=kind)
        return terminal

    def deliver_during_ensure(self, *args):
        self.keeper.tick()
        self.run_jobs()
        self.keeper.tick()
        return "keeper"

    @fake_only
    def test_a_member_say_records_its_session_even_when_refused(self):
        member = self.prepare_sender("lead-dev", kind="member")
        operator = self.prepare_sender()
        threads = {"CODEX_THREAD_ID": "thread-1", "CLAUDE_CODE_SESSION_ID": "s-1", "PI_SESSION_ID": "p-1"}
        with patch.dict(os.environ, threads):
            status, _, err = self.say(member, "operator", "text")          # refused: members send with --file
            self.assertEqual(status, 2, err)
            self.assertEqual(self.say(operator, "operator", "text")[0], 2)
        newest, _ = factory.saved_sessions(self.state_dir)
        self.assertEqual(set(newest), {"lead-dev"})                         # the operator records nothing
        self.assertEqual({k: newest["lead-dev"][k] for k in ("harness", "term", "how", "value")},
                         {"harness": "codex", "term": member, "how": "env", "value": "thread-1"})
        (self.state_dir / factory.SESSIONS).unlink()
        (self.state_dir / factory.SESSIONS).mkdir()                         # cannot be written
        with patch.dict(os.environ, {"CODEX_THREAD_ID": "thread-2"}):
            status, _, err = self.say(member, "operator", "text")
        self.assertIn("warning: could not record your session:", err)
        self.assertIn("nothing sent: members send with --file", err)        # and say went on

    @fake_only
    def test_say_refusals_never_store_or_deliver(self):
        member = self.prepare_sender("lead-dev", kind="member")
        operator = self.prepare_sender()
        keeper = self.prepare_sender("keeper", kind="keeper")
        former = self.prepare_sender("departed", kind="member")
        unlabeled = self.fake.add({})
        nameless = self.fake.add({"factory.team": self.team, "factory.dir": str(self.state_dir),
                                  "factory.kind": "member"})
        bad_file = self.state_dir / "messages" / "operator" / "bad_name.md"
        bad_file.parent.mkdir(parents=True)
        bad_file.write_text("text")
        bad_encoding = self.root / "bad.md"
        bad_encoding.write_bytes(b"\xff")
        self.add("operator")
        before = self.log.path.read_bytes()
        cases = (
            ("", ["lead-dev", "text"], "run up first"),
            ("t9999", ["lead-dev", "text"], "run up first"),
            (unlabeled, ["lead-dev", "text"], "run up first"),
            (nameless, ["operator", "text"], "run up first"),
            (keeper, ["operator", "text"], "the keeper cannot send"),
            (former, ["operator", "text"], "@departed is no longer in factory.toml"),
            (operator, ["lead-dev", "stranger", "text"], "@stranger is not on the team"),
            (operator, ["operator", "text"], "choose another teammate as the recipient"),
            (operator, ["reviewer", "text"], "@reviewer is not running\n"),
            (member, ["reviewer", "--file", "missing.md"], "@reviewer is not running; ask @operator to start it\n"),
            (member, ["operator", "text"], "members send with --file"),
            (operator, ["lead-dev"], "give a message or --file"),
            (operator, ["lead-dev", "--file", "missing.md"], "cannot read message file missing.md"),
            (operator, ["lead-dev", "--file", str(bad_encoding)], "cannot read message file"),
            (operator, ["lead-dev", " \n "], "give a non-empty message"),
            (operator, ["lead-dev", "é" * 32769], "message is 65538 bytes"),
            (operator, ["lead-dev", "--file", str(bad_file)], "use letters, digits and dashes"),
            (operator, ["lead-dev", "text", "--file", str(bad_file)], "@text is not on the team"),
        )
        for caller, args, reason in cases:
            with self.subTest(caller=caller, reason=reason):
                status, out, err = self.say(caller, *args)
                self.assertEqual((status, out), (2, ""), err)
                self.assertTrue(err.startswith("nothing sent: "), err)
                self.assertIn(reason, err)
                self.assertEqual(self.log.path.read_bytes(), before)
        self.fake.remove(member)
        self.assertIn("no other member is running", self.say(operator, "all", "text")[2])
        self.assertFalse(self.fake.calls("terminal.send"))
        self.assertFalse(self.fake.calls("terminal.run"))

    @fake_only
    def test_invalid_labels_and_metadata_are_refused_without_a_write(self):
        operator = self.prepare_sender()
        self.prepare_sender("lead-dev", kind="member")
        self.add("lead-dev")
        before = self.log.path.read_bytes()
        original = factory.read_team(self.state_dir)
        path = self.state_dir / "team.json"
        for data in ({"v": 1}, {**original, "core": 8}, {**original, "team": "elsewhere"},
                     {**original, "core": self.hc.core[:8] + "-other"}):
            with self.subTest(data=data):
                path.write_text(json.dumps(data))
                status, _, err = self.say(operator, "lead-dev", "text")
                self.assertEqual(status, 2)
                self.assertTrue(err.startswith("nothing sent: "), err)
                self.assertEqual(self.log.path.read_bytes(), before)
        path.write_text(json.dumps(original))
        self.hc.label(operator, {"factory.dir": str(self.root)})
        self.assertIn("not a Factory state directory", self.say(operator, "lead-dev", "text")[2])
        self.assertEqual(self.log.path.read_bytes(), before)
        self.assertFalse(self.fake.calls("terminal.send"))
        self.assertFalse(self.fake.calls("terminal.run"))

    @fake_only
    def test_names_deduplicate_expand_all_and_keep_gone_members_queueable(self):
        operator = self.prepare_sender()
        live = self.prepare_sender("lead-dev", kind="member")
        gone = self.prepare_sender("reviewer", kind="member")
        self.briefed("lead-dev", live)
        self.fake.finish(gone)
        with patch.object(factory, "ensure_keeper", side_effect=self.deliver_during_ensure):
            status, out, err = self.say(operator, "all", "all body")
            self.assertEqual((status, err), (0, ""))
            self.assertEqual(out.splitlines(), ["message 2", "@lead-dev: delivered"])
            status, out, err = self.say(operator, "@reviewer, lead-dev", "reviewer", "body")
            self.assertEqual((status, err), (0, ""))
            self.assertEqual(out.splitlines(), ["message 3", "@reviewer: queued (gone)", "@lead-dev: delivered"])
        self.assertEqual(self.inputs(live, None), self.wires(2, 3))

    @fake_only
    def test_say_records_dotdot_path_and_never_removes_the_managed_file(self):
        member = self.prepare_sender("lead-dev", kind="member")
        operator = self.prepare_sender()
        outer = self.root / "nonmanaged"
        (outer / "nested").mkdir(parents=True)
        (outer / "x.md").write_bytes(b"line 1\r\nline 2\n\n")
        directory = self.state_dir / "messages" / "lead-dev"
        directory.mkdir(parents=True)
        (directory / "link").symlink_to(outer / "nested", target_is_directory=True)
        (directory / "x.md").write_text("do not remove")
        recorded = str(directory / "link/../x.md")
        with patch.object(factory, "ensure_keeper", side_effect=self.deliver_during_ensure):
            status, out, err = self.say(member, "operator", "--file", recorded)
        self.assertEqual((status, out, err), (0, "message 1\n@operator: delivered\n", ""))
        self.assertEqual(self.inputs(operator, None), self.wires(1, recipient="operator"))
        self.assertEqual(self.log.read()[0][0]["file"], recorded)
        self.assertEqual((directory / "x.md").read_text(), "do not remove")

    @fake_only
    def test_say_keeps_id_when_keeper_fails_or_outcomes_cannot_be_read(self):
        operator = self.prepare_sender()
        self.prepare_sender("lead-dev", kind="member")
        failure = factory.Problem("startup failed", "run factory.py status")
        with patch.object(factory, "ensure_keeper", side_effect=failure):
            status, out, err = self.say(operator, "lead-dev", "text")
            self.assertEqual((status, out), (0, "message 1\n@lead-dev: queued (waiting)\n"))
            self.assertIn("Message 1 is stored", err)
            self.assertNotIn("nothing sent", err)
            with patch.object(factory, "wait_outcomes", side_effect=OSError("cannot read")):
                status, out, err = self.say(operator, "lead-dev", "text")
                self.assertEqual((status, out), (1, "message 2\n"))
                self.assertIn("message 2 is stored; its outcome could not be read", err)
                self.assertIn("Do not resend", err)

    @fake_only
    def test_say_storage_failure_and_warning_outputs(self):
        operator = self.prepare_sender()
        member = self.prepare_sender("lead-dev", kind="member")
        self.briefed("lead-dev", member)
        cases = (
            (factory.LogDamage(self.log.path, 1, "bad"), 2, "nothing sent: "),
            (factory.NotStored(False, "disk full"), 2, "not stored: "),
            (factory.NotStored(True, "failed rollback"), 2, "not stored, and the log may now need repair: "),
            (OSError("storage outcome unknown"), 1, "not confirmed stored: "),
        )
        for error, exit_code, prefix in cases:
            with self.subTest(error=error), patch.object(factory.Log, "add", side_effect=error):
                status, out, err = self.say(operator, "lead-dev", "text")
                self.assertEqual((status, out), (exit_code, ""))
                self.assertTrue(err.startswith(prefix), err)
                if isinstance(error, OSError) or getattr(error, "partial", False):
                    self.assertIn("Do not resend", err)
        self.assertFalse(self.fake.calls("terminal.run"))
        self.assertFalse(self.fake.calls("terminal.send"))
        add = factory.Log.add

        def add_with_warning(log, *args, **kwargs):
            ident, offset, _ = add(log, *args, **kwargs)
            return ident, offset, "stored but disk reported an error. Do not resend."

        with (patch.object(factory.Log, "add", add_with_warning),
              patch.object(factory, "ensure_keeper", side_effect=self.deliver_during_ensure)):
            status, out, err = self.say(operator, "lead-dev", "text")
        self.assertEqual((status, out), (0, "message 2\n@lead-dev: delivered\n"))
        self.assertTrue(err.startswith("warning: stored but disk reported an error"))

    @fake_only
    def test_outcomes_format_and_exit_status(self):
        pairs = {
            "operator": {"o": "queued", "why": "gone"},
            "lead-dev": {"o": "sending"},
            "reviewer": {"o": "unconfirmed", "why": "lost reply"},
            "pm": {"o": "dropped", "why": "stopped by down"},
            "frontend-dev": {"o": "delivered"},
        }
        lines, code = factory.outcome_lines(pairs, "operator", "architect")
        self.assertEqual(code, 1)
        self.assertEqual(lines, [
            "@operator: queued (gone): operator not running; message queued", "@lead-dev: sending",
            "@reviewer: unconfirmed (lost reply)", "@pm: dropped (stopped by down)", "@frontend-dev: delivered",
            "@reviewer, @pm may not have it. Do not resend unless asked; tell @operator.",
        ])
        self.assertNotIn("tell @operator", factory.outcome_lines(pairs, "operator", "operator")[0][-1])

    def test_wait_outcomes_zero_always_reads_and_wait_ends_at_deadline(self):
        ident, offset, _ = self.log.add("operator", ["lead-dev"], "first")
        _, box = self.log.read_box()
        self.log.out(box, ident, "lead-dev", "sending", term="t1")
        with patch.object(self.log, "read", wraps=self.log.read) as read, patch.object(factory, "time", self.clock):
            outcome = factory.wait_outcomes(self.log, ident, ["lead-dev"], offset, timeout=0)
            read.assert_called_once_with(offset)
            self.assertEqual(outcome["lead-dev"]["o"], "sending")
            self.assertEqual(self.clock.now, 0)
            outcome = factory.wait_outcomes(self.log, ident, ["lead-dev"], offset, timeout=0.5)
            self.assertEqual(outcome["lead-dev"]["o"], "sending")
            self.assertEqual(self.clock.now, 0.5)
        self.log.out(box, ident, "lead-dev", "delivered", term="t1", started=True, turn=1)
        with patch.object(factory, "time", self.clock):
            outcome = factory.wait_outcomes(self.log, ident, ["lead-dev"], offset)
            self.assertEqual(outcome["lead-dev"]["o"], "delivered")
            self.assertEqual(self.clock.now, 0.5)

    @real_only
    def test_real_keeper_types_a_say_and_stops_when_team_is_down(self):
        operator = self.prepare_sender()
        member, log = self.terminal("lead-dev")
        self.briefed("lead-dev", member)
        status, out, err = self.say(operator, "lead-dev", "real keeper")
        view = factory.team_view(self.hc, self.team)
        if view.keeper:
            self.addCleanup(self.remove, view.keeper["address"])
        self.assertEqual((status, out, err), (0, "message 2\n@lead-dev: delivered\n", ""))
        self.assertIsNotNone(view.keeper)
        terminal = view.keeper["address"]
        self.until(lambda: self.inputs(member, log) == self.wires(2), "keeper delivery")
        factory.update_team(self.state_dir, up=False)
        self.until(lambda: self.hc.get(terminal)["state"] == "finished", "keeper shutdown")


class LayoutTests(unittest.TestCase):
    @staticmethod
    def pane(terminal, **extra):
        return {"id": f"pane-{terminal}", "type": "block", "content": {"terminal": terminal}, **extra}

    @staticmethod
    def split(ident, *children, kind="row"):
        return {"id": ident, "type": kind, "children": list(children)}

    @classmethod
    def tab(cls, ident, *children):
        return {"id": ident, "name": ident, "root": cls.split(f"root-{ident}", *children)}

    @staticmethod
    def space(ident, *tabs):
        return {"id": ident, "tabs": list(tabs)}

    @staticmethod
    def member(address, **labels):
        return {"address": address, "state": "live", "created_ms": 0,
                "labels": {"factory.kind": "member", "factory.member": address, **labels}}

    def setup_layout(self, count=0, *, keeper=None):
        doc = {"spaces": [self.space("space")]}
        panes = [(f"t{i}", f"@member-{i}") for i in range(count)]
        if keeper:
            panes.append((keeper, "keeper"))
        factory.add_panes(doc, "space", "team", panes, keeper)
        return doc

    @staticmethod
    def children(doc):
        return doc["spaces"][0]["tabs"][0]["root"]["children"]

    def test_new_tab_root_is_a_row(self):
        doc = self.setup_layout(1)
        tab = doc["spaces"][0]["tabs"][0]
        self.assertEqual((tab["id"], tab["name"], tab["root"]["type"]), ("team", "team", "row"))
        self.assertEqual([(node["title"], node["content"]) for node in self.children(doc)],
                         [("@member-0", {"terminal": "t0"})])
        self.assertEqual(factory.where(doc, "t0"), ("space", "team"))
        self.assertIsNone(factory.where(doc, "absent"))

    def test_three_members_three_columns(self):
        doc = self.setup_layout(3)
        self.assertEqual([p["content"]["terminal"] for p in self.children(doc)], ["t0", "t1", "t2"])

    def test_fourth_member_stacks_in_first_column(self):
        doc = self.setup_layout(4)
        first, *other = self.children(doc)
        self.assertEqual(first["type"], "column")
        self.assertEqual([p["content"]["terminal"] for p in first["children"]], ["t0", "t3"])
        self.assertEqual([p["content"]["terminal"] for p in other], ["t1", "t2"])

    def test_nine_members_three_by_three(self):
        doc = self.setup_layout(9)
        self.assertEqual([[p["content"]["terminal"] for p in column["children"]] for column in self.children(doc)],
                         [["t0", "t3", "t6"], ["t1", "t4", "t7"], ["t2", "t5", "t8"]])

    def test_keeper_pane_last_and_narrow_across_edits(self):
        doc = self.setup_layout(0, keeper="keeper")
        factory.add_panes(doc, "space", "team", [("t1", "@one"), ("t2", "@two")], keeper="keeper")
        self.assertEqual([p["content"]["terminal"] for p in self.children(doc)], ["t1", "t2", "keeper"])
        last = self.children(doc)[-1]
        self.assertEqual((last["title"], last["size"]), ("keeper", {"weight": 0.4}))
        factory.add_panes(doc, "space", "team", [("t3", "@three"), ("t4", "@four")], keeper="keeper")
        self.assertIs(self.children(doc)[-1], last)

    def test_owner_restructured_root_is_wrapped_not_changed(self):
        old = self.split("owner-root", self.pane("owner"), kind="column")
        doc = {"spaces": [self.space("space", {"id": "team", "root": old})]}
        factory.add_panes(doc, "space", "team", [("t1", "@one")])
        self.assertIs(self.children(doc)[0], old)
        self.assertEqual(old["children"], [self.pane("owner")])

    def test_fourth_pane_wraps_an_owner_made_row(self):
        owner_row = self.split("nested", self.pane("owner"))
        other_columns = [self.split(key, self.pane(key + "-1"), self.pane(key + "-2"), kind="column")
                         for key in ("second", "third")]
        doc = {"spaces": [self.space("space", self.tab("team", owner_row, *other_columns))]}
        factory.add_panes(doc, "space", "team", [("new", "@new")])
        column = self.children(doc)[0]
        self.assertEqual(column["type"], "column")
        self.assertIs(column["children"][0], owner_row)
        self.assertEqual(owner_row["children"], [self.pane("owner")])
        self.assertEqual(column["children"][1]["content"], {"terminal": "new"})

    def test_remove_prunes_empty_and_collapses_only_changed_nonroot_containers(self):
        one = self.split("one", self.pane("t0"), self.pane("owner"), kind="column")
        empty = self.split("empty", self.split("nested", self.pane("t1"), kind="column"))
        untouched = self.split("untouched", self.pane("other"), kind="column")
        tab = self.tab("team", one, empty, untouched)
        root = tab["root"]
        doc = {"spaces": [self.space("space", tab)]}
        factory.remove_panes(doc, {"tab": "team"}, ["t0", "t1"])
        self.assertEqual(root["children"], [self.pane("owner"), untouched])
        self.assertIs(tab["root"], root)

    def test_last_member_removes_only_the_tracked_tab_and_its_own_empty_space(self):
        for made in (False, True):
            with self.subTest(made=made):
                other = self.space("other-space", self.tab("other"))
                team = self.space("space", self.tab("team", self.pane("t1")))
                doc = {"spaces": [team, other]}
                factory.remove_panes(doc, {"space": "space", "tab": "team", "made_space": made}, ["t1"])
                self.assertEqual(doc["spaces"], [other] if made else [team, other])
                self.assertEqual(team["tabs"], [])

    def test_owner_added_block_keeps_team_tab_when_members_stop(self):
        owner = {"id": "tool", "type": "block", "content": {"tool": "files"}}
        tab = self.tab("team", owner)
        doc = {"spaces": [self.space("space", tab)]}
        factory.add_panes(doc, "space", "team", [("t1", "@one")])
        factory.remove_panes(doc, {"space": "space", "tab": "team", "made_space": True}, ["t1", None])
        self.assertEqual(self.children(doc), [owner])

    def test_remove_panes_only_empties_the_team_tab(self):
        owner_tab = self.tab("owner-tab", self.pane("moved"))
        team = self.tab("team", self.pane("t1"))
        doc = {"spaces": [self.space("space", team, owner_tab)]}
        factory.remove_panes(doc, {"space": "space", "tab": "team", "made_space": True}, ["t1", "moved"])
        self.assertEqual(doc["spaces"][0]["tabs"], [owner_tab])
        self.assertEqual(owner_tab["root"]["children"], [])

    def test_missing_block_is_not_an_error_and_existing_blocks_are_not_duplicated(self):
        doc = self.setup_layout(1)
        original = json.dumps(doc)
        factory.remove_panes(doc, {"tab": "team"}, ["t999"])
        factory.add_panes(doc, "space", "another-tab", [("t0", "@duplicate")])
        self.assertEqual(json.dumps(doc), original)
        self.assertFalse(factory.swap_terminal(doc, "t999", "t0"))

    def test_swap_terminal_keeps_position_and_uses_actual_tab(self):
        block = self.pane("old", title="@owner-moved", size={"weight": 2})
        target = self.tab("owner-tab", self.split("stack", block, kind="column"))
        doc = {"spaces": [self.space("team-space", self.tab("team", self.pane("other"))),
                          self.space("owner-space", target)]}
        self.assertFalse(factory.swap_terminal(doc, "old", "other"))
        self.assertTrue(factory.swap_terminal(doc, "old", "new"))
        self.assertIs(factory.blocks(doc)["new"], block)
        self.assertEqual(block, {**self.pane("old"), "content": {"terminal": "new"},
                                 "title": "@owner-moved", "size": {"weight": 2}})
        self.assertEqual(factory.where(doc, "new"), ("owner-space", "owner-tab"))

    def test_root_stays_container_across_adds_and_removals(self):
        doc = self.setup_layout()
        rng = random.Random(170)
        live = set()
        for _ in range(60):
            term = f"t{rng.randrange(12)}"
            if term in live:
                factory.remove_panes(doc, {"tab": "team"}, [term])
                live.remove(term)
            else:
                factory.add_panes(doc, "space", "team", [(term, term)])
                live.add(term)
            self.assertEqual(set(factory.blocks(doc)), live)
            if live:
                self.assertEqual(doc["spaces"][0]["tabs"][0]["root"]["type"], "row")

    def test_resolve_tab_prefers_saved_tab_in_the_space_that_holds_it(self):
        doc = {"spaces": [self.space("team-space", self.tab("team")),
                          self.space("op-space", self.tab("op-tab", self.pane("operator")))]}
        me = {"address": "operator", "labels": {"herdr.space": "op-space", "herdr.tab": "op-tab"}}
        actual = factory.resolve_tab(doc, {"space": "team-space", "tab": "team", "made_space": True},
                                     factory.View([]), me)
        self.assertEqual(actual, ("team-space", "team", True))

    def test_resolve_tab_counts_distinct_terminals_and_excludes_operator_tabs(self):
        doc = {"spaces": [self.space("space", self.tab("operator-actual", self.pane("operator"), self.pane("t1")),
                                     self.tab("operator-labelled", self.pane("t2"), self.pane("t3")),
                                     self.tab("one", self.pane("t4")), self.tab("team", self.pane("t5"), self.pane("t6")))]}
        me = {"address": "operator", "labels": {"herdr.tab": "operator-labelled", "herdr.space": "space"}}
        view = factory.View([self.member(f"t{i}", **({"herdr.tab": "one"} if i == 4 else {})) for i in range(1, 7)])
        self.assertEqual(factory.resolve_tab(doc, {}, view, me), ("space", "team", False))
        self.assertEqual(factory.resolve_tab(doc, {"tab": "one"}, view, me),
                         ("space", "one", False))
        self.assertEqual(factory.resolve_tab(doc, {"tab": "operator-actual"}, view, me),
                         ("space", "operator-actual", False))

    def test_resolve_tab_can_recover_from_labels_and_propose_without_adding_tab(self):
        doc = {"spaces": [self.space("space", self.tab("existing"))]}
        me = {"address": "operator", "labels": {"herdr.space": "space"}}
        view = factory.View([self.member("t1", **{"herdr.tab": "existing"})])
        self.assertEqual(factory.resolve_tab(doc, {}, view, me), ("space", "existing", False))
        space, tab, made = factory.resolve_tab(doc, {}, factory.View([]), me)
        self.assertEqual((space, made), ("space", False))
        self.assertTrue(tab.startswith("tb"))
        self.assertEqual([t["id"] for t in doc["spaces"][0]["tabs"]], ["existing"])
        fresh = {"spaces": []}
        space, tab, made = factory.resolve_tab(fresh, {}, view, me)
        self.assertTrue(made)
        self.assertEqual(fresh, {"spaces": []})
        factory.add_panes(fresh, space, tab, [("t1", "@one")], folder="/src")
        self.assertEqual(fresh["spaces"][0]["folder"], "/src")

    @fake_only
    def test_edit_layout_retries_with_a_new_document_after_conflict(self):
        clock = unittest.mock.Mock(wraps=time)
        with FakeHc() as fake, patch.object(factory, "time", clock):
            hc = factory.Hc()
            initial = {"spaces": [self.space("space", self.tab("team", self.pane("old")))]}
            hc.doc_set(initial, 0)
            wrote = []

            def change(doc):
                wrote.append(factory.where(doc, "old"))
                if len(wrote) == 1:
                    moved = {"spaces": [self.space("elsewhere", self.tab("moved", self.pane("old"), self.pane("owner")))]}
                    hc.doc_set(moved, 1)
                return factory.swap_terminal(doc, "old", "new")

            self.assertIsNone(factory.edit_layout(hc, change))
            current, version = hc.doc_get()
            self.assertEqual(wrote, [("space", "team"), ("elsewhere", "moved")])
            self.assertEqual(factory.where(current, "new"), ("elsewhere", "moved"))
            self.assertIn("owner", factory.blocks(current))
            self.assertEqual(version, 3)
            self.assertEqual(len(fake.calls("doc.set")), 4)
            clock.sleep.assert_called_once_with(0.05)

    @fake_only
    def test_edit_layout_gives_up_after_its_last_conflict(self):
        clock = unittest.mock.Mock(wraps=time)
        clock.sleep.return_value = None
        with FakeHc() as fake, patch.object(factory, "time", clock):
            hc = factory.Hc()
            fake.doc_conflicts(factory.CAS_TRIES)
            self.assertEqual(factory.edit_layout(hc, lambda doc: True), "another client kept changing it")
            self.assertEqual(len(fake.calls("doc.set")), factory.CAS_TRIES)
            self.assertEqual(clock.sleep.call_count, factory.CAS_TRIES - 1)

    @fake_only
    def test_edit_layout_refuses_an_unexpected_doc(self):
        bad_layouts = ([], {}, {"spaces": [self.space("s", {"id": "t", "root": {"id": "r", "type": "row"}})]})
        with FakeHc() as fake:
            hc = factory.Hc()
            for malformed in bad_layouts:
                with self.subTest(malformed=malformed):
                    _, version = hc.doc_get()
                    hc.doc_set(malformed, version)
                    count = len(fake.calls("doc.set"))
                    edit = unittest.mock.Mock(return_value=True)
                    self.assertEqual(factory.edit_layout(hc, edit), "the herdr-app doc has an unexpected shape")
                    edit.assert_not_called()
                    self.assertEqual(len(fake.calls("doc.set")), count)

    @fake_only
    def test_edit_layout_skips_write_for_noop_and_reports_transport_errors(self):
        with FakeHc() as fake:
            hc = factory.Hc()
            self.assertIsNone(factory.edit_layout(hc, lambda doc: False))
            self.assertFalse(fake.calls("doc.set"))
        for method, error in (("doc_get", factory.HcDown(False, "core unavailable")),
                              ("doc_set", factory.HcError("invalid_params", "cannot edit"))):
            with self.subTest(method=method), patch.object(hc, "doc_get", return_value=(None, 0)):
                with patch.object(hc, method, side_effect=error):
                    self.assertEqual(factory.edit_layout(hc, lambda doc: True), str(error))


class TeamLookupTests(unittest.TestCase):
    def setUp(self):
        self.env = self.enterContext(Env(UI))
        self.enterContext(patch.dict(os.environ, self.env.env, clear=True))
        self.root = self.env.repo
        self.cfg = factory.Config(self.root)
        self.key = factory.team_key(self.root)
        self.core = "fakecore00000000"
        self.args = types.SimpleNamespace(cwd=str(self.root / "sub"))

    def make_state(self, core=None):
        core = self.core if core is None else core
        state = factory.state_dir(self.root, core)
        factory.update_team(state, root=str(self.root), team=self.key, core=core, up=True)
        return state

    def labels(self, state, member="lead-dev"):
        return {"factory.team": self.key, "factory.dir": str(state),
                "factory.kind": "member", "factory.member": member}

    def inbox(self, count=10, for_name=None, *, ids=None):
        out, err = io.StringIO(), io.StringIO()
        args = ["inbox", str(count), "--cwd", self.args.cwd]
        if for_name is not None:
            args.extend(["--for", for_name])
        if ids is not None:
            args.extend(["--id", ids])
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = 0
            try:
                factory.main(args)
            except SystemExit as error:
                code = error.code
        return code, out.getvalue(), err.getvalue()

    def test_two_cache_homes_share_one_log(self):
        state = self.make_state()
        with FakeHc() as fake:
            term = fake.add(self.labels(state))
            with patch.dict(os.environ, {"HC_TERMINAL_ID": term, "XDG_CACHE_HOME": str(self.env.root / "elsewhere")}):
                hc = factory.Hc()
                cfg, resolved, caller = factory.resolve_team(types.SimpleNamespace(cwd="/unrelated"), hc)
                self.assertEqual((cfg.root, resolved, caller["address"]), (self.root, state, term))
                self.assertEqual(hc.expect_core, self.core)
                factory.open_log(resolved).add("operator", ["lead-dev"], "shared text")
        self.assertFalse((self.env.root / "elsewhere").exists())
        self.assertEqual(factory.inbox_rows(factory.open_log(state), "lead-dev")[0][0]["text"], "shared text")

    def test_labelled_state_with_wrong_shape_or_team_is_refused_without_a_write(self):
        state = self.make_state()
        with FakeHc() as fake:
            for labels in (self.labels(state.parent), {**self.labels(state), "factory.team": "other"}):
                term = fake.add(labels)
                with (self.subTest(labels=labels), patch.dict(os.environ, {"HC_TERMINAL_ID": term}),
                      self.assertRaises(factory.Problem)):
                    factory.resolve_team(self.args, factory.Hc())
        self.assertFalse((state / "log.jsonl").exists())

    def test_state_for_live_team_prefers_the_labelled_operator(self):
        state = self.make_state()
        with FakeHc() as fake:
            other = self.env.root / "other-cache" / "factory-skill" / self.key / state.name
            fake.add(self.labels(other), created_ms=2)
            fake.add({**self.labels(state, "operator"), "factory.kind": "operator"}, created_ms=1)
            with patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.env.root / "elsewhere")}):
                self.assertEqual(factory.state_for(self.cfg, factory.Hc()), state)

    def test_inbox_default_name_is_the_callers(self):
        state = self.make_state()
        log = factory.open_log(state)
        log.add("operator", ["lead-dev"], "member only")
        log.add("lead-dev", ["operator"], "operator only")
        with FakeHc() as fake:
            term = fake.add(self.labels(state))
            with patch.dict(os.environ, {"HC_TERMINAL_ID": term}):
                code, output, err = self.inbox()
                self.assertEqual((code, err), (0, ""))
                self.assertIn("member only", output)
                self.assertNotIn("operator only", output)
                fake.stop()
                code, output, err = self.inbox()
                self.assertEqual((code, err), (0, ""))
                self.assertIn("operator only", output)

    def test_offline_selection(self):
        older = self.make_state("11111111old")
        newer = self.make_state("22222222new")
        metadata = self.make_state("33333333meta")
        (older.parent / "alias").symlink_to(metadata, target_is_directory=True)
        for second, candidate in enumerate((older, newer, metadata), 1):
            os.utime(candidate / "team.json", (second, second))
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(factory.state_for(self.cfg, None), metadata)
        self.assertEqual(err.getvalue(), f"using {metadata}\n")
        for state in (older, newer):
            factory.open_log(state).add("lead-dev", ["operator"], state.name)
        os.utime(older / "log.jsonl", (5, 5))
        os.utime(newer / "log.jsonl", (6, 6))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(factory.state_for(self.cfg, None), newer)
            os.utime(newer / "log.jsonl", (5, 5))
            self.assertEqual(factory.state_for(self.cfg, None), older)
        (metadata / "log.jsonl").symlink_to(older / "log.jsonl")
        code, output, err = self.inbox()
        self.assertEqual((code, output), (2, ""))
        self.assertIn(str(metadata / "log.jsonl"), err)

    def test_inbox_without_team_state_exits_2(self):
        with patch.object(factory, "Hc", side_effect=AssertionError("offline inbox called hc")):
            code, output, err = self.inbox()
            self.assertEqual((code, output), (2, ""))
            self.assertIn("no team state", err)
            self.make_state()
            self.assertEqual(self.inbox(), (0, "no messages for @operator\n", ""))

    def test_inbox_filters_and_shows_outcome(self):
        log = factory.open_log(self.make_state())
        log.add("operator", ["lead-dev"], "line one\nline two")
        log.add("factory", ["operator"], "note", kind="note")
        log.out(factory.Box(log.path), 1, "lead-dev", "queued", why="blocked")
        original = log.path.read_bytes()
        code, output, err = self.inbox(count=1, for_name="@lead-dev")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("[message 1 | from operator | to lead-dev | sent ", output)
        self.assertIn("Outcome: queued (blocked)\n    line one\n    line two\n", output)
        self.assertNotIn("note", output)
        self.assertIn("[factory note] [message 2 | to operator | sent ", self.inbox()[1])
        self.assertEqual(log.path.read_bytes(), original)
        self.assertEqual(self.inbox(count=0)[0], 2)

    def test_inbox_by_numbers_and_ranges(self):
        log = factory.open_log(self.make_state())
        for name in ("lead-dev", "operator", "lead-dev", "lead-dev", "lead-dev"):
            log.add("pm", [name], f"text for {name}")
        before = log.path.read_bytes()
        code, out, err = self.inbox(count=0, for_name="lead-dev", ids="3,1-3,1,5-99999999999")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(re.findall(r"^\[message (\d+) ", out, re.M), ["1", "3", "5"])
        self.assertNotIn("text for operator", out)
        self.assertEqual(log.path.read_bytes(), before)

    def test_inbox_id_names_a_number_not_for_the_recipient(self):
        log = factory.open_log(self.make_state())
        log.add("operator", ["lead-dev"], "member only")
        log.add("lead-dev", ["operator"], "operator only")
        code, out, err = self.inbox(ids="1,2,99")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("message 1: none for @operator", out)
        self.assertIn("message 99: none for @operator", out)
        self.assertIn("operator only", out)
        self.assertNotIn("member only", out)

    def test_inbox_id_malformed_is_refused(self):
        for ids in ("", "0", "1,", "a", "3-1", "1--3", "1-0"):
            with self.subTest(ids=ids):
                code, out, err = self.inbox(ids=ids)
                self.assertEqual((code, out), (2, ""))
                self.assertIn("positive message IDs or ascending ranges", err)

    def test_pending_lines(self):
        state = self.make_state()
        log = factory.open_log(state)
        self.assertEqual(factory.pending_lines(None, "operator"), ["pending: none"])
        self.assertEqual(factory.pending_lines(state, "operator"), ["pending: none"])
        with patch.object(factory, "utc_now", return_value="2026-11-26T17:00:00Z"):
            log.add("pm", ["operator", "lead-dev"], "oldest")
            log.add("pm", ["operator"], "next")
        log.out(factory.Box(log.path), 1, "operator", "queued", why="blocked")
        now = datetime.datetime.fromisoformat("2026-11-26T17:03:00Z").timestamp()
        self.assertEqual(factory.pending_lines(state, "operator", now), [
            "pending: @operator 2 (oldest 3m, blocked); @lead-dev 1 (oldest 3m, waiting)",
            "read them with: " + CMD("inbox", "--for", "operator"),
        ])
        self.assertEqual(len(factory.pending_lines(state, "reviewer", now)), 1)
        with log.path.open("ab") as stream:
            stream.write(b'{"t":"msg","id":3,"at":"2026-11-26T17:00:00Z","from":"pm","to":["operator"],'
                         b'"kind":"say","text":"no ok"}\n')
        self.assertIn("log: 1 uncommitted entry (never delivered)", factory.pending_lines(state, "operator", now))
        with log.path.open("ab") as stream:
            stream.write(b"torn")
        self.assertIn("message log needs repair", factory.pending_lines(state, "operator", now)[0])


class MemberPromptTests(unittest.TestCase):
    def setUp(self):
        self.env = self.enterContext(Env(UI))

    def test_member_prompt_has_label_based_say_and_names_the_outcomes(self):
        prompt = self.env.run("brief", "lead-dev").stdout
        self.assertIn(f"python3 {SCRIPT} say NAME --file", prompt)
        self.assertNotIn("say --cwd", prompt)
        for word in ("delivered", "sending", "queued", "unconfirmed", "dropped", "nothing sent", "not stored",
                     "not confirmed stored"):
            self.assertIn(f"`{word}`", prompt)
        self.assertIn("resend only when asked", prompt)


class LogTests(unittest.TestCase):
    """The v2 message log (message_log.md, phase_plans/phase_3.md §§2-4)."""

    def setUp(self):
        self.base = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.base / "team" / "core"
        self.log = factory.Log(self.state)

    def lines(self):
        return self.log.path.read_bytes().splitlines()

    def test_review_metadata_requires_a_pair_on_an_ordinary_say(self):
        for extra in ({"review_branch": "topic"}, {"review_commit": "a" * 64},
                      {"review_branch": "", "review_commit": "a" * 64},
                      {"review_branch": "topic", "review_commit": "a" * 64, "kind": "brief"},
                      {"review_branch": "topic", "review_commit": "a" * 64, "no_wake": True}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.log.add("operator", ["reviewer"], "Review this", **extra)
        self.assertFalse(self.log.path.exists())
        ident, _, _ = self.log.add("operator", ["reviewer"], "Review this",
                                  review_branch="topic", review_commit="A" * 64)
        message = self.box().msgs[ident]
        self.assertEqual(message["review_commit"], "a" * 64)
        self.write_raw({**message, "id": ident + 1, "review_branch": ""})
        self.assert_damage(3, "short local branch name")

    def box(self):
        records, end = self.log.read()
        box = factory.Box(self.log.path)
        box.apply(records)
        box.offset = end
        return box

    def write_raw(self, *records):
        """Append records as they are, bypassing Log (to build histories, valid or damaged)."""
        if not self.log.path.exists():
            self.log.add("lead-dev", ["operator"], "seed")
        with self.log.path.open("ab") as f:
            for rec in records:
                f.write(rec if isinstance(rec, bytes) else (json.dumps(rec) + "\n").encode())

    def assert_damage(self, line, reason):
        before = self.log.path.read_bytes()
        with self.assertRaises(factory.LogDamage) as raised:
            self.log.read()
        self.assertEqual(raised.exception.line, line)
        self.assertIn(reason, raised.exception.reason)
        with self.assertRaises(factory.LogDamage):
            self.log.add("lead-dev", ["operator"], "after damage")
        self.assertEqual(self.log.path.read_bytes(), before)

    # ids, content, files

    def test_optional_reply_flags_and_invalid_combinations(self):
        self.log.add("operator", ["reviewer"], "ordinary")
        self.log.add("operator", ["reviewer"], "question", needs_reply=True)
        self.log.add("reviewer", ["operator"], "answer", reply_to=[1, 2, 2], needs_reply=True)
        self.log.add("reviewer", ["operator"], "update", no_wake=True)
        ordinary, question, answer, update = self.box().msgs.values()
        self.assertFalse(ordinary.keys() & {"needs_reply", "no_wake", "reply_to"})
        self.assertIs(question["needs_reply"], True)
        self.assertEqual(answer["reply_to"], [1, 2])
        self.assertIs(answer["needs_reply"], True)
        self.assertIs(update["no_wake"], True)
        before = self.lines()
        for flags in ({"no_wake": True, "needs_reply": True}, {"no_wake": True, "reply_to": [1]},
                      {"reply_to": [{}]}, {"reply_to": [True]}, {"reply_to": [0]}, {"reply_to": []},
                      {"needs_reply": 1}, {"no_wake": 1}, {"needs_reply": True, "kind": "brief"}):
            with self.subTest(flags=flags), self.assertRaises(ValueError):
                self.log.add("reviewer", ["operator"], "invalid", **flags)
        self.assertEqual(self.lines(), before)

    def test_reply_replay_follows_committed_links_per_responder(self):
        question = self.log.add("operator", ["reviewer", "pm"], "question", needs_reply=True)[0]
        answer = self.log.add("reviewer", ["operator"], "answer", reply_to=[question])[0]
        self.log.add("pm", ["operator"], "unlinked progress")
        self.log.add("lead-dev", ["operator"], "unaddressed responder", reply_to=[question])
        self.log.add("reviewer", ["pm"], "wrong destination", reply_to=[question])
        self.log.add("reviewer", ["operator"], "future target", reply_to=[200])
        self.write_raw({"t": "msg", "id": 200, "at": "2026-11-28T23:59:59Z", "kind": "say",
                        "from": "pm", "to": ["operator"], "text": "uncommitted reply", "reply_to": [question]})
        self.assertEqual(self.box().replies, {(question, "reviewer"): answer})

    def test_reply_replay_follows_correction_chains_only_for_matching_participants(self):
        op_question = self.log.add("operator", ["reviewer"], "question one", needs_reply=True)[0]
        pm_question = self.log.add("pm", ["reviewer"], "question two", needs_reply=True)[0]
        answer = self.log.add("reviewer", ["operator", "pm"], "initial answer", reply_to=[op_question, pm_question])[0]
        op_answer = self.log.add("reviewer", ["operator"], "separate answer", reply_to=[op_question])[0]
        correction = self.log.add("reviewer", ["operator"], "correction of initial answer", replaces=[answer])[0]
        last = self.log.add("reviewer", ["operator", "pm"], "follow-up correction", replaces=[correction])[0]
        self.log.add("operator", ["pm"], "someone else's correction", replaces=[answer])
        self.log.add("reviewer", ["pm"], "unrelated to operator", replaces=[op_answer])
        self.assertEqual(self.box().replies, {(op_question, "reviewer"): last, (pm_question, "reviewer"): answer})
        self.assertNotIn("reply_to", self.box().msgs[last])

    def test_first_id_is_one_and_ids_increase_across_reopen(self):
        self.assertEqual(self.log.add("lead-dev", ["operator"], "one")[0], 1)
        self.assertEqual(factory.Log(self.state).add("reviewer", ["operator", "lead-dev"], "two")[0], 2)
        records, end = self.log.read()
        self.assertEqual([(r["t"], r["id"]) for r in records], [("msg", 1), ("ok", 1), ("msg", 2), ("ok", 2)])
        self.assertEqual(end, self.log.path.stat().st_size)

    def test_add_returns_offset_after_its_commit(self):
        ident, end, warning = self.log.add("lead-dev", ["operator"], "x")
        self.assertIsNone(warning)
        self.assertEqual(self.log.read(end), ([], end))
        self.log.add("pm", ["operator"], "y")
        self.assertEqual([r["t"] for r in self.log.read(end)[0]], ["msg", "ok"])

    def test_text_is_stored_byte_for_byte(self):
        text = 'line one\n\t"quoted" — ünïcode ✓\nends with @reviewer'
        self.log.add("lead-dev", ["operator"], text)
        self.assertEqual(self.box().msgs[1]["text"], text)
        self.log.add("lead-dev", ["operator"], text + "\n")
        self.assertEqual(self.box().msgs[2]["text"], text + "\n")

    def test_message_fields(self):
        self.log.add("factory", ["operator"], "quiet", kind="note", meta={"what": "quiet"})
        self.log.add("lead-dev", ["operator"], "file", file="/abs/messages/lead-dev/a-1.md")
        msgs = self.box().msgs
        self.assertRegex(msgs[1]["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual((msgs[1]["kind"], msgs[1]["meta"]), ("note", {"what": "quiet"}))
        self.assertEqual(msgs[2]["file"], "/abs/messages/lead-dev/a-1.md")

    def test_unserializable_or_nan_meta_touches_nothing(self):
        for meta in ({"x": float("nan")}, {"x": object()}):
            with self.subTest(meta=meta), self.assertRaises(ValueError):
                self.log.add("factory", ["operator"], "note", kind="note", meta=meta)
        self.assertFalse(self.state.exists())

    def test_offset_must_be_a_non_negative_integer(self):
        for offset in (-1, 1.5, True, "0"):
            with self.subTest(offset=offset), self.assertRaises(ValueError):
                self.log.read(offset)

    def test_invalid_arguments_raise_before_writing(self):
        for args, kwargs in (
            (("", ["operator"], "x"), {}),
            (("lead-dev", [], "x"), {}),
            (("lead-dev", ["operator", "operator"], "x"), {}),
            (("lead-dev", ["lead-dev"], "x"), {}),
            (("lead-dev", ["operator"], b"x"), {}),
            (("lead-dev", ["operator"], "x"), {"kind": "wait"}),
            (("lead-dev", ["operator"], "x"), {"file": "relative.md"}),
            (("lead-dev", ["operator"], "x"), {"meta": ["not", "object"]}),
        ):
            with self.subTest(args=args, kwargs=kwargs), self.assertRaises(ValueError):
                self.log.add(*args, **kwargs)
        self.assertFalse(self.state.exists())

    def test_uncommitted_entry_uses_up_its_id(self):
        self.write_raw({"t": "msg", "id": 2, "at": "2026-11-26T17:00:00Z", "from": "pm", "to": ["operator"],
                        "kind": "say", "text": "never committed"})
        box = self.box()
        self.assertNotIn(2, box.msgs)
        self.assertEqual((box.uncommitted, box.highest), (1, 2))
        self.assertEqual([m["id"] for m, _ in box.pending()], [1])
        self.assertEqual(self.log.add("pm", ["operator"], "next")[0], 3)
        self.assertEqual(self.box().uncommitted, 1)

    def test_files_are_private(self):
        self.log.add("lead-dev", ["operator"], "x")
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), ["log.check", "log.jsonl"])   # no lock file
        for name in ("log.jsonl", "log.check"):
            with self.subTest(name=name):
                self.assertEqual(stat.S_IMODE((self.state / name).stat().st_mode), 0o600)

    def test_symlinked_log_is_refused(self):
        self.log.add("lead-dev", ["operator"], "x")
        outside = self.base / "outside.jsonl"
        self.log.path.rename(outside)
        self.log.path.symlink_to(outside)
        for attempt in (self.log.read, lambda: self.log.add("lead-dev", ["operator"], "y")):
            with self.subTest(attempt=attempt), self.assertRaises(OSError):
                attempt()
        self.assertEqual(len(outside.read_bytes().splitlines()), 2)

    def test_symlinked_state_directory_is_refused(self):
        real = self.base / "elsewhere"
        real.mkdir(mode=0o700)
        self.state.parent.mkdir(parents=True)
        self.state.symlink_to(real)
        with self.assertRaises(OSError):
            self.log.add("lead-dev", ["operator"], "x")
        self.assertEqual(list(real.iterdir()), [])

    def test_reading_creates_nothing(self):
        self.assertEqual(self.log.read(), ([], 0))
        self.assertFalse(self.state.exists())
        self.state.mkdir(parents=True)
        self.assertEqual(self.log.read(), ([], 0))
        self.assertEqual(list(self.state.iterdir()), [])

    def test_reader_does_not_chmod(self):
        self.log.add("lead-dev", ["operator"], "x")
        os.chmod(self.log.path, 0o640)
        self.log.read()
        self.assertEqual(stat.S_IMODE(self.log.path.stat().st_mode), 0o640)

    def test_checkpoint_without_log_is_damage(self):
        self.log.add("lead-dev", ["operator"], "x")
        self.log.path.unlink()
        for attempt in (self.log.read, lambda: self.log.add("lead-dev", ["operator"], "y")):
            with self.subTest(attempt=attempt), self.assertRaisesRegex(factory.LogDamage, "log.check remains"):
                attempt()

    def test_readers_refuse_a_symlinked_state_directory(self):
        self.log.add("lead-dev", ["operator"], "x")
        alias = self.base / "alias"
        alias.symlink_to(self.state)
        with self.assertRaisesRegex(OSError, "symbolic link"):
            factory.Log(alias).read()

    def test_started_must_be_a_bool_or_null(self):
        for started in (1, 0, 1.0):
            with self.subTest(started=started):
                self.setUp()
                self.write_raw({"t": "out", "id": 1, "to": "operator", "o": "sending", "term": "t1",
                                "at": "2026-11-26T17:00:01Z"},
                               {"t": "out", "id": 1, "to": "operator", "o": "delivered", "at": "2026-11-26T17:00:02Z",
                                "term": "t1", "turn": 1, "started": started})
                self.assert_damage(4, "started")

    def test_unsafe_checkpoint_is_an_error_not_a_cache_miss(self):
        self.log.add("lead-dev", ["operator"], "x")
        outside = self.base / "outside.check"
        outside.write_text("{}")
        self.log.check_path.unlink()
        self.log.check_path.symlink_to(outside)
        with self.assertRaises(OSError):
            self.log.add("lead-dev", ["operator"], "y")
        self.assertTrue(self.log.check_path.is_symlink())
        self.assertEqual(outside.read_text(), "{}")

    def test_orphan_checkpoint_is_damage_for_readers(self):
        self.log.add("lead-dev", ["operator"], "x")
        self.log.path.unlink()
        with self.assertRaisesRegex(factory.LogDamage, "log.check remains"):
            self.log.read()

    def test_a_damaged_batch_leaves_the_box_unusable_until_rebuilt(self):
        self.log.add("lead-dev", ["operator"], "x")
        box = self.box()
        sending = {"t": "out", "id": 1, "to": "operator", "o": "sending", "term": "t1", "at": "2026-11-26T17:00:01Z"}
        with self.assertRaises(factory.LogDamage):
            box.apply([sending, sending])
        for use in (lambda: box.outcome(1, "operator"), box.pending, lambda: box.apply([])):
            with self.subTest(use=use), self.assertRaises(factory.LogDamage):
                use()
        self.assertTrue(self.log.out(box, 1, "operator", "sending", term="t1"))   # out rebuilds it from the file
        self.assertEqual(box.outcome(1, "operator")["o"], "sending")

    def test_a_malformed_lineage_is_a_miss(self):
        self.log.add("pm", ["operator"], "one")
        raw = self.log.check_path.read_text()
        check = json.loads(raw)
        self.log.check_path.write_text(raw.replace(json.dumps(check["lineage"]), '"\\ud800"'))
        self.assertEqual(self.log.add("pm", ["operator"], "two")[0], 2)    # one full validation, then a new proof
        self.assertRegex(json.loads(self.log.check_path.read_text())["lineage"], r"^[0-9a-f]{16}$")

    def test_the_state_directory_is_the_lock(self):
        """Writers flock the state directory: another descriptor of it cannot take the lock meanwhile."""
        self.log.add("lead-dev", ["operator"], "x")
        other = os.open(self.state, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with self.log.locked(exclusive=True):
                with self.assertRaises(BlockingIOError):
                    factory.fcntl.flock(other, factory.fcntl.LOCK_EX | factory.fcntl.LOCK_NB)
                with self.assertRaises(BlockingIOError):
                    factory.fcntl.flock(other, factory.fcntl.LOCK_SH | factory.fcntl.LOCK_NB)
            factory.fcntl.flock(other, factory.fcntl.LOCK_SH | factory.fcntl.LOCK_NB)   # readers share
            with self.log.locked(exclusive=False):
                pass
            factory.fcntl.flock(other, factory.fcntl.LOCK_UN)
        finally:
            os.close(other)

    def test_a_held_lock_blocks_writers_with_or_without_a_checkpoint(self):
        self.log.add("lead-dev", ["operator"], "x")
        for checkpoint in (True, False):
            with self.subTest(checkpoint=checkpoint):
                if not checkpoint:
                    self.log.check_path.unlink(missing_ok=True)
                held = os.open(self.state, os.O_RDONLY | os.O_DIRECTORY)
                factory.fcntl.flock(held, factory.fcntl.LOCK_EX)          # another writer, mid-operation
                before = self.log.path.read_bytes()
                results = []
                writer = threading.Thread(target=lambda: results.append(factory.Log(self.state).add("pm", ["x"], "y")))
                writer.start()
                writer.join(0.5)
                self.assertTrue(writer.is_alive())                       # blocked, not appending beside it
                self.assertEqual(self.log.path.read_bytes(), before)
                os.close(held)                                           # the other writer is done
                writer.join(10)
                self.assertEqual(len(results), 1)

    def test_concurrent_first_writers_without_a_checkpoint_all_commit(self):
        """Fresh store, checkpoints unavailable, writers racing from the start: every id once, nothing lost."""
        barrier, errors = threading.Barrier(4), []

        def writer(n):
            log = factory.Log(self.state)
            barrier.wait()
            try:
                for k in range(10):
                    log.add(f"w{n}", ["operator"], str(k))
            except Exception as error:    # collected, so a failure names itself
                errors.append(error)
        with patch.object(factory.Log, "_write_checkpoint", lambda log, last: None):
            threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(60)
        self.assertEqual(errors, [])
        self.assertFalse(self.log.check_path.exists())
        records, _ = self.log.read()
        self.assertEqual([r["id"] for r in records if r["t"] == "msg"], list(range(1, 41)))

    def test_a_filesystem_that_cannot_lock_a_directory_is_named(self):
        for code in (errno.EBADF, errno.ENOLCK, errno.EIO):
            with self.subTest(code=code), \
                    patch.object(factory.fcntl, "flock", side_effect=OSError(code, os.strerror(code))), \
                    self.assertRaisesRegex(OSError, "cannot lock the state directory.*XDG_CACHE_HOME") as raised:
                self.log.add("pm", ["operator"], "x")
            self.assertEqual(raised.exception.errno, code)
            self.assertEqual(raised.exception.__cause__.errno, code)

    def test_a_new_store_is_durable_before_its_first_commit(self):
        """The directory chain is synced by the writer that creates the log, whoever made the directories;
        if that fails nothing is stored, and a retry commits id 1 normally."""
        self.state.mkdir(parents=True, mode=0o700)            # made by a writer that died right after mkdir
        real_fsync, synced = os.fsync, []

        def failing(fd):
            synced.append(os.fstat(fd).st_ino)
            if len(synced) == 1:
                raise OSError(5, "Input/output error")
            return real_fsync(fd)
        with patch.object(factory.os, "fsync", failing), self.assertRaisesRegex(factory.NotStored, "durable"):
            self.log.add("pm", ["operator"], "x")
        self.assertFalse(self.log.path.exists())
        self.assertEqual(synced[0], os.stat(self.state.parent).st_ino)       # the parent's entry first
        synced.clear()
        with patch.object(factory.os, "fsync", lambda fd: (synced.append(os.fstat(fd).st_ino), real_fsync(fd))[1]):
            self.assertEqual(self.log.add("pm", ["operator"], "x"), (1, self.log.path.stat().st_size, None))
        self.assertIn(os.stat(self.state.parent).st_ino, synced)
        self.assertIn(os.stat(self.base).st_ino, synced)

    def test_components_below_the_cache_base_are_never_followed(self):
        """The owner's cache base may be a symbolic link; factory-skill/<team>/<core> below it never are."""
        real_base = self.base / "real-cache"
        real_base.mkdir()
        (self.base / "cache").symlink_to(real_base)
        state = self.base / "cache" / "factory-skill" / "team" / "core"
        log = factory.Log(state, base=self.base / "cache")
        self.assertEqual(log.add("pm", ["operator"], "x")[0], 1)
        self.assertTrue((real_base / "factory-skill" / "team" / "core" / "log.jsonl").exists())
        for name, link in (("factory-skill", self.base / "cache" / "factory-skill"),
                           ("team", self.base / "cache" / "factory-skill" / "team")):
            with self.subTest(component=name):
                elsewhere = self.base / f"elsewhere-{name}"
                shutil.move(str(link), elsewhere)
                link.symlink_to(elsewhere)
                before = sorted(str(p) for p in elsewhere.rglob("*"))
                for attempt in (lambda: log.add("pm", ["operator"], "y"), log.read):
                    with self.assertRaisesRegex(OSError, "symbolic link"):
                        attempt()
                self.assertEqual(sorted(str(p) for p in elsewhere.rglob("*")), before)
                link.unlink()
                shutil.move(str(elsewhere), link)
        with self.assertRaises(ValueError):
            factory.Log(self.base / "other" / "core", base=self.base / "cache")

    def test_a_state_directory_moved_while_locking_is_damage(self):
        self.log.add("pm", ["operator"], "x")
        moved = self.base / "moved"
        real_flock = factory.fcntl.flock

        def move_then_lock(fd, op):
            if op == factory.fcntl.LOCK_EX and not moved.exists():
                self.state.rename(moved)                  # renamed with its log, a new one in its place
                self.state.mkdir(mode=0o700)
            return real_flock(fd, op)
        with patch.object(factory.fcntl, "flock", move_then_lock), \
                self.assertRaisesRegex(factory.LogDamage, "moved or replaced"):
            self.log.add("pm", ["operator"], "y")
        self.assertEqual(len((moved / "log.jsonl").read_bytes().splitlines()), 2)
        self.assertEqual(list(self.state.iterdir()), [])

    def test_a_state_directory_moved_during_the_write_is_reported(self):
        self.log.add("pm", ["operator"], "x")
        moved = self.base / "moved"
        real = factory.Log._append

        def move_after_msg(log, line):
            result = real(log, line)
            if b'"t":"msg"' in line and not moved.exists():
                self.state.rename(moved)
                self.state.mkdir(mode=0o700)
            return result
        with patch.object(factory.Log, "_append", move_after_msg), \
                self.assertRaisesRegex(OSError, "moved during the write; message 2 is in the moved directory"):
            self.log.add("pm", ["operator"], "y")
        committed = [json.loads(line)["id"] for line in (moved / "log.jsonl").read_bytes().splitlines()
                     if json.loads(line)["t"] == "ok"]
        self.assertEqual(committed, [1, 2])                         # committed, in the moved directory

    def test_an_edited_checkpoint_is_a_miss_not_a_wrong_id(self):
        self.log.add("pm", ["operator"], "one")
        self.log.add("pm", ["operator"], "two")
        check = json.loads(self.log.check_path.read_text())
        check["last"] = 1                                 # valid JSON, consistent stat fields, a wrong id
        self.log.check_path.write_text(json.dumps(check))
        self.assertEqual(self.log.add("pm", ["operator"], "three")[0], 3)
        self.assertEqual(len(self.log.read()[0]), 6)

    def test_receipts_need_their_fields(self):
        msg = {"t": "out", "id": 1, "to": "operator", "at": "2026-11-26T17:00:01Z"}
        for history, reason in (
            ([{**msg, "o": "sending"}], "terminal ID of sending"),
            ([{**msg, "o": "sending", "term": "t1"}, {**msg, "o": "delivered", "started": True, "turn": 1}],
             "terminal ID of delivered"),
            ([{**msg, "o": "sending", "term": "t1"}, {**msg, "o": "delivered", "term": "t1", "turn": 1}],
             "started and turn"),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                self.write_raw(*history)
                self.assert_damage(2 + len(history), reason)
        self.setUp()
        self.write_raw({**msg, "o": "sending", "term": "t1"},
                       {**msg, "o": "delivered", "term": "t1", "started": None, "turn": 0})   # null started is fine
        self.assertEqual(self.box().outcome(1, "operator")["o"], "delivered")
        box = self.box()
        for o, extra in (("sending", {}), ("delivered", {"term": "t1"}), ("delivered", {"term": "t1", "turn": 1})):
            with self.subTest(o=o, extra=extra), self.assertRaises(ValueError):
                self.log.out(box, 1, "operator", o, **extra)

    # validation

    def test_incomplete_last_line_is_damage(self):
        self.write_raw(b'{"t":"ok","id":1')
        self.assert_damage(3, "incomplete line")

    def test_blank_line_is_damage(self):
        self.write_raw(b"\n")
        self.assert_damage(3, "blank line")

    def test_nonstandard_json_constants_are_damage(self):
        for constant in (b"NaN", b"Infinity", b"-Infinity"):
            with self.subTest(constant=constant):
                self.setUp()
                self.write_raw(b'{"t":"msg","id":2,"at":"2026-11-26T17:00:00Z","from":"pm","to":["operator"],'
                               b'"kind":"note","text":"x","meta":{"x":' + constant + b'}}\n', b'{"t":"ok","id":2}\n')
                self.assert_damage(3, "not standard JSON")

    def test_invalid_json_and_utf8_are_damage(self):
        for raw, reason in ((b"{not json}\n", "not JSON"), (b'{"t":"ok","x":"\xff"}\n', "not JSON"),
                            (b"[1,2]\n", "expected a JSON object")):
            with self.subTest(raw=raw):
                self.setUp()
                self.write_raw(raw)
                self.assert_damage(3, reason)

    def test_record_field_damage(self):
        msg = {"t": "msg", "id": 2, "at": "2026-11-26T17:00:00Z", "from": "pm", "to": ["operator"],
               "kind": "say", "text": "x"}
        for field, value, reason in (
            ("t", "note", "expected t of"), ("id", True, "positive integer id"), ("id", 0, "positive integer id"),
            ("at", "yesterday", "UTC at"), ("at", "2026-99-99T99:99:99Z", "UTC at"),
            ("at", "2026-02-30T12:00:00Z", "UTC at"), ("at", "2026-11-26T24:00:00Z", "UTC at"),
            ("from", "", "sender"), ("to", [], "distinct recipients"),
            ("to", ["pm"], "distinct recipients"), ("to", ["a", "a"], "distinct recipients"),
            ("kind", "wait", "kind say"), ("text", None, "expected text"), ("file", "rel.md", "absolute file"),
            ("meta", 3, "meta to be an object"),
        ):
            with self.subTest(field=field, value=value):
                self.setUp()
                self.write_raw({**msg, field: value})
                self.assert_damage(3, reason)

    def test_outcome_field_damage(self):
        out = {"t": "out", "id": 1, "to": "operator", "o": "queued", "why": "blocked", "at": "2026-11-26T17:00:01Z"}
        for changes, reason in (
            ({"o": "lost"}, "known outcome"), ({"why": "tired"}, "queue reason"), ({"to": ""}, "a recipient"),
            ({"o": "dropped", "why": " "}, "reason for dropped"), ({"o": "sending", "term": 7}, "terminal ID"),
            ({"o": "sending", "started": "yes"}, "started"), ({"o": "sending", "turn": True}, "turn"),
            ({"at": None}, "UTC at"), ({"at": "2026-13-01T00:00:00Z"}, "UTC at"),
        ):
            with self.subTest(changes=changes):
                self.setUp()
                self.write_raw({**out, **changes})
                self.assert_damage(3, reason)

    def test_ids_out_of_order_is_damage(self):
        self.write_raw({"t": "msg", "id": 1, "at": "2026-11-26T17:00:00Z", "from": "pm", "to": ["operator"],
                        "kind": "say", "text": "again"})
        self.assert_damage(3, "not above 1")

    def test_ok_must_follow_its_msg(self):
        for extra, line in (([{"t": "ok", "id": 1}], 3), ([{"t": "ok", "id": 7}], 3)):
            with self.subTest(extra=extra):
                self.setUp()
                self.write_raw(*extra)
                self.assert_damage(line, "does not follow its message")

    def test_outcome_references_are_checked(self):
        uncommitted = {"t": "msg", "id": 2, "at": "2026-11-26T17:00:00Z", "from": "pm", "to": ["operator"],
                       "kind": "say", "text": "x"}
        cases = (
            ([{"t": "out", "id": 9, "to": "operator", "o": "sending", "term": "t1", "at": "2026-11-26T17:00:01Z"}], 3,
             "unknown message"),
            ([{"t": "out", "id": 1, "to": "pm", "o": "sending", "term": "t1", "at": "2026-11-26T17:00:01Z"}], 3,
             "non-recipient"),
            ([uncommitted, {"t": "out", "id": 2, "to": "operator", "o": "sending", "term": "t1",
                            "at": "2026-11-26T17:00:01Z"}],
             4, "unknown message"),
        )
        for extra, line, reason in cases:
            with self.subTest(reason=reason, line=line):
                self.setUp()
                self.write_raw(*extra)
                self.assert_damage(line, reason)

    def test_damaged_prefix_blocks_a_valid_later_row(self):
        self.log.add("lead-dev", ["operator"], "seed")
        self.log.add("pm", ["operator"], "second")
        data = bytearray(self.log.path.read_bytes())
        data[data.index(b'"seed"') + 1:data.index(b'"seed"') + 2] = b"\xff"
        self.log.path.write_bytes(bytes(data))
        self.log.path.touch()
        with open(self.log.path, "ab") as f:
            f.write(b'{"t":"out","id":2,"to":"operator","o":"sending","at":"2026-11-26T17:00:01Z"}\n')
        self.assert_damage(1, "not JSON")

    def test_offsets_must_be_line_starts_inside_the_log(self):
        self.log.add("lead-dev", ["operator"], "x")
        size = self.log.path.stat().st_size
        with self.assertRaisesRegex(factory.LogDamage, "truncated"):
            self.log.read(size + 5)
        with self.assertRaisesRegex(factory.LogDamage, "not at the start of a line"):
            self.log.read(3)
        first = len(self.lines()[0]) + 1
        self.assertEqual(self.log.read(first)[0], [{"t": "ok", "id": 1}])

    def test_tail_damage_names_the_absolute_line(self):
        _, end, _ = self.log.add("lead-dev", ["operator"], "x")
        self.write_raw(b"garbage\n")
        with self.assertRaises(factory.LogDamage) as raised:
            self.log.read(end)
        self.assertEqual(raised.exception.line, 3)

    # replay

    def test_incremental_refresh_equals_full_replay(self):
        box = self.box()
        for n in range(3):
            self.log.add("pm", ["operator", "reviewer"], f"m{n}")
            records, end = self.log.read(box.offset)
            box.apply(records)
            box.offset = end
        full = self.box()
        self.assertEqual((box.msgs, box.highest, box.offset), (full.msgs, full.highest, full.offset))

    def test_message_waiting_for_its_commit_spans_batches(self):
        msg = {"t": "msg", "id": 2, "at": "2026-11-26T17:00:00Z", "from": "pm", "to": ["operator"],
               "kind": "say", "text": "x"}
        box = self.box()
        box.apply([msg])
        self.assertEqual((box.uncommitted, 2 in box.msgs), (1, False))
        box.apply([{"t": "ok", "id": 2}])
        self.assertEqual((box.uncommitted, 2 in box.msgs), (0, True))

    def test_default_outcome_and_pending(self):
        self.log.add("pm", ["operator", "reviewer"], "x")
        box = self.box()
        self.assertEqual(box.outcome(1, "operator"), {"o": "queued", "why": "waiting"})
        self.assertEqual([(m["id"], r) for m, r in box.pending()], [(1, "operator"), (1, "reviewer")])
        self.assertEqual([(m["id"], r) for m, r in box.pending("reviewer")], [(1, "reviewer")])


LOG_CHILD = r'''
import importlib.util, os, sys
spec = importlib.util.spec_from_file_location("factory", sys.argv[1])
factory = importlib.util.module_from_spec(spec)
spec.loader.exec_module(factory)
log, mode = factory.Log(sys.argv[2]), sys.argv[3]
if mode == "adds":
    for n in range(int(sys.argv[4])):
        log.add("w%s" % os.getpid(), ["operator"], "message %d" % n)
    sys.exit(0)
pause_after, real, calls = int(sys.argv[4]), factory.Log._append, [0]
def paused(self, line):
    result = real(self, line)
    calls[0] += 1
    if calls[0] == pause_after:
        os.write(1, b"paused\n")
        sys.stdin.read()          # the parent kills us here, holding the team lock
    return result
factory.Log._append = paused
log.add("lead-dev", ["operator"], "killed writer")
'''


class LogFaultTests(unittest.TestCase):
    """Append, commit and checkpoint under injected faults (phase_3.md §§3-4, §8 step 2)."""

    def setUp(self):
        self.base = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.base / "team" / "core"
        self.log = factory.Log(self.state)
        self.log.add("lead-dev", ["operator"], "seed")   # a valid checkpoint, so later adds read no log bytes
        self.fsyncs = 0

    def box(self):
        records, end = self.log.read()
        box = factory.Box(self.log.path)
        box.apply(records)
        box.offset = end
        return box

    def faults(self, writes=(), fsync_fail=(), truncate_fails=False, readback_fails=False, dirsync_fail=()):
        """Patch the module's os calls for the log only. writes: per os.write call, an int (bytes to write),
        "zero" or "fail"; later calls write fully. fsync_fail: which fsync calls (1-based) raise."""
        real_write, real_fsync, real_truncate, real_open = os.write, os.fsync, os.ftruncate, factory.private_open
        plan = list(writes)
        stack = contextlib.ExitStack()

        self.failed = False

        def write(fd, data):
            step = plan.pop(0) if plan else None
            if step == "fail":
                self.failed = True
                raise OSError(28, "No space left on device")
            if step == "zero":
                return 0
            return real_write(fd, bytes(data)[:step] if isinstance(step, int) else data)

        def fsync(fd):
            self.fsyncs += 1
            if self.fsyncs in fsync_fail:
                self.failed = True
                raise OSError(5, "Input/output error")
            return real_fsync(fd)

        def ftruncate(fd, size):
            if truncate_fails:
                raise OSError(5, "Input/output error")
            return real_truncate(fd, size)

        def private_open(path, flags, fix_mode=True, dir_fd=None):
            if readback_fails and self.failed and path == "log.jsonl" and flags == os.O_RDONLY:
                raise OSError(5, "Input/output error")
            return real_open(path, flags, fix_mode, dir_fd)
        stack.enter_context(patch.object(factory.os, "write", write))
        stack.enter_context(patch.object(factory.os, "fsync", fsync))
        stack.enter_context(patch.object(factory.os, "ftruncate", ftruncate))
        stack.enter_context(patch.object(factory, "private_open", private_open))
        dirsyncs = []

        def sync_directory(log):
            dirsyncs.append(1)
            if len(dirsyncs) in dirsync_fail:
                self.failed = True
                raise OSError(5, "Input/output error")
        stack.enter_context(patch.object(factory.Log, "_sync_directory", sync_directory))
        return stack

    def committed(self):
        box = self.box()
        return sorted(box.msgs), box.uncommitted

    # the commit matrix

    def test_failed_open_is_not_stored_clean(self):
        before = self.log.path.read_bytes()
        real_open = factory.private_open

        def refuse(path, flags, fix_mode=True, dir_fd=None):
            if path == "log.jsonl" and flags & os.O_WRONLY:
                raise PermissionError(13, "Permission denied")
            return real_open(path, flags, fix_mode, dir_fd)
        with patch.object(factory, "private_open", refuse), self.assertRaises(factory.NotStored) as raised:
            self.log.add("pm", ["operator"], "x")
        self.assertFalse(raised.exception.partial)
        self.assertEqual(self.log.path.read_bytes(), before)

    def test_short_writes_complete_the_line(self):
        with self.faults(writes=(3, 5, 1, 7)):
            self.log.add("pm", ["operator"], "written in pieces")
        self.assertEqual(self.committed(), ([1, 2], 0))

    def test_no_progress_or_a_failed_write_rolls_back(self):
        for writes in ((4, "zero"), (4, 2, "fail"), ("fail",)):
            with self.subTest(writes=writes):
                before = self.log.path.read_bytes()
                with self.faults(writes=writes), self.assertRaises(factory.NotStored) as raised:
                    self.log.add("pm", ["operator"], "x")
                self.assertFalse(raised.exception.partial)
                self.assertEqual(self.log.path.read_bytes(), before)
        self.assertEqual(self.log.add("pm", ["operator"], "next")[0], 2)

    def test_failed_sync_of_a_complete_line_is_rolled_back(self):
        before = self.log.path.read_bytes()
        with self.faults(fsync_fail=(1,)), self.assertRaises(factory.NotStored) as raised:
            self.log.add("pm", ["operator"], "x")
        self.assertFalse(raised.exception.partial)
        self.assertEqual(self.log.path.read_bytes(), before)

    def test_directory_sync_failure(self):
        before = self.log.path.read_bytes()
        with self.faults(dirsync_fail=(1,)), self.assertRaises(factory.NotStored) as raised:
            self.log.add("pm", ["operator"], "msg directory sync fails")
        self.assertFalse(raised.exception.partial)
        self.assertEqual(self.log.path.read_bytes(), before)
        with self.faults(dirsync_fail=(2,), truncate_fails=True):
            ident, _, warning = self.log.add("pm", ["operator"], "ok directory sync fails")
        self.assertEqual((ident, warning), (2, factory.STORED_WARNING))

    def test_truncate_succeeds_but_its_sync_fails(self):
        for failing in ((1, 2), (2, 3)):   # the msg append, then the ok append
            with self.subTest(failing=failing):
                self.setUp()
                before = self.log.path.read_bytes()
                with self.faults(fsync_fail=failing), self.assertRaises(factory.NotStored) as raised:
                    self.log.add("pm", ["operator"], "x")
                self.assertFalse(raised.exception.partial)
                if failing == (1, 2):
                    self.assertEqual(self.log.path.read_bytes(), before)
                else:
                    self.assertEqual(self.committed(), ([1], 1))   # the msg stays, inert

    def test_msg_sync_and_rollback_both_fail(self):
        with self.faults(fsync_fail=(1,), truncate_fails=True), self.assertRaises(factory.NotStored) as raised:
            self.log.add("pm", ["operator"], "x")
        self.assertFalse(raised.exception.partial)
        self.assertIn("uncommitted", raised.exception.detail)
        self.assertEqual(self.log.path.read_bytes().splitlines()[-1][:22], b'{"t":"msg","id":2,"at"')
        box = self.box()
        self.assertEqual((sorted(box.msgs), box.uncommitted, [m["id"] for m, _ in box.pending()]), ([1], 1, [1]))
        self.assertEqual(self.log.add("pm", ["operator"], "next")[0], 3)

    def test_ok_sync_and_rollback_both_fail_is_stored_with_a_warning(self):
        with self.faults(fsync_fail=(2,), truncate_fails=True):
            ident, end, warning = self.log.add("pm", ["operator"], "x")
        self.assertEqual((ident, warning), (2, factory.STORED_WARNING))
        self.assertEqual(end, self.log.path.stat().st_size)
        self.assertEqual([(m["id"], r) for m, r in self.box().pending()], [(1, "operator"), (2, "operator")])

    def test_partial_write_and_failed_rollback_is_damage(self):
        with self.faults(writes=(10, "fail"), truncate_fails=True), self.assertRaises(factory.NotStored) as raised:
            self.log.add("pm", ["operator"], "x")
        self.assertTrue(raised.exception.partial)
        with self.assertRaisesRegex(factory.LogDamage, "incomplete line"):
            self.log.read()
        with self.assertRaises(factory.LogDamage):
            self.log.add("pm", ["operator"], "refused on a damaged log")

    def test_partial_ok_and_failed_rollback_is_damage(self):
        with self.faults(writes=("full", 4, "fail"), truncate_fails=True), \
                self.assertRaises(factory.NotStored) as raised:
            self.log.add("pm", ["operator"], "x")
        self.assertTrue(raised.exception.partial)
        with self.assertRaisesRegex(factory.LogDamage, "incomplete line"):
            self.log.read()

    def test_unreadable_msg_readback_is_not_stored_partial(self):
        with self.faults(fsync_fail=(1,), truncate_fails=True, readback_fails=True), \
                self.assertRaises(factory.NotStored) as raised:
            self.log.add("pm", ["operator"], "x")
        self.assertTrue(raised.exception.partial)
        self.assertEqual(self.committed(), ([1], 1))

    def test_unreadable_ok_readback_reports_unknown_and_recovers_once(self):
        check = self.log.check_path.read_bytes()
        with self.faults(fsync_fail=(2,), truncate_fails=True, readback_fails=True), \
                self.assertRaises(OSError) as raised:
            self.log.add("pm", ["operator"], "x")
        self.assertNotIsInstance(raised.exception, factory.NotStored)
        self.assertIsInstance(raised.exception.__cause__, OSError)
        message = str(raised.exception)
        self.assertIn("message 2", message)
        self.assertIn(str(self.log.path), message)
        self.assertIn(factory.UNKNOWN, message)
        self.assertEqual(self.log.check_path.read_bytes(), check)
        records, _ = self.log.read()
        self.assertEqual([(r["t"], r["id"]) for r in records], [("msg", 1), ("ok", 1), ("msg", 2), ("ok", 2)])
        self.assertEqual(self.committed(), ([1, 2], 0))
        self.assertEqual(self.log.add("pm", ["operator"], "next")[0], 3)

    def test_failed_checkpoint_publication_keeps_the_commit(self):
        denied = OSError(13, "Permission denied")
        with patch.object(factory.os, "replace", side_effect=denied), \
                patch.object(factory.os, "unlink", side_effect=denied):   # its cleanup fails too
            ident, _, warning = self.log.add("pm", ["operator"], "x")
        self.assertEqual((ident, warning), (2, None))
        self.assertEqual(self.committed(), ([1, 2], 0))
        leftover = list(self.state.glob("log.check.*.tmp"))
        self.assertEqual(len(leftover), 1)
        with patch.object(factory.Log, "_snapshot", autospec=True,
                          side_effect=factory.Log._snapshot) as snapshot:
            self.assertEqual(factory.Log(self.state).add("pm", ["operator"], "y")[0], 3)
        self.assertTrue(any(c.args[1:] == (0,) for c in snapshot.call_args_list))   # the stale proof cost a read
        check = json.loads(self.log.check_path.read_text())            # unique temp names: publishing works again
        self.assertEqual((check["size"], check["last"]), (self.log.path.stat().st_size, 3))
        leftover[0].unlink()

    # outcomes under faults

    def test_sending_needs_a_synced_record_but_receipts_do_not(self):
        box = self.box()
        self.log.add("pm", ["operator"], "second")
        with self.faults(fsync_fail=(1,), truncate_fails=True), self.assertRaises(factory.NotStored) as raised:
            self.log.out(box, 1, "operator", "sending", term="t1")
        self.assertIn("not durable", raised.exception.detail)
        offset = box.offset
        self.assertEqual(self.box().outcome(1, "operator")["o"], "sending")   # the record is there
        self.assertFalse(self.log.out(box, 1, "operator", "sending", term="t1"))   # the next refresh sees it
        self.assertGreater(box.offset, offset)
        self.assertTrue(self.log.out(box, 2, "operator", "sending", term="t1"))
        with self.faults(fsync_fail=(1,), truncate_fails=True):
            self.assertTrue(self.log.out(box, 2, "operator", "delivered", term="t1", started=True, turn=3))
        self.assertEqual(self.box().outcome(2, "operator")["o"], "delivered")

    def test_unreadable_outcome_readback_raises(self):
        box = self.box()
        with self.faults(fsync_fail=(1,), truncate_fails=True, readback_fails=True), \
                self.assertRaisesRegex(OSError, "outcome sending for @operator of message 1.*do not resend"):
            self.log.out(box, 1, "operator", "sending", term="t1")

    # the checkpoint

    def test_matching_checkpoint_reads_no_log_bytes(self):
        with patch.object(factory.Log, "_snapshot", side_effect=AssertionError("full read")):
            self.assertEqual(self.log.add("pm", ["operator"], "x")[0], 2)

    def test_stale_or_broken_checkpoint_costs_one_full_validation(self):
        def stale_size():
            with self.log.path.open("ab") as f:
                f.write(b'{"t":"out","id":1,"to":"operator","o":"queued","why":"blocked","at":"2026-11-26T17:00:01Z"}\n')

        def stale_mtime():
            info = self.log.path.stat()
            os.utime(self.log.path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000))

        def new_inode():
            copy = self.state / "copy.jsonl"
            shutil.copyfile(self.log.path, copy)
            os.chmod(copy, 0o600)
            os.utime(copy, ns=(self.log.path.stat().st_atime_ns, self.log.path.stat().st_mtime_ns))
            copy.replace(self.log.path)
        for name, change in (("missing", lambda: self.log.check_path.unlink()),
                             ("garbage", lambda: self.log.check_path.write_text("{not json")),
                             ("negative", lambda: self.log.check_path.write_text(
                                 json.dumps({"ino": 1, "size": -1, "mtime_ns": 0, "last": 1}))),
                             ("size", stale_size), ("mtime", stale_mtime), ("inode", new_inode)):
            with self.subTest(name=name):
                change()
                with patch.object(factory.Log, "_snapshot", autospec=True,
                                  side_effect=factory.Log._snapshot) as snapshot:
                    self.log.add("pm", ["operator"], name)
                self.assertTrue(any(c.args[1:] == (0,) for c in snapshot.call_args_list))
                check = json.loads(self.log.check_path.read_text())
                info = self.log.path.stat()
                self.assertEqual((check["ino"], check["size"], check["mtime_ns"]),
                                 (info.st_ino, info.st_size, info.st_mtime_ns))

    def test_one_byte_edit_early_in_a_large_log_blocks_appends(self):
        line = {"t": "msg", "id": 0, "at": "2026-11-26T17:00:00Z", "from": "pm", "to": ["operator"],
                "kind": "say", "text": "x" * 400}
        with self.log.path.open("ab") as f:
            for ident in range(2, 6002):
                f.write((json.dumps({**line, "id": ident}) + "\n").encode())
                f.write(b'{"t":"ok","id":%d}\n' % ident)
        self.log.add("pm", ["operator"], "proves the big log")   # a full validation, then a checkpoint
        self.assertGreater(self.log.path.stat().st_size, 2 * 1024 * 1024)
        info = self.log.path.stat()
        with open(self.log.path, "r+b") as f:
            first, second = self.log.path.read_bytes().splitlines(keepends=True)[:2]
            f.seek(len(first) + len(second) + 5)
            f.write(b"\xff")
        os.utime(self.log.path, ns=(info.st_atime_ns, info.st_mtime_ns + 1))
        before = self.log.path.read_bytes()
        with self.assertRaises(factory.LogDamage) as raised:
            self.log.add("pm", ["operator"], "refused")
        self.assertEqual(raised.exception.line, 3)
        self.assertEqual(self.log.path.read_bytes(), before)

    def test_a_stale_box_is_rebuilt_after_an_in_place_edit(self):
        """A matching checkpoint written after someone else's full validation proves nothing about an older view."""
        self.log.add("pm", ["alice", "other"], "x")
        a = self.box()
        self.assertTrue(self.log.out(a, 2, "alice", "sending", term="t1"))
        data = self.log.path.read_bytes()
        edited = data.replace(b'"to":"alice","o":"sending"', b'"to":"other","o":"sending"')
        self.assertEqual(len(edited), len(data))
        info = self.log.path.stat()
        with open(self.log.path, "r+b") as f:     # same inode, same size
            f.write(edited)
        os.utime(self.log.path, ns=(info.st_atime_ns, info.st_mtime_ns + 1000))
        factory.Log(self.state).add("pm", ["operator"], "b validates and publishes a checkpoint")
        rebuilt = self.log.out(a, 2, "alice", "delivered", term="t1", started=True, turn=1)
        self.assertFalse(rebuilt)                                  # rebuilt from the file: alice is queued
        box = self.box()
        self.assertEqual((box.outcome(2, "alice")["o"], box.outcome(2, "other")["o"]), ("queued", "sending"))

    def test_one_log_shared_by_threads(self):
        """The open state directory belongs to each operation, not to the shared Log."""
        self.log.add("pm", ["operator"], "second")
        results, entered = [], threading.Event()
        with self.log.locked(exclusive=True):
            reader = threading.Thread(target=lambda: (entered.set(), results.append(self.log.read())))
            reader.start()
            entered.wait(5)
            time.sleep(0.2)                    # the reader is now blocked on the shared lock
        reader.join(10)
        self.assertEqual(len(results[0][0]), 4)
        self.assertEqual(self.log.add("pm", ["operator"], "third")[0], 3)
        self.assertEqual(list(pathlib.Path.cwd().glob("log.jsonl")), [])

    # processes

    def child(self, *args):
        return subprocess.Popen([sys.executable, "-c", LOG_CHILD, str(SCRIPT), str(self.state), *args],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def test_concurrent_writers_get_distinct_ids(self):
        children = [self.child("adds", "25") for _ in range(8)]
        for child in children:
            child.communicate(timeout=120)
            self.assertEqual(child.returncode, 0)
        records, _ = self.log.read()
        msgs = [r["id"] for r in records if r["t"] == "msg"]
        self.assertEqual(msgs, list(range(1, 202)))
        for a, b in zip(records[::2], records[1::2]):
            self.assertEqual((a["t"], b["t"], a["id"]), ("msg", "ok", b["id"]))

    def killed(self, pause_after):
        child = self.child("pause", str(pause_after))
        self.assertEqual(child.stdout.readline(), b"paused\n")
        child.kill()
        child.wait(timeout=10)
        child.stdout.close()
        child.stdin.close()

    def test_writer_killed_between_msg_and_ok(self):
        self.killed(1)
        self.assertEqual(self.committed(), ([1], 1))
        self.assertEqual(factory.Log(self.state).add("pm", ["operator"], "after")[0], 3)

    def test_writer_killed_after_its_ok(self):
        self.killed(2)
        self.assertEqual(self.committed(), ([1, 2], 0))
        self.assertEqual(self.log.add("pm", ["operator"], "after")[0], 3)


class LogOutcomeTests(unittest.TestCase):
    """Outcomes, derived facts and message files (phase_3.md §§5-6, §8 step 3)."""

    def setUp(self):
        self.base = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.base / "team" / "core"
        self.log = factory.Log(self.state)

    def box(self):
        records, end = self.log.read()
        box = factory.Box(self.log.path)
        box.apply(records)
        box.offset = end
        return box

    def raw(self, *records):
        with self.log.path.open("ab") as f:
            for rec in records:
                f.write((json.dumps({"at": "2026-11-26T17:00:01Z", **rec}) + "\n").encode())

    # replacement (#243, qa1_b_replace_cancel.md §3.1-3.2)

    def test_replaces_shape_rejected(self):
        self.log.add("pm", ["operator"], "x")
        for bad in ([], [0], [-1], ["1"], [1.0], [True], "1", {"1": 1}, [{}], [[1]], [1, {}]):
            with self.subTest(replaces=bad), self.assertRaises(ValueError):
                self.log.add("pm", ["operator"], "y", replaces=bad)
        for ident, bad in ((2, [1, 1]), (3, [{}])):                # duplicates; an unhashable item
            self.setUp()
            self.log.add("pm", ["operator"], "x")
            self.raw({"t": "msg", "id": 2, "from": "pm", "to": ["operator"], "kind": "say", "text": "z",
                      "replaces": bad})
            with self.subTest(replaces=bad), self.assertRaises(factory.LogDamage) as raised:
                self.log.read_box()
            self.assertIn("replaces", raised.exception.reason)

    def test_repeated_number_stored_once(self):
        self.log.add("pm", ["operator"], "x")
        self.log.add("pm", ["operator"], "y", replaces=[1, 1, 1])
        self.assertEqual(self.box().msgs[2]["replaces"], [1])

    def test_replaces_unknown_or_later_number_ignored_on_replay(self):
        self.log.add("pm", ["operator"], "x")
        self.log.add("pm", ["operator"], "y", replaces=[7])        # not a message yet
        self.log.add("pm", ["operator"], "z", replaces=[2, 3])     # 3 is itself
        for text in ("four", "five", "six", "seven"):
            self.log.add("pm", ["operator"], text)                  # 7 now exists, after 2 named it
        box = self.box()                                            # replays without damage
        self.assertIsNone(box.replaced_by(7, "operator"))
        self.assertIsNone(box.replaced_by(3, "operator"))
        self.assertEqual(box.replaced_by(2, "operator"), 3)

    def test_replaced_by_only_for_shared_recipients(self):
        self.log.add("pm", ["operator", "lead-dev"], "a")
        self.log.add("pm", ["lead-dev", "reviewer"], "b", replaces=[1])
        box = self.box()
        self.assertEqual(box.replaced_by(1, "lead-dev"), 2)
        self.assertIsNone(box.replaced_by(1, "operator"))
        self.assertIsNone(box.replaced_by(2, "reviewer"))

    def test_newest_replacement_wins(self):
        self.log.add("pm", ["lead-dev"], "a")
        self.log.add("pm", ["lead-dev"], "b", replaces=[1])
        self.log.add("pm", ["lead-dev"], "c", replaces=[1, 2])
        box = self.box()
        self.assertEqual((box.replaced_by(1, "lead-dev"), box.replaced_by(2, "lead-dev")), (3, 3))

    def test_only_a_say_is_replaced_on_replay(self):
        self.log.add("operator", ["lead-dev"], "brief", kind="brief")
        self.log.add("factory", ["operator"], "note", kind="note", meta={"what": "quiet"})
        self.log.add("operator", ["lead-dev"], "x", replaces=[1])
        self.log.add("pm", ["operator"], "y", replaces=[2])
        box = self.box()
        self.assertIsNone(box.replaced_by(1, "lead-dev"))
        self.assertIsNone(box.replaced_by(2, "operator"))

    def test_claim_refused_for_replaced_copy(self):
        self.log.add("pm", ["lead-dev"], "a")
        stale = self.box()                                          # read before the replacement
        self.log.add("pm", ["lead-dev"], "b", replaces=[1])
        self.assertFalse(self.log.out(stale, 1, "lead-dev", "sending", term="t1"))
        self.assertEqual(self.box().outcome(1, "lead-dev"), {"o": "queued", "why": "waiting"})
        self.assertTrue(self.log.out(stale, 1, "lead-dev", "dropped", why="replaced by message 2"))
        self.assertTrue(self.log.out(stale, 2, "lead-dev", "sending", term="t1"))

    def test_claim_before_replace_stays_in_flight(self):
        self.log.add("pm", ["lead-dev"], "a")
        box = self.box()
        self.assertTrue(self.log.out(box, 1, "lead-dev", "sending", term="t1"))
        self.log.add("pm", ["lead-dev"], "b", replaces=[1])
        self.assertTrue(self.log.out(box, 1, "lead-dev", "delivered", term="t1", started=True, turn=1))
        self.assertEqual(self.box().outcome(1, "lead-dev")["o"], "delivered")
        # back to queued after a refusal: the copy is never claimed again
        self.log.add("pm", ["reviewer"], "c")
        self.assertTrue(self.log.out(box, 3, "reviewer", "sending", term="t2"))
        self.log.add("pm", ["reviewer"], "d", replaces=[3])
        self.assertTrue(self.log.out(box, 3, "reviewer", "queued", why="busy"))
        self.assertFalse(self.log.out(box, 3, "reviewer", "sending", term="t2"))

    def test_add_guard_runs_on_the_refreshed_log(self):
        self.log.add("pm", ["lead-dev"], "a")
        box = self.box()
        self.log.add("reviewer", ["lead-dev"], "appended after the caller's read")
        seen = []

        def check(fresh):
            seen.append(sorted(fresh.msgs))
            return "message 2 was sent by reviewer" if 2 in fresh.msgs else None

        before = self.log.path.read_bytes()
        with self.assertRaises(ValueError) as raised:
            self.log.add("pm", ["lead-dev"], "b", replaces=[2], guard=(box, check))
        self.assertEqual(str(raised.exception), "message 2 was sent by reviewer")
        self.assertEqual(seen, [[1, 2]])
        self.assertEqual(self.log.path.read_bytes(), before)        # a failing check writes nothing
        ident = self.log.add("pm", ["lead-dev"], "c", replaces=[1], guard=(box, lambda fresh: None))[0]
        self.assertEqual((ident, self.box().replaced_by(1, "lead-dev")), (3, 3))

    # transitions

    def test_stale_boxes_cannot_repeat_a_claim_or_finalize_twice(self):
        self.log.add("pm", ["operator"], "x")
        one, two = self.box(), self.box()
        self.assertTrue(self.log.out(one, 1, "operator", "sending", term="t1"))
        self.assertFalse(self.log.out(two, 1, "operator", "sending", term="t1"))   # refreshed: already claimed
        self.assertEqual(two.outcome(1, "operator")["o"], "sending")
        self.assertTrue(self.log.out(two, 1, "operator", "delivered", term="t1", started=True, turn=2))
        self.assertFalse(self.log.out(one, 1, "operator", "unconfirmed", why="keeper restarted during the send"))
        self.assertEqual(self.box().outcome(1, "operator")["o"], "delivered")

    def test_transition_table(self):
        cases = (
            (("queued", {"why": "blocked"}), ("queued", {"why": "gone"}), True),
            (("queued", {"why": "blocked"}), ("queued", {"why": "blocked"}), False),
            (("sending", {"term": "t1"}), ("queued", {"why": "blocked"}), True),
            (("sending", {"term": "t1"}), ("dropped", {"why": "stopped by down"}), True),
            (("queued", {"why": "gone"}), ("dropped", {"why": "stopped by down"}), True),
            (("queued", {"why": "gone"}), ("delivered", {"term": "t1", "started": None, "turn": 0}), False),
            (("queued", {"why": "gone"}), ("unconfirmed", {"why": "lost"}), False),
            (("sending", {"term": "t1"}), ("sending", {"term": "t1"}), False),
        )
        for first, then, written in cases:
            with self.subTest(first=first, then=then):
                self.setUp()
                self.log.add("pm", ["operator"], "x")
                box = self.box()
                self.assertTrue(self.log.out(box, 1, "operator", first[0], **first[1]))
                self.assertEqual(self.log.out(box, 1, "operator", then[0], **then[1]), written)
        self.setUp()
        self.log.add("pm", ["operator"], "x")
        box = self.box()
        self.log.out(box, 1, "operator", "dropped", why="stopped by down")
        for o, extra in (("queued", {"why": "gone"}), ("sending", {"term": "t1"}), ("dropped", {"why": "again"})):
            with self.subTest(after="dropped", o=o):
                self.assertFalse(self.log.out(box, 1, "operator", o, **extra))

    def test_invalid_outcome_calls_raise(self):
        self.log.add("pm", ["operator"], "x")
        box = self.box()
        for args, kwargs in (((9, "operator", "sending"), {}), ((1, "reviewer", "sending"), {}),
                             ((1, "operator", "lost"), {}), ((1, "operator", "sending"), {"why": "x"}),
                             ((1, "operator", "queued"), {"why": "lost"}), ((1, "operator", "queued"), {}),
                             ((1, "operator", "dropped"), {"why": " "}),
                             ((1, "operator", "delivered"), {"started": 1})):
            with self.subTest(args=args, kwargs=kwargs), self.assertRaises(ValueError):
                self.log.out(box, *args, **kwargs)
        partial = factory.Box.for_message(self.log.path, 1, ["operator"], box.offset)
        with self.assertRaisesRegex(ValueError, "partial"):
            self.log.out(partial, 1, "operator", "sending")

    def test_drop_queued_drops_only_queued_pairs_of_those_names(self):
        self.log.add("pm", ["a", "b"], "one")
        self.log.add("pm", ["a"], "two")
        box = self.box()
        self.log.out(box, 1, "a", "sending", term="t1")
        stale = self.box()
        self.log.out(box, 2, "a", "sending", term="t1")            # after the stale box was built
        self.assertEqual(self.log.drop_queued(stale, {"a"}), [])    # both of @a's pairs are sending now
        self.assertEqual(len(self.log.drop_queued(stale, {"a", "b"})), 1)
        self.assertEqual(self.log.drop_queued(stale, {"a", "b"}), [])
        fresh = self.box()
        self.assertEqual([fresh.outcome(1, "a")["o"], fresh.outcome(1, "b")["o"], fresh.outcome(2, "a")["o"]],
                         ["sending", "dropped", "sending"])

    def test_text_is_dropped_when_final_but_references_still_hold(self):
        self.log.add("pm", ["operator", "reviewer"], "text")
        box = self.box()
        for to in ("operator", "reviewer"):
            self.log.out(box, 1, to, "dropped", why="stopped by down")
        self.assertNotIn("text", box.msgs[1])
        self.assertEqual(box.msgs[1]["to"], ["operator", "reviewer"])
        self.assertFalse(self.log.out(box, 1, "operator", "sending", term="t1"))
        with self.assertRaises(ValueError):
            self.log.out(box, 1, "pm", "sending")
        self.assertEqual(self.log.read()[0][0]["text"], "text")    # the raw records keep it

    # replay of what is on disk

    def test_forbidden_recorded_transitions_are_damage(self):
        sending = {"t": "out", "id": 1, "to": "operator", "o": "sending", "term": "t1"}
        delivered = {"t": "out", "id": 1, "to": "operator", "o": "delivered", "term": "t1", "started": True, "turn": 1}
        cases = (
            ([delivered], 3), ([{"t": "out", "id": 1, "to": "operator", "o": "unconfirmed", "why": "x"}], 3),
            ([sending, sending], 4), ([sending, delivered, delivered], 5),
            ([sending, delivered, {"t": "out", "id": 1, "to": "operator", "o": "queued", "why": "gone"}], 5),
        )
        for history, line in cases:
            with self.subTest(history=history):
                self.setUp()
                self.log.add("pm", ["operator"], "x")
                self.raw(*history)
                before = self.log.path.read_bytes()
                with self.assertRaises(factory.LogDamage) as raised:
                    self.log.read()
                self.assertEqual(raised.exception.line, line)
                with self.assertRaises(factory.LogDamage):
                    self.log.add("pm", ["operator"], "y")
                self.assertEqual(self.log.path.read_bytes(), before)

    def test_a_repeated_queued_reason_replays_as_a_no_op(self):
        self.log.add("pm", ["operator"], "x")
        self.raw({"t": "out", "id": 1, "to": "operator", "o": "queued", "why": "waiting"},
                 {"t": "out", "id": 1, "to": "operator", "o": "queued", "why": "blocked"},
                 {"t": "out", "id": 1, "to": "operator", "o": "queued", "why": "blocked"})
        self.assertEqual(self.box().outcome(1, "operator")["why"], "blocked")

    def test_partial_box_follows_one_message(self):
        _, offset, _ = self.log.add("pm", ["operator", "reviewer"], "x")
        self.log.add("pm", ["operator"], "other")
        full = self.box()
        self.log.out(full, 2, "operator", "sending", term="t1")
        self.log.out(full, 1, "reviewer", "sending", term="t2")
        partial = factory.Box.for_message(self.log.path, 1, ["operator", "reviewer"], offset)
        records, end = self.log.read(offset)
        partial.apply(records)
        self.assertEqual([partial.outcome(1, r)["o"] for r in ("operator", "reviewer")], ["queued", "sending"])
        self.assertEqual(sorted(partial.msgs), [1])
        wrong = factory.Box.for_message(self.log.path, 1, ["operator"], offset)
        with self.assertRaisesRegex(factory.LogDamage, "non-recipient"):
            wrong.apply(records)

    # derived facts

    def test_last_to_and_last_from(self):
        self.log.add("pm", ["lead-dev"], "one")
        self.log.add("operator", ["lead-dev"], "two")
        self.log.add("operator", ["lead-dev"], "three")
        box = self.box()
        for ident in (1, 2):
            self.log.out(box, ident, "lead-dev", "sending", term="t1")
            self.log.out(box, ident, "lead-dev", "delivered", term="t1", started=True, turn=1)
        self.assertEqual(box.last_to("lead-dev")["id"], 2)            # 3 is not delivered
        self.assertEqual(box.last_to("lead-dev", sender="pm")["id"], 1)
        self.assertIsNone(box.last_to("reviewer"))
        self.assertEqual(box.last_from("operator")["id"], 3)
        self.raw({"t": "msg", "id": 4, "from": "operator", "to": ["lead-dev"], "kind": "say", "text": "uncommitted"})
        self.assertEqual(self.box().last_from("operator")["id"], 3)

    def test_briefed_counts_delivered_briefs_only(self):
        for to in ("a", "b", "c"):
            self.log.add("operator", [to], "brief", kind="brief")
        self.log.add("operator", ["d"], "not a brief")
        box = self.box()
        receipt = {"started": True, "turn": 1}
        for ident, to, term, final in ((1, "a", "t1", ("delivered", receipt)),
                                       (2, "b", "t2", ("unconfirmed", {"why": "x"})),
                                       (3, "c", "t3", ("dropped", {"why": "stopped by down"})),
                                       (4, "d", "t4", ("delivered", receipt))):
            self.log.out(box, ident, to, "sending", term=term)
            self.log.out(box, ident, to, final[0], term=term, **final[1])
        self.assertEqual(box.briefed(), {"t1"})

    def test_member_and_team_notes(self):
        def note(meta):
            return self.log.add("factory", ["operator"], "note", kind="note", meta=meta)[0]
        note({"what": "blocked:permission", "about": "a", "term": "t1", "since": 10})
        note({"what": "error", "about": "a", "term": "t1", "since": 20})
        note({"what": "exit", "about": "b", "term": "t2"})
        quiet_old = note({"what": "quiet", "turns": {"a": 1}})
        quiet_new = note({"what": "quiet", "turns": {"a": 2}})
        ready = note({"what": "ready", "digest": "abc"})
        box = self.box()
        self.assertEqual(box.last_note("t1")["what"], "error")
        self.assertEqual(box.last_note("t2"), {"what": "exit", "about": "b", "term": "t2"})
        note({"what": "exit", "about": ["b", "c"], "terms": ["t2", "t3"]})                # #275: one for several
        self.assertEqual(self.box().last_note("t3")["about"], ["b", "c"])
        self.assertIsNone(box.last_note("t9"))
        self.assertEqual(box.quiet_note()["id"], quiet_new)
        self.log.out(box, quiet_new, "operator", "dropped", why="work resumed")
        self.assertEqual(box.quiet_note()["id"], quiet_old)
        self.assertEqual(box.ready_note()["id"], ready)
        self.log.out(box, ready, "operator", "dropped", why="operator could not take it")
        self.assertIsNone(box.ready_note())

    # message files

    def message_file(self, sender, name="op-done-1.md", text="hello"):
        directory = self.state / "messages" / sender
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = directory / name
        path.write_text(text)
        return path

    def deliver(self, box, ident, *recipients):
        for to in recipients:
            self.log.out(box, ident, to, "sending", term="t1")
            self.log.out(box, ident, to, "delivered", term="t1", started=True, turn=1)

    def test_managed_file_rules(self):
        self.log.add("pm", ["operator"], "seed")
        good = self.message_file("lead-dev")
        self.assertTrue(factory.managed_file(self.state, "lead-dev", good))
        outside = self.base / "op-done-1.md"
        outside.write_text("x")
        bad_name = self.message_file("lead-dev", "notes.final.md")
        for path, sender in ((outside, "lead-dev"), (good, "reviewer"), (bad_name, "lead-dev"),
                             (self.state / "messages" / "lead-dev" / ".." / "lead-dev" / good.name, "lead-dev"),
                             (pathlib.Path("messages/lead-dev") / good.name, "lead-dev"),
                             (self.state / "messages" / "lead-dev" / "missing-1.md", "lead-dev")):
            with self.subTest(path=path, sender=sender):
                self.assertFalse(factory.managed_file(self.state, sender, path))
        link = self.state / "messages" / "linked"
        link.symlink_to(self.state / "messages" / "lead-dev")
        self.assertFalse(factory.managed_file(self.state, "linked", link / good.name))

    def test_file_removed_only_when_every_recipient_has_it(self):
        path = self.message_file("lead-dev")
        self.log.add("lead-dev", ["operator", "reviewer"], "x", file=str(path))
        box = self.box()
        self.deliver(box, 1, "operator")
        self.assertIsNone(self.log.remove_delivered_file(box, 1))
        self.assertTrue(path.exists())
        self.deliver(box, 1, "reviewer")
        self.assertIsNone(self.log.remove_delivered_file(box, 1))
        self.assertFalse(path.exists())
        self.assertIsNone(self.log.remove_delivered_file(box, 1))   # already gone: no warning

    def test_unconfirmed_or_dropped_keeps_the_file(self):
        path = self.message_file("lead-dev")
        self.log.add("lead-dev", ["operator", "reviewer"], "x", file=str(path))
        box = self.box()
        self.deliver(box, 1, "operator")
        self.log.out(box, 1, "reviewer", "dropped", why="stopped by down")
        self.assertIsNone(self.log.remove_delivered_file(box, 1))
        self.assertTrue(path.exists())

    def test_a_newer_use_of_the_path_decides(self):
        path = self.message_file("lead-dev")
        self.log.add("lead-dev", ["operator"], "old", file=str(path))
        self.log.add("lead-dev", ["operator"], "new", file=str(path))
        box = self.box()
        self.deliver(box, 1, "operator")
        self.log.remove_delivered_file(box, 1)
        self.assertTrue(path.exists())
        self.deliver(box, 2, "operator")
        self.log.remove_delivered_file(box, 2)
        self.assertFalse(path.exists())

    def test_external_or_symlinked_paths_are_never_removed(self):
        outside = self.base / "op-done-1.md"
        outside.write_text("mine")
        self.log.add("lead-dev", ["operator"], "x", file=str(outside))
        real = self.base / "elsewhere"
        real.mkdir()
        (real / "op-done-2.md").write_text("theirs")
        (self.state / "messages").mkdir(mode=0o700)
        (self.state / "messages" / "pm").symlink_to(real)
        self.log.add("pm", ["operator"], "y", file=str(self.state / "messages" / "pm" / "op-done-2.md"))
        box = self.box()
        self.deliver(box, 1, "operator")
        self.deliver(box, 2, "operator")
        self.assertIsNone(self.log.remove_delivered_file(box, 1))
        self.assertIsNone(self.log.remove_delivered_file(box, 2))
        self.assertEqual(((self.base / "op-done-1.md").read_text(), (real / "op-done-2.md").read_text()),
                         ("mine", "theirs"))

    def test_unlink_failure_is_a_warning(self):
        path = self.message_file("lead-dev")
        self.log.add("lead-dev", ["operator"], "x", file=str(path))
        box = self.box()
        self.deliver(box, 1, "operator")
        with patch.object(factory.os, "unlink", side_effect=PermissionError(13, "Permission denied")):
            warning = self.log.remove_delivered_file(box, 1)
        self.assertIn(str(path), warning)
        self.assertEqual(box.outcome(1, "operator")["o"], "delivered")

    def test_spellings_of_one_path_are_one_file(self):
        """"." and repeated slashes name the same file everywhere; ".." never names a managed one."""
        path = self.message_file("dev", "text.md")
        dotted = str(self.state / "messages" / "dev") + "/./text.md"
        doubled = str(self.state / "messages" / "dev") + "//text.md"
        rooted = "/" + str(path)                                  # "//tmp/...": the same file on POSIX hosts
        for spelling in (dotted, doubled, rooted):
            self.assertTrue(factory.managed_file(self.state, "dev", spelling))
        self.assertEqual(factory.lexical_path(rooted), str(path))
        self.assertEqual(factory.Log("/" + str(self.state)).state, self.state)
        self.assertFalse(factory.managed_file(self.state, "dev",
                                              str(self.state / "messages" / "x" / ".." / "dev" / "text.md")))
        self.log.add("dev", ["operator"], "old", file=str(path))
        self.log.add("dev", ["operator"], "new", file=rooted)     # pending, under another spelling
        box = self.box()
        self.deliver(box, 1, "operator")
        self.assertIsNone(self.log.remove_delivered_file(box, 1))
        self.assertTrue(path.exists())                            # the newer pending use protects it
        rows, _ = self.log.leftovers()                            # and the cold-start sweep agrees
        self.assertEqual([(pathlib.Path(r["path"]).name, r["id"]) for r in rows], [("text.md", 2)])
        self.assertTrue(path.exists())
        self.deliver(box, 2, "operator")
        self.log.remove_delivered_file(box, 2)
        self.assertFalse(path.exists())

    def test_a_relative_state_path_still_matches_absolute_records(self):
        path = self.message_file("dev", "text.md")
        relative = factory.Log(os.path.relpath(self.state))
        relative.add("dev", ["operator"], "x", file=str(path))
        box = self.box()
        self.deliver(box, 1, "operator")
        self.assertIsNone(relative.remove_delivered_file(box, 1))
        self.assertFalse(path.exists())

    def test_partial_boxes_never_widen(self):
        _, offset, _ = self.log.add("pm", ["a"], "one")
        self.log.add("pm", ["a"], "two")
        partial = factory.Box.for_message(self.log.path, 1, ["a"], offset)
        for attempt in (lambda: self.log.drop_queued(partial, {"a"}),
                        lambda: self.log.remove_delivered_file(partial, 1),
                        lambda: self.log.out(partial, 1, "a", "sending")):
            with self.subTest(attempt=attempt), self.assertRaisesRegex(ValueError, "partial"):
                attempt()
        self.assertEqual((sorted(partial.msgs), partial._only), ([1], 1))
        self.assertEqual([m["id"] for m, _ in self.box().pending()], [1, 2])
        with self.assertRaisesRegex(ValueError, "reason"):
            self.log.drop_queued(self.box(), {"a"}, why=" ")

    def test_drop_queued_failing_partway_keeps_earlier_drops(self):
        for n in range(3):
            self.log.add("pm", ["a"], str(n))
        box = self.box()
        real, calls = factory.Log._append, []

        def second_fails(log, line):
            calls.append(line)
            if len(calls) == 2:
                raise factory.NotStored(False, "disk full")
            return real(log, line)
        with patch.object(factory.Log, "_append", second_fails), self.assertRaises(factory.NotStored):
            self.log.drop_queued(box, {"a"})
        fresh = self.box()
        self.assertEqual([fresh.outcome(i, "a")["o"] for i in (1, 2, 3)], ["dropped", "queued", "queued"])
        self.assertEqual(len(self.log.drop_queued(self.box(), {"a"})), 2)

    def test_leftovers_skip_vanished_entries_and_warn_on_failures(self):
        stay = self.message_file("dev", "stay-1.md")
        gone = self.message_file("dev", "gone-2.md")
        done = self.message_file("dev", "done-3.md")
        self.log.add("dev", ["operator"], "done", file=str(done))
        self.deliver(self.box(), 1, "operator")
        real_scandir, real_unlink = factory.os.scandir, factory.os.unlink

        def vanishing(fd):
            with real_scandir(fd) as it:
                listing = list(it)
            if any(e.name == "gone-2.md" for e in listing) and gone.exists():
                real_unlink(gone)                              # disappears between the listing and its stat
            return contextlib.nullcontext(listing)
        with patch.object(factory.os, "scandir", vanishing), \
                patch.object(factory.os, "unlink", side_effect=PermissionError(13, "Permission denied")):
            rows, warnings = self.log.leftovers()
        self.assertEqual([pathlib.Path(r["path"]).name for r in rows], ["stay-1.md"])
        self.assertEqual(len(warnings), 1)
        self.assertIn("done-3.md", warnings[0])
        self.assertTrue(stay.exists() and done.exists())

    def test_leftovers(self):
        delivered = self.message_file("lead-dev", "a-1.md")
        pending = self.message_file("lead-dev", "b-2.md")
        never = self.message_file("pm", "c-3.md")
        final = self.message_file("lead-dev", "d-5.md")
        self.message_file("pm", "odd.name.md")
        (self.state / "messages" / "pm" / "link-4.md").symlink_to(never)
        self.log.add("lead-dev", ["operator"], "a", file=str(delivered))
        self.log.add("lead-dev", ["operator", "reviewer"], "b", file=str(pending))
        self.log.add("lead-dev", ["operator", "reviewer"], "d", file=str(final))
        box = self.box()
        self.deliver(box, 1, "operator")
        self.deliver(box, 2, "operator")
        self.log.out(box, 2, "reviewer", "queued", why="blocked")
        self.deliver(box, 3, "operator")
        self.log.out(box, 3, "reviewer", "dropped", why="stopped by down")     # final: removed too (#276)
        now = time.time() + 180
        rows, warnings = self.log.leftovers(now=now)
        self.assertEqual(warnings, [])
        self.assertFalse(delivered.exists() or final.exists())
        self.assertEqual([(r["sender"], pathlib.Path(r["path"]).name, r["id"]) for r in rows],
                         [("lead-dev", "b-2.md", 2), ("pm", "c-3.md", None), ("pm", "odd.name.md", None)])
        self.assertEqual(rows[0]["outcomes"], {"operator": "delivered", "reviewer": "queued (blocked)"})
        lines = factory.format_leftovers(rows)
        self.assertRegex(lines[0], r"^leftover message file for @lead-dev \(3 min old\): .*b-2\.md: message 2: "
                                   r"@operator delivered, @reviewer queued \(blocked\)$")
        self.assertTrue(lines[1].endswith("c-3.md: never stored"))
        self.assertEqual(lines[-1], "Check before resending or discarding.")
        self.assertEqual(factory.format_leftovers([]), [])


class InboxReaderTests(unittest.TestCase):
    """inbox_rows, the Phase 3 offline reader (phase_3.md §7, §8 step 4). The CLI comes with say in Phase 4."""

    def setUp(self):
        self.base = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log = factory.Log(self.base / "team" / "core")

    def box(self):
        records, end = self.log.read()
        box = factory.Box(self.log.path)
        box.apply(records)
        box.offset = end
        return box

    def test_default_ten_oldest_first(self):
        for n in range(1, 13):
            self.log.add("pm", ["operator"], f"m{n}")
        rows = factory.inbox_rows(self.log, "operator")
        self.assertEqual([m["text"] for m, _ in rows], [f"m{n}" for n in range(3, 13)])
        self.assertEqual([m["text"] for m, _ in factory.inbox_rows(self.log, "operator", 2)], ["m11", "m12"])

    def test_no_cap_at_a_hundred(self):
        for n in range(120):
            self.log.add("pm", ["operator"], str(n))
        self.assertEqual(len(factory.inbox_rows(self.log, "operator", 105)), 105)
        self.assertEqual(len(factory.inbox_rows(self.log, "operator", 500)), 120)

    def test_each_recipient_sees_its_own_outcome(self):
        self.log.add("pm", ["operator", "reviewer"], "both")
        self.log.add("pm", ["reviewer"], "reviewer only")
        box = self.box()
        self.log.out(box, 1, "operator", "queued", why="blocked")
        self.log.out(box, 1, "reviewer", "sending", term="t2")
        self.log.out(box, 1, "reviewer", "delivered", term="t2", started=True, turn=1)
        self.assertEqual([(m["id"], o["o"], o.get("why")) for m, o in factory.inbox_rows(self.log, "operator")],
                         [(1, "queued", "blocked")])
        self.assertEqual([(m["id"], o["o"]) for m, o in factory.inbox_rows(self.log, "reviewer")],
                         [(1, "delivered"), (2, "queued")])
        self.assertEqual(factory.inbox_rows(self.log, "pm"), [])     # the sender is not a recipient

    def test_original_text_survives_final_outcomes(self):
        text = "first line\nsecond line\n"
        self.log.add("pm", ["operator"], text)
        box = self.box()
        self.log.out(box, 1, "operator", "dropped", why="stopped by down")
        self.assertNotIn("text", box.msgs[1])
        (msg, outcome), = factory.inbox_rows(self.log, "operator")
        self.assertEqual((msg["text"], outcome["o"]), (text, "dropped"))

    def test_uncommitted_messages_are_hidden(self):
        self.log.add("pm", ["operator"], "committed")
        with self.log.path.open("ab") as f:
            f.write(b'{"t":"msg","id":2,"at":"2026-11-26T17:00:00Z","from":"pm","to":["operator"],"kind":"say",'
                    b'"text":"never committed"}\n')
        self.assertEqual([m["id"] for m, _ in factory.inbox_rows(self.log, "operator")], [1])

    def test_empty_store_and_no_match(self):
        self.assertEqual(factory.inbox_rows(self.log, "operator"), [])
        self.assertFalse(self.log.state.exists())
        self.log.add("pm", ["reviewer"], "x")
        self.assertEqual(factory.inbox_rows(self.log, "operator"), [])

    def test_damage_anywhere_raises_before_any_row(self):
        self.log.add("pm", ["operator"], "fine")
        with self.log.path.open("ab") as f:
            f.write(b"garbage\n")
        with self.assertRaises(factory.LogDamage):
            factory.inbox_rows(self.log, "operator")

    def test_invalid_arguments(self):
        for name, count in (("operator", 0), ("operator", -1), ("operator", True), ("operator", 1.0), ("", 10),
                            (None, 10)):
            with self.subTest(name=name, count=count), self.assertRaises(ValueError):
                factory.inbox_rows(self.log, name, count)

    def test_reading_changes_nothing_and_needs_no_hc(self):
        self.log.add("pm", ["operator"], "x")
        os.chmod(self.log.path, 0o640)
        before = {p.name: (p.read_bytes(), p.stat().st_mode, p.stat().st_mtime_ns) for p in self.log.state.iterdir()}
        with patch.object(factory.Hc, "call", side_effect=AssertionError("hc")):
            self.assertEqual(len(factory.inbox_rows(self.log, "operator")), 1)
        after = {p.name: (p.read_bytes(), p.stat().st_mode, p.stat().st_mtime_ns) for p in self.log.state.iterdir()}
        self.assertEqual(after, before)


class CodexTrustTests(unittest.TestCase):
    def setUp(self):
        env = self.enterContext(Env(git=True))
        self.repo, self.home, self.system = env.repo, env.root / "codex home", env.root / "system"
        self.home.mkdir()
        self.system.mkdir()
        self.enterContext(patch.dict(os.environ, CODEX_HOME=str(self.home)))
        self.enterContext(patch.object(factory, "CODEX_SYSTEM_DIR", self.system))
        self.configs = [self.home / "config.toml", self.system / "config.toml"]
        self.worktree = env.root / 'linked. tree "\\雪🌲'
        subprocess.run([GIT, "-C", str(self.repo), "worktree", "add", "-qb", "member", str(self.worktree)],
                       check=True, capture_output=True)
        self.member = dict(name="lead-dev", role="lead-dev", harness="codex", model="gpt-6.2-astra", thinking="high",
                           dir=str(self.worktree), state_dir=env.root, permissions="full", args=[])

    def launch(self, args=()):
        return factory.launch_argv(dict(self.member, args=list(args)), self.home / "prompt.md")

    def check_generated(self):
        argv, env = self.launch()
        self.assertEqual(env, {"CODEX_HOME": str(self.home)})
        self.assertEqual(argv[argv.index("-C") + 1], str(self.worktree))
        at, = [i for i, value in enumerate(argv) if value.startswith("projects=")]
        self.assertEqual(argv[at - 1], "-c")
        self.assertEqual(tomllib.loads(argv[at]), {"projects": {str(self.worktree): {"trust_level": "trusted"}}})

    def check_suppressed(self, args=()):
        argv, _ = self.launch(args)
        self.assertFalse(any(value.startswith("projects=") for value in argv[:len(argv) - len(args)]))
        if args:
            self.assertEqual(argv[-len(args):], list(args))

    def test_absent_configs_allow_one_correctly_quoted_cwd_key(self):
        self.check_generated()
        self.assertTrue(all(not path.exists() for path in self.configs))

    def test_unrelated_distrust_and_profile_declarations_do_not_block_generation(self):
        for path in self.configs:
            original = '[projects."/unrelated"]\ntrust_level="untrusted"\n[profiles.example]\nmodel="unused"\n'
            path.write_text(original)
            self.check_generated()
            self.assertEqual(path.read_text(), original)

    def test_local_distrust_wins_for_the_cwd_linked_root_and_ancestor(self):
        cwd = self.worktree / "sub"
        cwd.mkdir(exist_ok=True)
        self.member["dir"] = str(cwd)
        for path in self.configs:
            for folder in (cwd, self.worktree, self.repo, self.repo.parent):
                with self.subTest(config=path, folder=folder):
                    original = f'[projects.{json.dumps(str(folder), ensure_ascii=False)}]\ntrust_level="untrusted"\n'
                    path.write_text(original)
                    self.check_suppressed()
                    self.assertEqual(path.read_text(), original)
            path.unlink()

    def test_each_local_config_must_be_readable_and_unambiguous_when_present(self):
        for path in self.configs:
            with self.subTest(config=path, failure="dangling link"):
                path.symlink_to(path.parent / "missing")
                self.check_suppressed()
                path.unlink()
            for content in ("projects = {", "projects = 1",
                            f'[projects]\n{json.dumps(str(self.worktree), ensure_ascii=False)} = true',
                            'profile = "selected"'):
                with self.subTest(config=path, content=content):
                    path.write_text(content)
                    self.check_suppressed()
            path.write_text("")
            real_open = pathlib.Path.open
            for number in (errno.EACCES, errno.EIO):
                with self.subTest(config=path, errno=number):
                    def open_config(candidate, *args, **kwargs):
                        if candidate == path:
                            raise OSError(number, os.strerror(number))
                        return real_open(candidate, *args, **kwargs)
                    with patch.object(pathlib.Path, "open", open_config):
                        self.check_suppressed()
            path.unlink()

    def test_managed_file_presence_or_uncertainty_suppresses_without_reading_it(self):
        managed = self.system / "managed_config.toml"
        managed.symlink_to(self.system / "missing")
        with patch.object(pathlib.Path, "open", side_effect=AssertionError("no config should be opened")):
            self.check_suppressed()
        managed.unlink()
        stat = pathlib.Path.lstat

        def lstat(path, *args, **kwargs):
            if path == managed:
                raise PermissionError(errno.EACCES, "denied")
            return stat(path, *args, **kwargs)

        with patch.object(pathlib.Path, "lstat", lstat):
            self.check_suppressed()

    def test_owner_projects_profile_and_directory_arguments_take_precedence(self):
        for args in (["-c", "projects={}"], ["--config", 'projects."/path".trust_level="untrusted"'],
                     ["--config=projects={}"], ["-cprojects={}"], ["-c", "'projects'={}"],
                     ["--profile", "mine"], ["-pmine"], ["-c", 'profile="mine"'],
                     ["--cd=/chosen"], ["-C", "/chosen"], ["--worktree"], ["--remote", "chosen"]):
            with self.subTest(args=args):
                self.check_suppressed(args)
        argv, _ = self.launch(["-c", "features.shell_tool=true"])
        self.assertTrue(any(value.startswith("projects=") for value in argv))
        self.assertEqual(argv[-2:], ["-c", "features.shell_tool=true"])


class SessionTests(unittest.TestCase):
    """sessions.jsonl and session_plan (launch_layout.md §3)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = pathlib.Path(self.tmp.name) / "factory-skill" / "team" / "core"
        self.cfg = types.SimpleNamespace(members={
            "claude-dev": {"harness": "claude", "model": "claude-opus-5-5"},
            "codex-dev": {"harness": "codex", "model": "gpt-6.2-sol"},
            "pi-dev": {"harness": "pi", "model": "openai/gpt-6-astra"},
            "agy-dev": {"harness": "agy"}})

    def m(self, name, **over):
        return {"name": name, **self.cfg.members[name], **over}

    def lines(self):
        return [json.loads(line) for line in (self.state / factory.SESSIONS).read_bytes().splitlines()]

    def record(self, member, term, value, var=None):
        var = var or factory.TABLE[self.cfg.members[member]["harness"]]["session_env"]
        return factory.record_session(self.cfg, self.state, member, term, {var: value})

    def test_a_follow_harness_records_each_new_value_and_terminal_once(self):
        with patch.dict(factory.TABLE["claude"], session_follow=True):
            for term, value in (("t1", "aaa"), ("t1", "aaa"), ("t1", "bbb"), ("t2", "bbb")):
                self.assertIsNone(self.record("claude-dev", term, value))
        self.assertEqual([(e["term"], e["value"], e["how"]) for e in self.lines()],
                         [("t1", "aaa", "env"), ("t1", "bbb", "env"), ("t2", "bbb", "env")])
        newest, skipped = factory.saved_sessions(self.state)
        self.assertEqual((newest["claude-dev"]["value"], skipped), ("bbb", 0))
        self.assertEqual(stat.S_IMODE(os.stat(self.state / factory.SESSIONS).st_mode), 0o600)

    def test_claude_code_resumes_the_conversation_it_switched_to(self):
        """claude-m6-14ed74a: after a followed /clear, up resumed the launch ID. With session_follow on in the
        shipped table, a say from the switched conversation records its ID and the next up resumes it; the run's
        post-switch say was the driver's compound line, which a sandbox does not exempt."""
        self.assertTrue(factory.TABLE["claude"]["session_follow"])
        m = self.m("claude-dev")
        factory.launch_entry(self.state, m, "t1", "new", None)                   # a fresh launch
        launch, switched = str(uuid.uuid4()), str(uuid.uuid4())
        self.record("claude-dev", "t1", launch)                                   # its ready line
        self.record("claude-dev", "t1", switched)                                 # a say after /clear
        entry = factory.saved_sessions(self.state)[0]["claude-dev"]
        self.assertEqual((entry["how"], entry["value"]), ("env", switched))
        self.assertEqual(factory.session_plan(m, self.state, entry, fresh=False)["args"], ["--resume", switched])

    def test_without_follow_the_first_capture_of_a_launch_wins_in_either_order(self):
        self.assertFalse(factory.TABLE["codex"].get("session_follow", True))
        m = self.m("codex-dev")
        factory.launch_entry(self.state, m, "t1", "new", None)       # up's fallback first
        self.record("codex-dev", "t1", "thread-a")                   # then the ready line: replaces it
        self.record("codex-dev", "t1", "thread-b")                   # a sub-agent's later value: ignored
        self.assertEqual(factory.saved_sessions(self.state)[0]["codex-dev"]["value"], "thread-a")
        self.record("codex-dev", "t2", "thread-c")                   # the ready line first this time
        factory.launch_entry(self.state, m, "t2", "new", None)       # up's fallback never replaces it
        self.assertEqual([(e["term"], e["how"], e["value"]) for e in self.lines()],
                         [("t1", "new", None), ("t1", "env", "thread-a"), ("t2", "env", "thread-c")])

    def test_a_say_keeps_the_model_its_launch_resolved(self):
        """Phase 8 on a real pi member: up resolved openai/gpt-6-astra to openrouter/openai/gpt-6-astra, the say's
        entry wrote the formation's model, and the next up's provider check started it fresh. Two down/up cycles,
        each resumed by ID with no launch entry for the new terminal (@lead-dev), keep resuming."""
        resolved = self.m("pi-dev", model="openrouter/openai/gpt-6-astra")

        def say(term, value, model=resolved["model"]):
            return factory.record_session(self.cfg, self.state, "pi-dev", term, {"PI_SESSION_ID": value}, model=model)
        with patch.dict(factory.TABLE["pi"], resume_model="provider"):
            factory.launch_entry(self.state, resolved, "t3", "new", None)      # a fresh launch
            say("t3", "pi-1")
            for term in ("t4", "t5"):                                           # resumed by ID: no entry for term
                entry = factory.saved_sessions(self.state)[0]["pi-dev"]
                self.assertTrue(factory.compatible(entry, resolved))
                self.assertTrue(factory.session_plan(resolved, self.state, entry, fresh=False)["resume"])
                say(term, "pi-1")
            self.assertEqual({e["model"] for e in self.lines()}, {"openrouter/openai/gpt-6-astra"})
            factory.launch_entry(self.state, resolved, "t6", "new", None)
            say("t6", "pi-2", model=None)                                       # no label: its launch's entry
            self.assertEqual(self.lines()[-1]["model"], "openrouter/openai/gpt-6-astra")
            say("t9", "pi-3", model=None)                                       # neither: the formation's
            self.assertEqual(self.lines()[-1]["model"], "openai/gpt-6-astra")

    def test_a_fresh_launch_ends_the_previous_conversation(self):
        m = self.m("codex-dev")
        self.record("codex-dev", "t1", "thread-a")
        factory.launch_entry(self.state, m, "t2", "new", None)       # up --fresh, brief delivered, no say yet
        entry = factory.saved_sessions(self.state)[0]["codex-dev"]
        sess = factory.session_plan(m, self.state, entry, fresh=False)
        self.assertEqual((sess["args"], sess["resume"]), ([], False))
        self.assertIn("starts in a new conversation: none was recorded", sess["notice"])

    def test_launch_entry_never_replaces_a_current_session_with_new(self):
        m = self.m("pi-dev")
        for i, (how, value) in enumerate((("id", "abc"), ("dir", "/private/folder"), ("env", "xyz"))):
            with self.subTest(how=how):
                term = f"t{i}"
                factory.launch_entry(self.state, m, term, how, value)
                before = self.lines()
                factory.launch_entry(self.state, m, term, "new", None)
                self.assertEqual(self.lines(), before)
        m = self.m("codex-dev")
        start = threading.Barrier(2)

        def write(how, value):
            start.wait(timeout=5)
            factory.launch_entry(self.state, m, "race", how, value)

        with concurrent.futures.ThreadPoolExecutor(2) as workers:
            calls = [workers.submit(write, how, value) for how, value in (("new", None), ("id", "latest"))]
            for call in calls:
                call.result(timeout=5)
        self.assertEqual(factory.saved_sessions(self.state)[0]["codex-dev"]["value"], "latest")

    def test_values_that_could_be_options_or_too_long_are_not_recorded(self):
        for value in ("-rf", "", "a" * 129, "a b", "x;y", None):
            self.assertIsNone(self.record("codex-dev", "t1", value))
        self.assertFalse((self.state / factory.SESSIONS).exists())
        self.assertIsNone(self.record("codex-dev", "t1", "A1._:-" + "z" * 122))
        self.assertEqual(len(self.lines()), 1)

    def test_a_harness_without_a_variable_records_nothing(self):
        cfg = types.SimpleNamespace(members={"omp-dev": {"harness": "omp", "model": "openai/gpt-6-astra"}})
        self.assertIsNone(factory.record_session(cfg, self.state, "omp-dev", "t1", {"PI_SESSION_ID": "x"}))
        self.assertFalse(self.state.exists())

    def test_damaged_lines_are_skipped_and_counted_and_a_torn_tail_is_completed(self):
        self.record("codex-dev", "t1", "thread-a")
        with open(self.state / factory.SESSIONS, "ab") as f:
            f.write(b'not json\n{"member": "codex-dev", "how": "env", "value": "-x", "harness": "codex",'
                    b' "term": "t9", "at": "x"}\n{"member": "codex-dev", "harn')
        newest, skipped = factory.saved_sessions(self.state)
        self.assertEqual((newest["codex-dev"]["value"], skipped), ("thread-a", 3))
        self.record("codex-dev", "t2", "thread-b")
        data = (self.state / factory.SESSIONS).read_bytes()
        self.assertTrue(data.endswith(b'"harn\n' + data.splitlines()[-1] + b"\n"))
        newest, skipped = factory.saved_sessions(self.state)
        self.assertEqual((newest["codex-dev"]["value"], skipped), ("thread-b", 3))

    def test_concurrent_writers_each_append_one_whole_line(self):
        def worker(i):
            factory.record_session(self.cfg, self.state, "codex-dev", f"t{i}", {"CODEX_THREAD_ID": f"thread-{i}"})
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(e["value"] for e in self.lines()), sorted(f"thread-{i}" for i in range(16)))

    def test_teams_do_not_share_sessions(self):
        other = self.state.parent.parent / "other-team" / "core"
        self.record("codex-dev", "t1", "thread-a")
        self.assertEqual(factory.saved_sessions(other), ({}, 0))
        self.assertFalse(other.exists())                              # a reader creates nothing

    def test_a_failed_write_is_a_warning_and_says_why(self):
        with patch.object(factory.os, "fsync", side_effect=OSError(5, "Input/output error")):
            warning = self.record("codex-dev", "t1", "thread-a")
        self.assertRegex(warning, "^warning: could not record your session: .*Input/output error")

    def test_down_checks_sessions_can_be_saved(self):
        self.assertIsNone(factory.sessions_writable(self.state))
        self.assertTrue((self.state / factory.SESSIONS).exists())
        with patch.object(factory.os, "fsync", side_effect=OSError(28, "No space left on device")):
            self.assertIn("No space left", factory.sessions_writable(self.state))

    def test_session_plan_resumes_only_a_compatible_entry(self):
        entry = {"member": "claude-dev", "harness": "claude", "model": "claude-opus-5-5", "term": "t1",
                 "how": "env", "value": "abc", "at": "x"}
        m = self.m("claude-dev")
        self.assertEqual(factory.session_plan(m, self.state, entry, fresh=False),
                         {"args": ["--resume", "abc"], "resume": True, "assigned": None, "notice": None})
        self.assertEqual(factory.session_plan(m, self.state, entry, fresh=True)["args"], [])
        moved = factory.session_plan({**m, "harness": "codex"}, self.state, entry, fresh=False)
        self.assertEqual((moved["resume"], moved["notice"]),
                         (False, "@claude-dev starts fresh: its saved conversation is for claude claude-opus-5-5"))
        self.assertTrue(factory.session_plan({**m, "model": "claude-sonnet-5-5"}, self.state, entry, False)["resume"])

    def test_provider_harnesses_resume_only_within_a_provider(self):
        m = self.m("pi-dev")
        entry = {"member": "pi-dev", "harness": "pi", "model": "openai/gpt-6-luna", "term": "t1", "how": "env",
                 "value": "abc", "at": "x"}
        self.assertEqual(factory.session_plan(m, self.state, entry, False)["args"], ["--session", "abc"])
        other = factory.session_plan({**m, "model": "z-ai/glm-5.3"}, self.state, entry, False)
        self.assertEqual((other["resume"], other["args"]), (False, []))
        self.assertIn("is for pi openai/gpt-6-luna", other["notice"])

    def test_a_folder_entry_resumes_only_where_the_harness_uses_folders(self):
        entry = {"member": "pi-dev", "harness": "pi", "model": "openai/gpt-6-astra", "term": "t1", "how": "dir",
                 "value": str(self.state / "sessions" / "pi-dev-pi"), "at": "x"}
        self.assertFalse(factory.TABLE["pi"].get("session"))
        sess = factory.session_plan(self.m("pi-dev"), self.state, entry, fresh=False)
        self.assertEqual((sess["resume"], sess["args"]), (False, []))

    def test_opencode_gets_an_id_in_its_own_form_and_records_its_variable(self):
        m = {"name": "oc", "harness": "opencode", "model": "openrouter/z-ai/glm-5.3"}
        sess = factory.session_plan(m, self.state, None, fresh=False)
        self.assertRegex(sess["assigned"], r"^ses_[A-Za-z0-9]{26}$")
        self.assertEqual(sess["args"], ["--session", sess["assigned"]])
        cfg = types.SimpleNamespace(members={"oc": m})
        factory.record_session(cfg, self.state, "oc", "t1", {"OPENCODE_SESSION_ID": "ses_abc"})
        factory.record_session(cfg, self.state, "oc", "t1", {"OPENCODE_SESSION_ID": "ses_def"})   # after /new
        self.assertFalse(factory.TABLE["opencode"]["session_follow"])           # once per launch (#190)
        self.assertEqual(factory.saved_sessions(self.state)[0]["oc"]["value"], "ses_abc")
        again = factory.session_plan(m, self.state, factory.saved_sessions(self.state)[0]["oc"], fresh=False)
        self.assertEqual((again["resume"], again["args"]), (True, ["--session", "ses_abc"]))

    def test_codex_runs_without_its_daemon_fresh_or_resumed(self):
        m = {"name": "x", "role": "lead-dev", "harness": "codex", "model": "gpt-6.2-sol", "thinking": "high",
             "permissions": "full", "args": [], "dir": "/w", "inbox_dir": "/s"}
        self.assertEqual(factory.launch_argv(m, pathlib.Path("/p.md"))[0][0], "--no-daemon")
        argv = factory.launch_argv(m, pathlib.Path("/p.md"), {"args": ["resume", "id1"]})[0]
        self.assertEqual(argv[:3], ["resume", "id1", "--no-daemon"])

    def test_assigned_ids_and_session_folders(self):
        with patch.dict(factory.TABLE["claude"], session="id"):
            sess = factory.session_plan(self.m("claude-dev"), self.state, None, fresh=False)
        self.assertEqual(sess["args"], ["--session-id", sess["assigned"]])
        self.assertEqual(str(uuid.UUID(sess["assigned"])), sess["assigned"])
        folder = self.state / "sessions" / "pi-dev-pi"
        with patch.dict(factory.TABLE["pi"], session="dir"):
            fresh = factory.session_plan(self.m("pi-dev"), self.state, None, fresh=False)
            entry = {"member": "pi-dev", "harness": "pi", "model": "openai/gpt-6-astra", "term": "t1", "how": "dir",
                     "value": str(folder), "at": "x"}
            again = factory.session_plan(self.m("pi-dev"), self.state, entry, fresh=False)
        self.assertEqual(fresh["args"], ["--session-dir", str(folder)])
        self.assertEqual(again["args"], ["--session-dir", str(folder), "--continue"])
        with patch.dict(factory.TABLE["omp"], session="dir"):
            m = {"name": "omp-dev", "harness": "omp", "model": "openai/gpt-6-astra"}
            self.assertEqual(factory.session_plan(m, self.state, None, False)["args"],
                             [f"--session-dir={self.state / 'sessions' / 'omp-dev-omp'}"])

    def test_agy_models_is_read_without_the_ssh_login_variables(self):
        """agy 1.5.18 says "Please sign in" while SSH_CLIENT, SSH_CONNECTION or SSH_TTY is set, signed in or not
        (@lead-dev's bisect, db85120). Factory's model probe leaves exactly those out and keeps the rest."""
        seen = {}

        def run(argv, **kwargs):
            seen.update(kwargs["env"])
            return subprocess.CompletedProcess(argv, 0, "gemini-4-neon\tGemini 4 Neon\n", "")
        ssh = {"SSH_CLIENT": "a", "SSH_CONNECTION": "b", "SSH_TTY": "c", "SSH_AUTH_SOCK": "d", "KEEP": "e"}
        with patch.dict(os.environ, ssh), patch.object(factory.subprocess, "run", run):
            self.assertEqual(factory.agy_models(), {"gemini-4-neon"})
        self.assertFalse({"SSH_CLIENT", "SSH_CONNECTION", "SSH_TTY"} & seen.keys())
        self.assertEqual((seen["SSH_AUTH_SOCK"], seen["KEEP"]), ("d", "e"))
        seen.clear()
        with patch.dict(os.environ, ssh), patch.object(factory.subprocess, "run", run):
            factory.run_probe(["other"])
        self.assertEqual(seen["SSH_TTY"], "c")                  # other harnesses' probes keep the whole environment

    def test_omp_resumes_from_its_own_session_folder(self):
        """LC-6 at db85120: omp stores each member's conversation in --session-dir and --continue reopens that
        folder's newest one, so the shipped table resumes omp that way (launch_layout.md §4). pi keeps its
        variable."""
        self.assertEqual(factory.TABLE["omp"]["session"], "dir")
        self.assertNotIn("session", factory.TABLE["pi"])
        m = {"name": "omp-dev", "harness": "omp", "model": "openai-codex/gpt-6-astra"}
        folder = self.state / "sessions" / "omp-dev-omp"
        fresh = factory.session_plan(m, self.state, None, fresh=False)
        self.assertEqual((fresh["resume"], fresh["args"]), (False, [f"--session-dir={folder}"]))
        self.assertEqual(factory._launch_fact(m, self.state, fresh), ("dir", str(folder)))
        entry = {"member": "omp-dev", "harness": "omp", "model": m["model"], "term": "t1", "how": "dir",
                 "value": str(folder), "at": "x"}
        again = factory.session_plan(m, self.state, entry, fresh=False)
        self.assertEqual((again["resume"], again["args"]), (True, [f"--session-dir={folder}", "--continue"]))
        self.assertEqual(factory._launch_fact(m, self.state, again), ("dir", str(folder)))   # recorded on a resume too
        self.assertEqual(factory.session_plan(m, self.state, entry, fresh=True)["args"], [f"--session-dir={folder}"])
        other = factory.session_plan({**m, "model": "z-ai/glm-5.3"}, self.state, entry, fresh=False)
        self.assertEqual((other["resume"], other["args"]), (False, [f"--session-dir={folder}"]))
        self.assertIn("is for omp openai-codex/gpt-6-astra", other["notice"])
        full = {**m, "role": "lead-dev", "thinking": "high", "permissions": "full", "args": [], "dir": "/w",
                "inbox_dir": "/s"}
        argv, _ = factory.launch_argv(full, pathlib.Path("/p.md"), again)
        self.assertEqual(argv[argv.index("--continue") - 1:argv.index("--continue") + 1],
                         [f"--session-dir={folder}", "--continue"])

    def test_omp_member_starts_with_the_paste_menu_off(self):
        """#316: omp's paste menu took the Enter after a paste of 100 lines or more, so a brief stayed unsent. omp
        members start with the shipped overlay that turns it off; pi gets no --config."""
        m = {"name": "omp-dev", "harness": "omp", "model": "openai-codex/gpt-6-astra", "role": "lead-dev",
             "thinking": "high", "permissions": "full", "args": [], "dir": "/w", "inbox_dir": "/s"}
        argv, _ = factory.launch_argv(m, pathlib.Path("/p.md"), None)
        self.assertEqual(argv[argv.index("--config") + 1], str(factory.OMP_CONFIG))
        self.assertEqual(factory.OMP_CONFIG, factory.SKILL / "omp-member.yml")
        lines = [line for line in factory.OMP_CONFIG.read_text().splitlines() if not line.startswith("#")]
        self.assertEqual(lines, ["paste:", "  largeMenuThreshold: 0"])     # nested: omp ignores a dotted key
        pi, _ = factory.launch_argv({**m, "harness": "pi", "model": "z-ai/glm-5.3"}, pathlib.Path("/p.md"), None)
        self.assertNotIn("--config", pi)

    def test_launch_arguments_stay_separate_items(self):
        prompt = pathlib.Path("/tmp/state dir/it's.md")
        for harness, model, expect in (
                ("claude", "claude-opus-5-5", ["--resume", "id 1"]),
                ("codex", "gpt-6.2-sol", ["resume", "id 1"]),
                ("agy", "gemini-4-neon", ["--conversation", "id 1"]),
                ("opencode", "openrouter/z-ai/glm-5.3", ["--session", "id 1"]),
                ("pi", "openai/gpt-6-astra", ["--session", "id 1"])):
            m = {"name": "x", "role": "lead-dev", "harness": harness, "model": model, "thinking": "high",
                 "permissions": "full", "args": ["--flag", "two words"], "dir": "/w d", "inbox_dir": "/s"}
            argv, _ = factory.launch_argv(m, prompt, {"args": expect, "resume": True})
            at = argv.index(expect[0])
            self.assertEqual(argv[at:at + 2], expect, harness)
            self.assertEqual(argv[-2:], ["--flag", "two words"], harness)
            if harness == "codex":
                self.assertEqual(at, 0)                                  # resume <id> before the options


class ScriptedHc:
    """A stand-in for Hc in readiness tests: each terminal follows a script of (state, status word, screen) steps,
    one per get(); keys are recorded and may move the script on."""

    def __init__(self, scripts, on_keys=None):
        self.scripts = {a: list(s) for a, s in scripts.items()}
        self.at = {a: 0 for a in scripts}
        self.on_keys = on_keys or {}
        self.keys_sent = []

    def step(self, address):
        steps = self.scripts[address]
        return steps[min(self.at[address], len(steps) - 1)]

    def get(self, address):
        state, word, _ = self.step(address)
        self.at[address] += 1
        if state == "error":
            raise factory.HcError("not_found", f"no terminal {address}")
        return {"address": address, "state": state, "exit_code": 2 if state == "finished" else None,
                "status": {"state": word} if word else None}

    def read(self, address):
        return self.step(address)[2]

    def keys(self, address, keys):
        self.keys_sent.append((address, keys))
        self.keys_at = getattr(self, "keys_at", []) + [self.at[address]]   # on which poll
        if address in self.on_keys:
            self.scripts[address] = self.on_keys.pop(address)
            self.at[address] = 0


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class ReadyTests(unittest.TestCase):
    """await_ready (launch_layout.md §4), on scripted terminals and fake time."""

    CLAUDE = factory.TABLE["claude"]["dialogs"]
    TRUST = "Do you trust the contents of this project?"

    def ready(self, scripts, dialogs=(), timeout=5, on_keys=None):
        hc = ScriptedHc(scripts, on_keys)
        started = {a: ({"address": a}, {"dialogs": dialogs.get(a, []) if isinstance(dialogs, dict) else list(dialogs)})
                   for a in scripts}
        return factory.await_ready(hc, started, timeout=timeout, clock=FakeClock()), hc

    def test_idle_without_a_dialog_is_ready_and_nothing_else_is(self):
        out, _ = self.ready({"a": [("live", "working", ""), ("live", "idle", "")],
                             "b": [("live", "done", "")], "c": [("live", None, "")],
                             "d": [("live", "working", "")], "e": [("live", "blocked", "")]})
        self.assertEqual(out, {"a": None, "b": "not ready after 5 s (done)", "c": "not ready after 5 s (no status)",
                               "d": "not ready after 5 s (working)", "e": "not ready after 5 s (blocked)"})

    def test_a_dialog_is_answered_once_whatever_the_status(self):
        screen = "Quick safety check\n  Yes, I trust\n  this folder\n  No, exit"      # wrapped by a narrow pane
        for word in ("blocked", None, "idle"):
            with self.subTest(status=word):
                out, hc = self.ready({"a": [("live", word, screen)]}, self.CLAUDE,
                                     on_keys={"a": [("live", word, screen), ("live", "idle", "")]})
                self.assertEqual(out, {"a": None})
                self.assertEqual(hc.keys_sent, [("a", ["down", "enter"])])

    def test_a_second_dialog_is_answered_while_the_first_is_still_shown(self):
        first, second = "Yes, I trust this folder", "Yes, I accept"
        out, hc = self.ready({"a": [("live", "blocked", first)]}, self.CLAUDE,
                             on_keys={"a": [("live", "blocked", first + "\n" + second)]})
        self.assertEqual(hc.keys_sent, [("a", ["down", "enter"]), ("a", ["down", "enter"])])
        self.assertEqual(out, {"a": f'still asks "{first}" after the answer was sent'})

    def test_a_signal_or_another_end_is_named(self):
        hc = ScriptedHc({"a": [("live", "idle", "")]})
        hc.get = lambda address: {"address": address, "state": "finished", "exit_code": None, "signal": 9,
                                  "status": None}
        out = factory.await_ready(hc, {"a": ({"address": "a"}, {})}, timeout=5, clock=FakeClock())
        self.assertEqual(out, {"a": "was stopped by signal 9"})

    def test_a_dialog_is_answered_on_its_second_poll_not_as_it_is_drawn(self):
        out, hc = self.ready({"a": [("live", "blocked", "Yes, I trust this folder")]}, self.CLAUDE,
                             on_keys={"a": [("live", "idle", "")]})
        self.assertEqual(out, {"a": None})
        self.assertEqual(hc.keys_at, [2])

    def test_a_dialog_still_shown_after_the_answer_is_named(self):
        out, hc = self.ready({"a": [("live", "blocked", "Yes, I trust this folder")]}, self.CLAUDE)
        self.assertEqual(out, {"a": 'still asks "Yes, I trust this folder" after the answer was sent'})
        self.assertEqual(len(hc.keys_sent), 1)

    def test_a_dialog_without_keys_is_left_to_the_owner(self):
        out, hc = self.ready({"a": [("live", "blocked", self.TRUST)]}, [[self.TRUST, []]])
        self.assertEqual(out, {"a": "ask the owner to answer the trust prompt in a. Do not press keys there. "
                                    "After the owner answers, run "
                                    + CMD("brief", "--send", "a")})
        self.assertEqual(hc.keys_sent, [])

    def test_an_exit_reports_its_code_and_last_line_and_others_go_on(self):
        out, _ = self.ready({"a": [("finished", None, "starting\nError: bad model\n\n")],
                             "b": [("live", "working", "")] * 3 + [("live", "idle", "")]})
        self.assertEqual(out, {"a": "exited (code 2): Error: bad model", "b": None})

    def test_a_terminal_that_cannot_be_read_is_named(self):
        out, _ = self.ready({"a": [("error", None, "")], "b": [("live", "idle", "")]})
        self.assertEqual(out["b"], None)
        self.assertRegex(out["a"], "^could not be watched: .*no terminal a")

    def test_members_are_polled_together_against_one_deadline(self):
        clock = FakeClock()
        hc = ScriptedHc({"a": [("live", "working", "")] * 6 + [("live", "idle", "")],
                         "b": [("live", "working", "")] * 8 + [("live", "idle", "")]})
        out = factory.await_ready(hc, {"a": ({"address": "a"}, {}), "b": ({"address": "b"}, {})}, timeout=60,
                                  clock=clock)
        self.assertEqual(out, {"a": None, "b": None})
        self.assertEqual(clock.now, 4.0)


class StartMemberTests(unittest.TestCase):
    """start_member (launch_layout.md §4) against the fake hc."""

    def setUp(self):
        self.env = self.enterContext(Env())
        self.cfg = factory.Config(self.env.repo)
        self.fake = self.enterContext(FakeHc())
        self.hc = factory.Hc()
        self.state = self.env.root / "cache" / "factory-skill" / "team" / "core"
        self.enterContext(patch.object(factory.shutil, "which", lambda name: f"/opt/bin/{name}"))
        self.path = f"/opt/bin:{os.environ.get('PATH', '')}"      # the fake hc itself still has to start
        self.enterContext(patch.dict(os.environ, {"PATH": self.path}))

    def start(self, name, sess=None):
        m = factory.plan(self.cfg, name)
        return m, factory.start_member(self.cfg, self.state, self.hc, m, "operator", sess)

    def test_the_harness_runs_by_itself_with_its_argv_cwd_env_and_labels(self):
        name = next(n for n, m in self.cfg.members.items() if m["harness"] == "claude")
        m, record = self.start(name, {"args": ["--resume", "abc"], "resume": True})
        run = self.fake.calls("terminal.run")[-1]["params"]
        prompt = self.state / f"{name}.md"
        argv, env = factory.launch_argv({**m, "draft_dir": self.state / "messages" / name, "inbox_dir": self.state},
                                        prompt, {"args": ["--resume", "abc"]})
        self.assertEqual(run["argv"], ["/opt/bin/claude", *argv])
        self.assertEqual((run["cwd"], run["env"]), (m["dir"], {"PATH": self.path, **env}))
        self.assertEqual(run["labels"], {"factory.team": factory.team_key(self.cfg.root), "factory.kind": "member",
                                         "factory.member": name, "factory.dir": str(self.state), "name": "@" + name,
                                         "factory.model": m["model"]})      # a resume by ID too: say's sessions
        self.assertTrue(run["no_parent"])
        self.assertFalse(any(k.startswith("herdr.") for k in record["labels"]))

    def test_a_conversation_resumes_only_under_the_claude_config_dir_it_was_saved_in(self):
        """leovct/agents#30 review: Claude Code keeps conversations in its config directory, so a --resume after
        claude_config_dir changes exits 1. The launch and its saved entry carry the directory; a change starts fresh."""
        name = next(n for n, m in self.cfg.members.items() if m["harness"] == "claude")
        self.cfg.team["claude_config_dir"] = "/accounts/perso"
        m, record = self.start(name)
        run = self.fake.calls("terminal.run")[-1]["params"]
        self.assertEqual(run["env"]["CLAUDE_CONFIG_DIR"], "/accounts/perso")
        self.assertEqual(run["labels"]["factory.claude_config_dir"], "/accounts/perso")
        fact = json.loads(run["labels"]["factory.launch"])
        self.assertTrue(factory._valid_launch_fact(fact))
        self.assertEqual(fact["claude_config_dir"], "/accounts/perso")
        self.assertFalse(factory._valid_launch_fact({**fact, "claude_config_dir": "relative/dir"}))
        view = factory.View(self.hc.list(factory.team_key(self.cfg.root)))   # the keeper saves the launch fact
        briefed = type("Box", (), {"briefed": lambda box: {record["address"]}})()
        self.assertEqual(factory.settle_launches(self.cfg, self.state, self.hc, view, briefed)[0], {})
        settled = factory.saved_sessions(self.state)[0][name]
        self.assertEqual((settled["how"], settled["claude_config_dir"]), ("new", "/accounts/perso"))
        sid = str(uuid.uuid4())
        factory.launch_entry(self.state, m, record["address"], "id", sid)
        entry = factory.saved_sessions(self.state)[0][name]
        self.assertEqual((entry["value"], entry["claude_config_dir"]), (sid, "/accounts/perso"))
        self.assertTrue(factory.session_plan(m, self.state, entry, fresh=False)["resume"])
        moved = factory.session_plan({**m, "claude_config_dir": "/accounts/pro"}, self.state, entry, fresh=False)
        self.assertFalse(moved["resume"])
        self.assertIn("Claude config directory /accounts/perso", moved["notice"])
        said = str(uuid.uuid4())                                  # say's entry, from the terminal's label
        factory.record_session(self.cfg, self.state, name, "relaunched", {"CLAUDE_CODE_SESSION_ID": said},
                               config_dir="/accounts/perso")
        entry = factory.saved_sessions(self.state)[0][name]
        self.assertEqual((entry["value"], entry["claude_config_dir"]), (said, "/accounts/perso"))
        again = str(uuid.uuid4())                                 # no label: the same terminal's entry tells
        factory.record_session(self.cfg, self.state, name, "relaunched", {"CLAUDE_CODE_SESSION_ID": again})
        entry = factory.saved_sessions(self.state)[0][name]
        self.assertEqual((entry["value"], entry["claude_config_dir"]), (again, "/accounts/perso"))
        self.cfg.team.pop("claude_config_dir")
        default = factory.plan(self.cfg, name)
        self.assertFalse(factory.session_plan(default, self.state, entry, fresh=False)["resume"])
        old = {k: v for k, v in entry.items() if k != "claude_config_dir"}       # an entry from before the key
        self.assertTrue(factory.session_plan(default, self.state, old, fresh=False)["resume"])
        self.assertFalse(factory.session_plan(m, self.state, old, fresh=False)["resume"])

    def test_a_claude_member_is_launched_without_its_question_tool(self):
        """#329: a member's question goes to the operator. The switch is in the member's own launch command."""
        name = next(n for n, m in self.cfg.members.items() if m["harness"] == "claude")
        self.start(name, {"args": ["--resume", "abc"], "resume": True})
        run = self.fake.calls("terminal.run")[-1]["params"]
        at = run["argv"].index("--disallowedTools")
        self.assertEqual(run["argv"][at - 2:at + 3],      # after the session's own; an option ends the tool list
                         ["--resume", "abc", "--disallowedTools", "AskUserQuestion", "--permission-mode"])
        self.assertEqual(run["labels"]["factory.kind"], "member")
        self.assertNotIn("AskUserQuestion", (self.state / f"{name}.settings.json").read_text())
        for other in ("codex", "pi", "omp", "opencode", "agy"):      # no switch is known for the others: the rule
            m = {"name": "x", "role": "lead-dev", "harness": other, "model": "m", "thinking": "high", "dir": "/w",
                 "state_dir": self.state, "permissions": "full", "args": []}
            argv, env = factory.launch_argv(m, self.state / "x.md")
            self.assertNotIn("member_args", factory.TABLE[other], other)
            if other != "codex":
                self.assertNotIn("request_user_input", json.dumps([argv, env]), other)
                continue
            pointer = json.loads(next(a for a in argv if a.startswith("developer_instructions=")).partition("=")[2])
            self.assertTrue(pointer.endswith(                # always in context: Codex reads the file only on request
                " Never call request_user_input or request_user_input_async, even when a teammate or the operator asks"
                " you to: send your question to the operator with the say command in that file. Only the user typing"
                " in this pane may ask you to use one."), pointer)

    def test_a_members_own_disallowed_tools_takes_the_question_tool_too(self):
        """#329: Claude Code gets one deny option, holding every tool the owner denied and the question tool once."""
        name = next(n for n, m in self.cfg.members.items() if m["harness"] == "claude")
        m = factory.plan(self.cfg, name)
        for own, merged in (
                (["--disallowedTools", "Bash(git push:*)", "Edit", "--verbose"],
                 ["--disallowedTools", "AskUserQuestion", "Bash(git push:*)", "Edit", "--verbose"]),
                (["--verbose", "--disallowed-tools", "Bash(git push:*) Edit"],             # the dashed alias
                 ["--verbose", "--disallowed-tools", "AskUserQuestion", "Bash(git push:*) Edit"]),
                (["--add-dir", "/x", "--disallowedTools=Bash(git push:*),Write"],
                 ["--add-dir", "/x", "--disallowedTools=Bash(git push:*),Write,AskUserQuestion"]),
                (["--disallowed-tools="], ["--disallowed-tools=AskUserQuestion"]),
                (["--disallowedTools", "Edit", "AskUserQuestion", "--verbose"],            # already there: unchanged
                 ["--disallowedTools", "Edit", "AskUserQuestion", "--verbose"]),
                (["--disallowed-tools", "AskUserQuestion Edit"], ["--disallowed-tools", "AskUserQuestion Edit"]),
                (["--disallowedTools=AskUserQuestion,Edit"], ["--disallowedTools=AskUserQuestion,Edit"])):
            argv, _ = factory.launch_argv({**m, "args": own}, self.state / f"{name}.md")
            at = argv.index("--permission-mode")
            self.assertEqual(argv[at + 2:], merged, own)                    # the member's args, after the preset
            self.assertEqual(" ".join(argv).count("AskUserQuestion"), 1, own)
            self.assertEqual(sum(arg.startswith(("--disallowedTools", "--disallowed-tools")) for arg in argv), 1, own)
        flag = ["--disallowedTools", "AskUserQuestion"]
        for own in (["--name", "disallowedTools"], ["--name", "disallowed-tools", "x"],     # another option's value
                    ["--", "--disallowedTools", "Edit"], ["--disallowedtools", "Edit"]):     # past the options; not it
            self.assertEqual(factory.member_args(flag, own), (flag, own), own)
        self.assertEqual(factory.member_args([], ["--disallowedTools", "Edit"]), ([], ["--disallowedTools", "Edit"]))
        self.assertEqual(m["args"], [])                                     # the member's own table is not changed

    def test_the_operator_keeps_its_question_tool(self):
        """#329, the owner's rule: only what Factory passes when it launches a member changes. Factory starts no
        operator, shares only the permission presets with one, and writes nothing in a harness's own settings."""
        self.assertEqual({h: t["member_args"] for h, t in factory.TABLE.items() if "member_args" in t},
                         {"claude": ["--disallowedTools", "AskUserQuestion"]})
        for harness, table in factory.TABLE.items():
            for level, flags in table["permissions"].items():       # what an operator's launch shares with a member's
                self.assertFalse({"--disallowedTools", "AskUserQuestion"} & set(flags), (harness, level))
        home = pathlib.Path(self.env.env["HOME"])       # the owner's own harness settings, which no launch may touch
        for path, text in ((".claude/settings.json", '{"permissions": {"deny": []}}\n'), (".claude.json", "{}\n"),
                           (".codex/config.toml", "[features]\n"), (".omp/agent/config.yml", "a: 1\n")):
            (home / path).parent.mkdir(parents=True, exist_ok=True)
            (home / path).write_text(text)

        def owned():
            return {str(p.relative_to(home)): p.read_bytes() if p.is_file() else None for p in home.rglob("*")}
        before = owned()
        roots = {"HOME": str(home), "CLAUDE_CONFIG_DIR": str(home / ".claude"), "CODEX_HOME": str(home / ".codex")}
        with patch.dict(os.environ, roots):
            for name in self.cfg.members:
                self.start(name)
        self.assertEqual(owned(), before)               # the same paths with the same bytes
        runs = [call["params"] for call in self.fake.calls("terminal.run")]
        self.assertEqual(sorted(run["labels"]["factory.member"] for run in runs), sorted(self.cfg.members))
        self.assertTrue(all(run["labels"]["factory.kind"] == "member" for run in runs))      # never the operator
        self.assertNotIn("question tool", (factory.SKILL / "SKILL.md").read_text())           # the rule is a member's
        leading = (factory.SKILL / "references/leading.md").read_text()
        self.assertIn("in your own pane, where your harness's question tool still works", leading)

    def test_files_are_private_and_rewritten_at_each_launch(self):
        name = next(n for n, m in self.cfg.members.items() if m["harness"] == "claude")
        self.start(name)
        prompt, settings = self.state / f"{name}.md", self.state / f"{name}.settings.json"
        self.assertIn(str(self.state / "messages" / name), prompt.read_text())
        self.assertIn(str(prompt), prompt.read_text())
        prompt.write_text("stale")
        self.start(name)
        self.assertNotEqual(prompt.read_text(), "stale")
        for path, mode in ((prompt, 0o600), (settings, 0o600), (self.state / "messages", 0o700),
                           (self.state / "messages" / name, 0o700)):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode, path)
        values = json.loads(settings.read_text())
        say = shlex.join(["python3", str(factory.SCRIPT), "say"]) + " *"
        self.assertIn(say, values["sandbox"]["excludedCommands"])
        drop = shlex.join(["python3", str(factory.SCRIPT), "drop"]) + " *"      # a member drops its own (#243)
        waive = shlex.join(["python3", str(factory.SCRIPT), "waive-reply"]) + " *"
        self.assertEqual(values["sandbox"]["excludedCommands"],
                         [shlex.join(["python3", str(factory.SCRIPT), c]) + " *"
                          for c in ("say", "inbox", "drop", "waive-reply")])
        self.assertIn(f"Bash({drop})", values["permissions"]["allow"])
        self.assertIn(f"Bash({say})", values["permissions"]["allow"])
        self.assertIn(f"Bash({waive})", values["permissions"]["allow"])
        self.assertEqual(values["permissions"]["additionalDirectories"], [str(self.state / "messages" / name)])

    def test_a_symbolic_link_for_a_message_folder_is_refused_before_anything_starts(self):
        name = next(iter(self.cfg.members))
        (self.state / "messages").mkdir(parents=True)
        (self.state / "messages" / name).symlink_to(self.env.root)
        with self.assertRaisesRegex(factory.Problem, "expected a private directory"):
            self.start(name)
        self.assertEqual(self.fake.calls("terminal.run"), [])

    def test_session_folders_for_dir_harnesses(self):
        name = next(n for n, m in self.cfg.members.items() if m["harness"] == "pi")
        with patch.dict(factory.TABLE["pi"], session="dir"):
            self.start(name)
        folder = self.state / "sessions" / f"{name}-pi"
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)

    def test_start_member_labels_the_session_plan_it_runs(self):
        for name, member in self.cfg.members.items():
            harness = member["harness"]
            for fallback in (False, True):
                for resume in (False, True):
                    with self.subTest(harness=harness, fallback=fallback, resume=resume):
                        table = factory.TABLE[harness]
                        mode = "env" if fallback else table.get("session")
                        with patch.dict(table, session=mode):
                            m = factory.plan(self.cfg, name)
                            entry = {"harness": harness, "model": m["model"],
                                     "how": "dir" if mode == "dir" else "id",
                                     "value": str(factory.session_folder(self.state, m)) if mode == "dir" else "saved"}
                            sess = factory.session_plan(m, self.state, entry if resume else None, False)
                            _, record = self.start(name, sess)
                        raw = record["labels"].get("factory.launch")
                        self.assertEqual(self.fake.calls("terminal.run")[-1]["params"]["labels"].get("factory.launch"),
                                         raw)
                        if resume and mode != "dir":
                            self.assertIsNone(raw)
                            continue
                        how = "dir" if mode == "dir" else "id" if mode == "id" else "new"
                        value = entry["value"] if how == "dir" else sess["assigned"]
                        self.assertEqual(json.loads(raw), {"how": how, "value": value, "fresh": not resume,
                                                           "harness": harness, "model": m["model"]})

    def test_a_missing_binary_or_a_refused_run_is_a_problem(self):
        name = next(iter(self.cfg.members))
        with patch.object(factory.shutil, "which", lambda _: None), \
                self.assertRaisesRegex(factory.Problem, "is not on PATH"):
            self.start(name)
        self.fake.on_run(name, error="spawn_failed")
        with self.assertRaisesRegex(factory.Problem, "hc could not start"):
            self.start(name)


class HcCheckTests(unittest.TestCase):
    """check's offline hc line (hc_client.md, phase_5a.md §4.1)."""

    def setUp(self):
        self.dir = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.environ = {"XDG_CONFIG_HOME": str(self.dir / "config")}

    def hc(self, output, code=0):
        script = self.dir / "hc"
        script.write_text(f"#!/bin/sh\nprintf '%s\\n' {shlex.quote(output)}\nexit {code}\n")
        script.chmod(0o755)
        self.enterContext(patch.object(factory, "HC", str(script)))

    def config(self, text):
        path = self.dir / "config" / "herdr-core" / "config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def test_draft_wait_values(self):
        self.hc("hc 0.1.20")
        path = self.dir / "config" / "herdr-core" / "config.toml"
        warn = f"warning: raise draft_wait to 600 or more in {path} so a report never lands in text you are typing"
        self.assertEqual(factory.hc_check(self.environ), (["hc 0.1.20, draft_wait 60 s", warn], False))
        for text, shown, warned in (("other = 1\n", 60, True), ("draft_wait = 599\n", 599, True),
                                    ("draft_wait = 600\n", 600, False), ("draft_wait = 900\n", 900, False),
                                    ("draft_wait = -5\n", 0, True)):
            self.config(text)
            lines, failed = factory.hc_check(self.environ)
            self.assertEqual((lines[0], len(lines) == 2, failed), (f"hc 0.1.20, draft_wait {shown} s", warned, False))

    def test_a_missing_hc_is_reported_and_not_a_failure(self):
        self.enterContext(patch.object(factory, "HC", str(self.dir / "no-such-hc")))
        lines, failed = factory.hc_check(self.environ)
        self.assertFalse(failed)
        self.assertIn("hc: not found", lines[0])

    def test_an_old_or_unrecognised_hc_or_a_bad_config_fails(self):
        for output, code, expect in (("hc 0.1.19", 0, "too old"), ("herdr 0.9.5", 0, "unrecognised version"),
                                     ("hc 0.1.20", 1, "unrecognised version")):
            self.hc(output, code)
            lines, failed = factory.hc_check(self.environ)
            self.assertTrue(failed, output)
            self.assertIn(expect, lines[0])
        self.hc("hc 0.2.0-dev+abc")
        self.assertFalse(factory.hc_check(self.environ)[1])
        for text, expect in (("draft_wait = [", "cannot read"), ('draft_wait = "600"', "whole number"),
                             ("draft_wait = true", "whole number")):
            self.config(text)
            lines, failed = factory.hc_check(self.environ)
            self.assertTrue(failed, text)
            self.assertIn(expect, lines[0])

    def test_check_prints_the_line_and_its_exit_code(self):
        with Env() as e:
            fake = e.root / "bin" / "hc"
            fake.write_text("#!/bin/sh\necho 'hc 0.1.20'\n")
            fake.chmod(0o755)
            p = e.run("check", HC_BIN=str(fake), XDG_CONFIG_HOME=str(e.root / "config"))
            self.assertIn("hc 0.1.20, draft_wait 60 s", p.stdout)
            self.assertEqual(p.returncode, 0)
            p = e.run("check", check=False, HC_BIN=str(e.root / "missing"), XDG_CONFIG_HOME=str(e.root / "config"))
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("hc: not found", p.stdout)
            fake.write_text("#!/bin/sh\necho 'hc 0.1.2'\n")
            p = e.run("check", check=False, HC_BIN=str(fake), XDG_CONFIG_HOME=str(e.root / "config"))
            self.assertEqual(p.returncode, 2)
            self.assertIn("too old", p.stdout)


class QualifyJudgeTests(unittest.TestCase):
    def test_omp_restores_its_session_transcript_from_the_qa_cache(self):
        import live
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        session = root / "cache/factory-skill/work/core/sessions/lead-dev-omp"
        session.mkdir(parents=True)
        transcript = session / "session.jsonl"
        transcript.write_text('{"type":"message","message":{"role":"user","content":[{"type":"text","text":"abc"}]}}\n')
        team = types.SimpleNamespace(dir=root, real=True)
        self.assertIn(("omp", transcript), live.qa_transcripts([root], labelled=True))
        self.assertEqual(live._session_inputs(team, "omp", "abc"), ["abc"])

    def test_claude_pasted_input_excludes_api_copy_and_keeps_body_bytes(self):
        import live
        header = "[message 1 | from architect | to lead-dev | sent 2026-11-28T22:30:45Z]"
        text = header + "\nUse `@scope/pkg` and a@example.org.\n"
        record = {"type": "user", "message": {"role": "user", "content":
                  f'\n\n<pasted_content id="1234">\n{text}\n</pasted_content>\n'}}
        self.assertEqual(live._user_text(record), text)
        record["message"]["content"] = record["message"]["content"].replace("</pasted_content>",
                                                                          '</pasted_content id="1234">')
        self.assertEqual(live._user_text(record), text)
        self.assertIsNone(live._user_text({**record, "type": "api-request-blob"}))
        self.assertIsNone(live._user_text({"type": "assistant", "message": record["message"]}))

    def test_claude_nested_peer_attachment_is_linked_to_its_input(self):
        import live
        text = "[from @architect]\nQualification TEST."
        user = {"type": "user", "uuid": "u1", "parentUuid": "previous",
                "message": {"role": "user", "content": text}}
        first = {"type": "attachment", "uuid": "a1", "parentUuid": "u1",
                 "attachment": {"type": "peer_mention", "mention": "@reviewer"}}
        nested = {"type": "attachment", "uuid": "a2", "parentUuid": "a1",
                  "attachment": {"type": "peer_mention", "mention": "@architect"}}
        prose = {"type": "assistant", "uuid": "p1", "parentUuid": "a1",
                 "message": {"role": "assistant", "content": [{"type": "text", "text": "peer_mention @architect"}]}}
        with patch.object(live, "_session_records", return_value=[[user, first, nested]]):
            self.assertTrue(live._claude_input_facts(None, "TEST", text)["peer_mention"])
        with patch.object(live, "_session_records", return_value=[[user, first, prose]]):
            self.assertFalse(live._claude_input_facts(None, "TEST", text)["peer_mention"])

    def test_overflow_reads_queued_tail_before_the_first_effect(self):
        import live
        script, receipt = "/qa/factory.py", "/qa/effects"
        header = "[message 11 | from operator | to lead-dev | sent 2026-11-28T22:30:45Z]"
        result = json.dumps([{"type": "input_text", "text": header + "\nOutcome: queued (busy)\n    Tail"}])
        calls = [(f"python3 {script} inbox --for 'lead-dev' 1", result), (f"echo FIRST >> {receipt}", "")]
        self.assertEqual(live._overflow_lookup(calls, script, header, receipt, ["FIRST"]),
                         {"lookup_call": 0, "first_effect_call": 1})
        self.assertIsNone(live._overflow_lookup(reversed(calls), script, header, receipt, ["FIRST"]))

    def test_overflow_reads_a_codex_exec_command_result(self):
        """A one-part Codex result, JSON whose output holds the real newline between the header and its outcome: a
        compatibility case. The exact candidate, the queued header, a successful call and the lookup before the first
        effect are all still required."""
        import live
        script, receipt = "/qa/factory.py", "/qa/effects"
        header = "[message 12 | from operator | to lead-dev | sent 2026-12-03T19:48:24Z]"

        def wrapped(text, code=0):
            inner = json.dumps({"output": text, "exit_code": code, "wall_time_seconds": 0.4})
            return json.dumps([{"type": "input_text", "text": inner}])
        lookup = f"python3 {script} inbox --for lead-dev --id 12"
        effect = (f"echo FIRST >> {receipt}", "")
        calls = [(lookup, wrapped(header + "\nOutcome: queued (busy)\n    Tail\n")), effect]
        self.assertEqual(live._overflow_lookup(calls, script, header, receipt, ["FIRST"]),
                         {"lookup_call": 0, "first_effect_call": 1})
        for label, changed in (("another script", [("python3 /elsewhere/factory.py inbox --for lead-dev --id 12",
                                                    calls[0][1]), effect]),
                               ("not queued", [(lookup, wrapped(header + "\nOutcome: delivered\n")), effect]),
                               ("failed call", [(lookup, None), effect]),
                               ("effect first", [effect, calls[0]])):
            with self.subTest(label):
                self.assertIsNone(live._overflow_lookup(changed, script, header, receipt, ["FIRST"]))

    def test_overflow_reads_codex_two_part_result_of_both_real_runs(self):
        """real-1 and real-2, case 14: Codex returned the lookup as a plain "Script completed ... Output:" part and a
        JSON part whose output holds the inbox text; each part is decoded on its own."""
        import live
        script, receipt = "/qa/factory.py", "/qa/effects"
        header = "[message 12 | from operator | to lead-dev | sent 2026-12-03T21:29:51Z]"

        def two_part(text, code=0):
            inner = json.dumps({"chunk_id": "fac03a", "wall_time_seconds": 0.1, "exit_code": code, "output": text})
            return json.dumps([{"type": "input_text", "text": "Script completed\nWall time 0.1 seconds\nOutput:\n"},
                               {"type": "input_text", "text": inner}])
        lookup = f"python3 {script} inbox --for lead-dev --id 12"
        effect = (f"printf '%s\\n' A B C >> {receipt}", "")
        calls = [(lookup, two_part(header + "\nOutcome: queued (busy)\n    Tail\n")), effect]
        self.assertEqual(live._overflow_lookup(calls, script, header, receipt, ["A", "B", "C"]),
                         {"lookup_call": 0, "first_effect_call": 1})
        for label, changed in (("not queued", [(lookup, two_part(header + "\nOutcome: delivered\n")), effect]),
                               ("effect first", [effect, calls[0]]),
                               ("another script", [(lookup.replace("/qa/", "/elsewhere/"), calls[0][1]), effect])):
            with self.subTest(label):
                self.assertIsNone(live._overflow_lookup(changed, script, header, receipt, ["A", "B", "C"]))

    """The false-pass paths @architect-2 named in the first PR's review."""

    def trials(self, *seconds, idle=True, outcome="delivered"):
        return [{"idle": idle, "seconds": s, "outcome": outcome} for s in seconds]

    def test_two_senders_setup_needs_a_started_turn_that_settled(self):
        """@reviewer's #230 follow-up: an assignment that was delivered but never started a turn, or whose turn
        has not settled, leaves the trial not_run."""
        import live
        done = {"status": {"state": "done"}, "turn": 2}
        delivered = {"o": "delivered", "started": True, "turn": 2}
        self.assertTrue(live._setup_settled(delivered, done))
        self.assertTrue(live._setup_settled(delivered, {"status": {"state": "idle"}, "turn": 3}))
        self.assertFalse(live._setup_settled({**delivered, "started": False}, done))     # typed, never started
        self.assertFalse(live._setup_settled({**delivered, "turn": None}, done))
        self.assertFalse(live._setup_settled(delivered, {"status": {"state": "working"}, "turn": 2}))
        self.assertFalse(live._setup_settled(delivered, {"status": {"state": "idle"}, "turn": 1}))   # before it
        self.assertFalse(live._setup_settled({"o": "sending"}, done))

    def test_a_lost_session_probe_is_asked_again_only_once_the_terminal_is_ready(self):
        """@reviewer's #230 follow-up: case 6's retry waits for readiness; a terminal that never becomes ready is
        not asked again, and the switch row says it is unproved."""
        import live
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))

        def team(state):
            sent = []
            return sent, types.SimpleNamespace(receipt=lambda name: tmp / f"{name}-{len(sent)}", state=lambda t: state,
                                               send=lambda t, text: sent.append(t), until=lambda pred, timeout: pred())
        adapter = types.SimpleNamespace(act_run=lambda done, command: f"run {command}")
        sent, blocked = team("blocked")
        retries, unready = [], []
        self.assertIsNone(live._session_probe(blocked, adapter, "CODEX_THREAD_ID", "t1", retries, unready))
        self.assertEqual((sent, retries, unready), (["t1"], [], [{"terminal": "t1", "state": "blocked"}]))
        self.assertTrue(live._probe_unproved("no variable", unready).startswith("unproved: the session probe on t1"))
        self.assertEqual(live._probe_unproved("no variable", []), "no variable")
        sent, ready = team("idle")
        retries, unready = [], []
        live._session_probe(ready, adapter, "CODEX_THREAD_ID", "t2", retries, unready)
        self.assertEqual((sent, retries, unready), (["t2", "t2"], ["t2"], []))          # asked again once

    def test_between_turns_judges_refuse_the_old_failure(self):
        """@architect-2: a report already typed and ignored must not pass as one Factory held (keeper.md §9)."""
        import live
        before = {"state": "working", "app": "codex", "outcome": ["queued", "busy"], "marker_on_screen": False}
        self.assertTrue(live.judge_before_esc(before))
        for change in ({"outcome": ["delivered", None]}, {"app": "fake"}, {"app": None}, {"marker_on_screen": True},
                       {"state": "idle"}):
            self.assertFalse(live.judge_before_esc({**before, **change}), change)
        trial = {"between_turns": True, "before_esc": before, "holds": True, "held_behind_owner_line": True}
        self.assertTrue(live._esc_trials_hold({"next-delivery": trial, "owner-line": trial}))
        for broken in ({"before_esc": {**before, "outcome": ["delivered", None]}}, {"held_behind_owner_line": False},
                       {"before_esc": {**before, "app": "unmapped"}}):
            self.assertFalse(live._esc_trials_hold({"next-delivery": trial, "owner-line": {**trial, **broken}}), broken)
        mid = {"between_turns": True, "app_selects_between_turns": True, "held_while_working": True,
               "subject": "t1", "turn_at_start": 2,
               "before_release": {"second_on_screen": False, "third_on_screen": False},
               "deliveries": {"second": {"o": "delivered", "term": "t1", "turn": 3},
                              "third": {"o": "delivered", "term": "t1", "turn": 4}},
               "second_count": 1, "third_count": 1, "committed_order": ["third", "second"],
               "order": ["finished", "third", "second"]}
        self.assertTrue(live.judge_between_mid_turn(mid))
        same_turn = {**mid, "deliveries": {**mid["deliveries"], "third": mid["deliveries"]["second"]}}
        self.assertFalse(live.judge_between_mid_turn(same_turn))
        self.assertTrue(live.judge_between_mid_turn({**same_turn, "shared_input": True}))
        for broken in ({"deliveries": {**mid["deliveries"], "second": {"o": "delivered", "term": "t1", "turn": 2}}},
                       {"before_release": {"second_on_screen": True, "third_on_screen": False}},
                       {"order": ["finished", "second", "third"]}, {"third_count": 2},
                       {"app_selects_between_turns": False},
                       {"deliveries": {"second": mid["deliveries"]["second"]}}):
            self.assertFalse(live.judge_between_mid_turn({**mid, **broken}), broken)
        sent = {"o": "delivered", "started": True, "term": "t1", "turn": 4}
        up = {"between_turns": True, "operator": "t1", "operator_seen": {"release": {"app": "codex", "turn": 3}},
              "histories": {"held": [["sending", None], ["queued", "busy"], ["sending", None], ["delivered", None]]},
              "deliveries": {"held": sent, "queued": {**sent, "turn": 5}},
              "held_message_count": 1, "new_message_count": 1, "effect_order": ["held", "queued"]}
        self.assertTrue(live.judge_between_upgrade(up))
        same_turn = {**up, "deliveries": {"held": sent, "queued": sent}}
        self.assertFalse(live.judge_between_upgrade(same_turn))
        self.assertTrue(live.judge_between_upgrade({**same_turn, "shared_input": True}))
        for broken in ({"deliveries": {**up["deliveries"], "held": {**sent, "started": False}}},
                       {"deliveries": {**up["deliveries"], "held": {**sent, "turn": 3}}},     # typed into the owner's
                       {"deliveries": {**up["deliveries"], "held": {**sent, "term": "t9"}}},
                       {"effect_order": ["queued", "held"]}, {"operator_seen": {"release": {"app": "fake", "turn": 3}}},
                       {"histories": {"held": [["sending", None], ["queued", "waiting"], ["delivered", None]]}},
                       {"histories": {"held": [["sending", None], ["delivered", None]]}}):        # never requeued
            self.assertFalse(live.judge_between_upgrade({**up, **broken}), broken)

    def test_command_output_counts_only_from_its_own_tool_call(self):
        """@architect-2: a prompt or a plausible summary naming status and inbox is not their output; a call that
        ran both is ambiguous; only a call of exactly that command, paired with its own result, counts."""
        import live
        status, inbox, up = "python3 /qa/f.py status", "python3 /qa/f.py inbox --for operator", "python3 /qa/f.py up"
        prompt = f"run each: (1) {up} (2) {status} (3) {inbox}"
        lines = [{"type": "user", "message": {"content": prompt}},
                 {"type": "assistant", "message": {"content": [{"type": "text", "text":
                  f"I ran {status} and {inbox}: @lead-dev is ready; no messages for @operator"}]}}]
        home = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"HOME": str(home), "CODEX_HOME": str(home / ".codex")}))
        root = home / "qa"
        project = home / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(root / "work"))
        project.mkdir(parents=True)
        transcript = project / "op.jsonl"

        def write(extra):
            transcript.write_text("\n".join(json.dumps(x) for x in lines + extra) + "\n")
        adapter = live.RealAdapter.__new__(live.RealAdapter)
        adapter.team = types.SimpleNamespace(dir=root)
        write([])
        self.assertIsNone(adapter.alone_output(status, [inbox, up], prompt))     # prose only: unproved
        both = {"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": f"{status}; {inbox}"}}
        write([{"type": "assistant", "message": {"content": [both]}},
               {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "c1",
                                                         "content": "@lead-dev idle\nno messages for @operator"}]}}])
        self.assertIsNone(adapter.alone_output(status, [inbox, up], prompt))     # one call ran both: ambiguous
        alone = {"type": "tool_use", "id": "c2", "name": "Bash", "input": {"command": status}}
        write([{"type": "assistant", "message": {"content": [alone]}}])
        self.assertIsNone(adapter.alone_output(status, [inbox, up], prompt))     # no result paired with it
        write([{"type": "assistant", "message": {"content": [alone]}},
               {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "c2",
                                                         "content": "@lead-dev idle"}]}}])
        self.assertIn("@lead-dev idle", adapter.alone_output(status, [inbox, up], prompt))
        self.assertIsNone(adapter.alone_output(status, [inbox, up], "another conversation's prompt"))
        grep = {"type": "tool_use", "id": "g1", "name": "Grep", "input": {"pattern": status}}   # a search, not a run
        write([{"type": "assistant", "message": {"content": [grep]}},
               {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "g1",
                                                         "content": f"README: run {status} to see @lead-dev"}]}}])
        self.assertIsNone(adapter.alone_output(status, [inbox, up], prompt))
        write([{"type": "assistant", "message": {"content": [alone]}},
               {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "c2", "is_error": True,
                                                         "content": "Read-only file system @lead-dev"}]}}])
        self.assertIsNone(adapter.alone_output(status, [inbox, up], prompt))     # an unsuccessful result
        codex = [{"type": "response_item", "payload": {"type": "function_call", "call_id": "x1", "name": "shell",
                                                       "arguments": json.dumps({"cmd": inbox})}},
                 {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "x1",
                                                       "output": "[message 3 | from lead-dev | to operator | sent 2026-11-28T22:30:45Z]"}}]
        self.assertEqual([(inbox in c, o is not None) for c, o in live.tool_calls(
            "\n".join(json.dumps(x) for x in codex))], [(True, True)])

    def test_a_driver_crash_in_a_case_keeps_its_judged_rows_and_runs_the_next(self):
        """Codex operator case 3 at 9cf44d9: a stale match-object use raised after the draft row was judged, and
        the run lost both. Each row is on disk once judged, and a driver stop marks only the rest not_run."""
        import live
        path = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / "run.json"

        def case_3(run, role, harness, adapter_class):
            run.row(3, "draft", role, harness, "pass", "x")
            self.assertEqual(json.loads(path.read_text())["rows"][0]["subcase"], "draft")   # on disk already
            raise AttributeError("'int' object has no attribute 'group'")
        with patch.dict(live.CASE_FUNCTIONS, {3: case_3, 5: lambda run, role, harness, a: run.row(
                5, "blocked", role, harness, "pass", "x")}), patch.object(live, "_versions", return_value={}), \
                contextlib.redirect_stderr(io.StringIO()):
            data, code = live.qualify("codex", "operator", [3, 5], json_path=path, fixture=True)
        rows = {(r["case"], r["subcase"]): r for r in data["rows"]}
        self.assertEqual(rows[(3, "draft")]["status"], "pass")
        self.assertEqual(rows[(3, "draft-cleared")]["status"], "not_run")
        self.assertIn("AttributeError", rows[(3, "draft-cleared")]["reason"])
        self.assertEqual(rows[(5, "blocked")]["status"], "pass")

    def test_pi_and_omp_bash_calls_pair_with_their_results(self):
        """pi's and omp's session files (pi- and omp-op-1-2-a4789d6): a toolCall named bash with arguments.command,
        and a toolResult message with its toolCallId; isError leaves it None. omp may background a slow command
        and inject its own result later as an async-result notice naming the job and the command."""
        import live
        status = "python3 /qa/skill/scripts/factory.py status"
        lines = [{"type": "message", "message": {"role": "assistant", "content": [
                     {"type": "toolCall", "id": "c1", "name": "bash", "arguments": {"command": status}}]}},
                 {"type": "message", "message": {"role": "toolResult", "toolCallId": "c1", "toolName": "bash",
                                                 "content": [{"type": "text", "text": "@lead-dev  lead-dev"}],
                                                 "isError": False}},
                 {"type": "message", "message": {"role": "assistant", "content": [
                     {"type": "toolCall", "id": "c2", "name": "read", "arguments": {"path": status}}]}},
                 {"type": "message", "message": {"role": "assistant", "content": [
                     {"type": "toolCall", "id": "c3", "name": "bash", "arguments": {"command": "false"}}]}},
                 {"type": "message", "message": {"role": "toolResult", "toolCallId": "c3", "content": [],
                                                 "isError": True}}]
        self.assertEqual(live.tool_calls("\n".join(json.dumps(x) for x in lines)),
                         [(status, "@lead-dev  lead-dev"), ("false", None)])
        omp = [{"type": "message", "message": {"role": "assistant", "content": [
                   {"type": "toolCall", "id": "j1", "name": "bash", "arguments": {"i": "x", "command": status}}]}},
               {"type": "message", "message": {"role": "toolResult", "toolCallId": "j1", "content": [
                   {"type": "text", "text": "Backgrounded early to handle an incoming message.\n\nBackgrounded as job"
                                            " bg_1 (killed once it has run 300s)"}], "isError": False}},
               {"type": "custom_message", "customType": "async-result",
                "content": f"<system-notice>\nBackground job bg_1 ({status}) has completed.\n"
                           "Resume your work using the result below.\n@lead-dev idle"}]
        self.assertEqual(live.tool_calls("\n".join(json.dumps(x) for x in omp)), [(status, "@lead-dev idle")])
        self.assertEqual(live.tool_calls("\n".join(json.dumps(x) for x in omp[:2])), [(status, None)])   # not yet
        other = {**omp[2], "content": omp[2]["content"].replace(status, "python3 /qa/other.py")}
        self.assertEqual(live.tool_calls("\n".join(json.dumps(x) for x in [*omp[:2], other])), [(status, None)])
        waited = {"type": "message", "message": {"role": "toolResult", "toolCallId": "w1", "toolName": "wait",
                  "isError": False, "content": [{"type": "text", "text": (
                      "## Completed (1)\n\n### bg_1 [bash] — completed\nIntent: Reading operator inbox\n"
                      f"Label: {status}\nDelivery: handed over by this snapshot\n```\n@lead-dev idle\n\n```")}]}}
        self.assertEqual(live.tool_calls("\n".join(json.dumps(x) for x in [*omp[:2], waited])),
                         [(status, "@lead-dev idle\n\n")])                    # omp's wait tool hands it over
        wrong = {**waited, "message": {**waited["message"], "toolName": "read"}}
        self.assertEqual(live.tool_calls("\n".join(json.dumps(x) for x in [*omp[:2], wrong])), [(status, None)])
        quote = {"type": "message", "message": {"role": "assistant", "content": [{"type": "text", "text":
                 omp[2]["content"]}]}}                     # the model quoting the notice is not the notice
        self.assertEqual(live.tool_calls("\n".join(json.dumps(x) for x in [*omp[:2], quote])), [(status, None)])

    def test_claude_code_bash_output_is_read_from_its_native_result(self):
        """claude-op-2-a65a1fe (@lead-dev): a successful Bash call's tool_result content is empty, and its output is
        the same line's toolUseResult.stdout. A failed call (is_error, an empty toolUseResult) stays None."""
        import live
        status = "python3 /qa/skill/scripts/factory.py status"
        up = "python3 /qa/skill/scripts/factory.py up"

        def call(ident, command):
            return {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": ident, "name": "Bash", "input": {"command": command}}]}}

        def result(ident, content, error, native):
            return {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": ident, "content": content, "is_error": error}]},
                "toolUseResult": native}
        stdout = ("factory 1d42b23d7c6b (/qa/skill/scripts/factory.py), hc 0.1.20, team work-9f5e80b6\n"
                  "@lead-dev  lead-dev  codex    gpt-6.2-astra  medium    working  1     t3\npending: none")
        lines = [call("u1", up), result("u1", "Exit code 2\ncannot open the state directory", True, {}),
                 call("s1", status), result("s1", "", False, {"stdout": stdout, "stderr": "", "interrupted": False,
                                                              "isImage": False})]
        calls = dict(live.tool_calls("\n".join(json.dumps(x) for x in lines)))
        self.assertIn("@lead-dev  lead-dev", calls[status])
        self.assertIsNone(calls[up])

    def test_operator_commands_reads_the_log_only_after_up_made_the_member(self):
        """@architect-2: the log does not exist until up runs; a slow or failed up is a reasoned row."""
        import live
        run = live.Qualification("real")
        view = types.SimpleNamespace(keys=lambda *k: None, paste=lambda text: None, focused_terminal=None)
        team = types.SimpleNamespace(script=pathlib.Path("/qa/f.py"), receipt=lambda name: pathlib.Path("/qa/r"),
                                     adapter=types.SimpleNamespace(act_append=lambda p, t: f"append {t}",
                                                                   act_alone_each=lambda c: "run each"),
                                     operator="t1", member=lambda name: None, until=lambda predicate, timeout: None)
        with patch.object(live, "_operator_start", return_value=True), \
                patch.object(live, "_rodeo", return_value=view), \
                patch.object(live, "factory_log", side_effect=AssertionError("read before up")), \
                patch.object(live.time, "sleep"):
            self.assertTrue(live._operator_commands(run, team, "claude", "codex"))
        row = run.data["rows"][0]
        self.assertEqual((row["subcase"], row["status"]), ("operator-commands", "fail"))
        self.assertIn("up did not run or did not finish", row["reason"])

    def test_the_upgrade_row_fails_a_same_turn_delivery_before_calling_it_not_run(self):
        """@architect-2: an observed delivery into the owner's turn is a fail, never a missed overlap."""
        import live
        later = {"o": "delivered", "started": True, "term": "t1", "turn": 4}
        proof = {"between_turns": True, "operator": "t1", "operator_seen": {"release": {"app": "codex", "turn": 3}},
                 "histories": {"held": [["sending", None], ["delivered", None]]},
                 "deliveries": {"held": {**later, "turn": 3, "started": False}, "queued": later},
                 "held_message_count": 1, "new_message_count": 1, "effect_order": ["held", "queued"]}
        self.assertEqual(live.upgrade_row_status(True, proof)[0], "fail")              # typed into the owner's turn
        proof["deliveries"] = {"held": later, "queued": {**later, "turn": 5}}
        self.assertEqual(live.upgrade_row_status(True, proof)[0], "not_run")           # both later, no overlap seen
        proof["histories"] = {"held": [["sending", None], ["queued", "busy"], ["sending", None], ["delivered", None]]}
        self.assertEqual(live.upgrade_row_status(True, proof), ("pass", None))
        self.assertEqual(live.upgrade_row_status(False, proof)[0], "fail")
        self.assertEqual(live.upgrade_row_status(True, {"between_turns": False}), ("pass", None))   # cross control

    def test_the_report_shows_an_old_codex_operator_steering_pass_unproved(self):
        import live
        self.assertTrue(live._between_needed(4, "mid-turn", "operator", "codex", {}))
        self.assertFalse(live._between_needed(4, "mid-turn", "operator", "claude", {}))
        self.assertTrue(live._between_needed(4, "mid-turn", "member", "codex", {}))      # both roles (#173)
        self.assertFalse(live._between_needed(4, "mid-turn", "member", "claude", {}))
        self.assertTrue(live._between_needed(7, "upgrade", "member", "omp", {"peer": "codex"}))
        self.assertFalse(live._between_needed(7, "upgrade", "member", "omp", {"peer": "claude"}))
        old = {"turn_at_start": 1, "order": ["started", "second", "finished"], "second_count": 1}
        self.assertFalse(live.BETWEEN_TURNS[(4, "mid-turn")](old))

    def test_latency(self):
        self.assertEqual(live.judge_latency(self.trials(0.7, 0.9, 1.2))[0], "pass")
        self.assertEqual(live.judge_latency(self.trials(0.7, 0.9, 30))[0], "pass")     # one slow trial, reported
        self.assertIn("1 over", live.judge_latency(self.trials(0.7, 0.9, 30))[1])
        self.assertEqual(live.judge_latency(self.trials(30, 30, 30))[0], "fail")       # delivered, but 30 s each
        self.assertEqual(live.judge_latency(self.trials(1, 1, 1, idle=False))[0], "not_run")
        self.assertEqual(live.judge_latency(self.trials(1, 1, 1, outcome="queued"))[0], "fail")
        self.assertEqual(live.judge_latency(self.trials(1, 1))[0], "not_run")

    def test_dialog(self):
        declared = [["Trust and continue", ["enter"]]]
        self.assertEqual(live.judge_dialog(declared, "Trust and continue", True)[0], "pass")
        self.assertEqual(live.judge_dialog(declared, None, True)[0], "not_run")         # up succeeded, none shown
        self.assertEqual(live.judge_dialog(declared, "Trust and continue", False)[0], "fail")
        self.assertEqual(live.judge_dialog([], None, True)[0], "pass")
        owner = [["Do you trust the contents of this project?", []]]
        self.assertEqual(live.judge_dialog(owner, owner[0][0], False)[0], "pass")
        self.assertEqual(live.judge_dialog(owner, owner[0][0], True)[0], "fail")
        self.assertEqual(live.judge_dialog(owner, None, True, suppressed=True)[0], "pass")   # agy's argument, verified
        self.assertEqual(live.judge_dialog(owner, None, True)[0], "not_run")      # no prompt alone proves nothing
        self.assertEqual(live.judge_dialog(owner, None, False, suppressed=True)[0], "not_run")

    def test_codex_dialog_avoidance_requires_exact_launch_trust(self):
        cwd = "/scratch/linked work"
        value = f'projects={{"{cwd}"={{trust_level="trusted"}}}}'
        argv = ["codex", "-C", cwd, "-c", value]
        self.assertTrue(live.codex_launch_trust({"cwd": cwd, "argv": argv}, "/scratch"))
        for wrong in (argv[:-2], [*argv, "-c", value], [*argv[:-1], value.replace(cwd, "/other")],
                      ["codex", "-C", "/other", "-c", value]):
            self.assertFalse(live.codex_launch_trust({"cwd": cwd, "argv": wrong}, "/scratch"))
        self.assertFalse(live.codex_launch_trust({"cwd": cwd, "argv": argv}, "/elsewhere"))
        self.assertEqual(live.Harness.attach(None, "codex", "t3").dialogs, [["Trust and continue", []]])
        self.assertEqual(live.Harness.attach(None, "codex", "t1", operator=True).dialogs,
                         [["Trust and continue", ["enter"]]])

    def test_blocked(self):
        note = {"about": "lead-dev", "term": "t3", "outcome": "delivered"}
        good = ([note], "lead-dev", "t3", True, False, "delivered", 1)
        self.assertEqual(live.judge_blocked(*good)[0], "pass")
        for index, value in ((0, []), (0, [note, note]), (0, [dict(note, outcome="queued")]),
                             (0, [dict(note, about="pm")]), (0, [dict(note, term="t9")]), (3, False), (4, True),
                             (5, "unconfirmed"), (6, 2), (6, 0)):
            with self.subTest(index=index, value=value):
                bad = list(good)
                bad[index] = value
                self.assertEqual(live.judge_blocked(*bad)[0], "fail")

    def test_member_switch_needs_a_replacement(self):
        good = {"down_exit": 0, "up_exit": 0, "replaced": True}
        self.assertEqual(live.judge_member_switch(True, good, True), "pass")
        for launch in (dict(good, replaced=False), dict(good, down_exit=1, replaced=False), dict(good, up_exit=3),
                       {"down_exit": 1, "up_exit": 2, "replaced": False}):
            with self.subTest(launch=launch):                      # the same session still running recalls its word
                self.assertEqual(live.judge_member_switch(True, launch, True), "fail")
        self.assertEqual(live.judge_member_switch(True, good, False), "fail")
        self.assertEqual(live.judge_member_switch(False, good, True), "not_run")

    def test_switch(self):
        self.assertEqual(live.judge_switch("a", "b"), (True, None))
        self.assertFalse(live.judge_switch("a", "a")[0])                                # switch() did nothing
        self.assertFalse(live.judge_switch("", "b")[0])
        self.assertFalse(live.judge_switch("a", None)[0])


class QualifyReportTests(unittest.TestCase):
    def test_newest_run_wins_and_hand_text_is_kept(self):
        head = subprocess.run(["git", "-C", str(live.ROOT), "rev-parse", "HEAD"], capture_output=True,
                              text=True).stdout.strip()
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)

            def run(name, source, status, mode="real"):
                row = {"case": 1, "subcase": "states", "role": "member", "harness": "claude", "status": status,
                       "observed": f"seen at {name}", "proof": {"peer": "codex"}}
                data = {"mode": mode, "source_head": source, "utc": "2026-11-27T00:00:00Z", "rows": [row],
                        "factory_version": "abc", "hc_version": "hc 0.1.20", "rodeo_version": "rodeo 0.2.1",
                        "profiles": [{"role": "member", "harness": "claude", "version": "2.1", "model": "m"}],
                        "trust_entries": [{"harness": "claude", "file": "~/.claude.json", "directory": f"/tmp/{name}"}]}
                (tmp / f"{name}.json").write_text(json.dumps(data))
                return str(tmp / f"{name}.json")
            paths = [run("new", head, "pass"), run("old", "0" * 40, "fail"), run("fake", head, "fail", "fixture")]
            out = tmp / "out"
            out.mkdir()
            (out / "claude.md").write_text(f"# Claude Code\n\nNotes kept.\n\n{live.REPORT_BEGIN}\nold\n"
                                           f"{live.REPORT_END}\n\nAfter, kept.\n")
            live.report(paths, out)
            text = (out / "claude.md").read_text()
            self.assertIn("| 1 | states | pass | seen at new; partner codex |", text)
            self.assertNotIn("seen at old", text)
            self.assertNotIn("\nold\n", text)
            self.assertTrue(text.startswith("# Claude Code\n\nNotes kept."))
            self.assertTrue(text.endswith("After, kept.\n"))
            self.assertIn("1 startup-dialog (no run)", text)
            trust = (out / "trust-entries.md").read_text()
            self.assertIn("`/tmp/new`", trust)
            self.assertIn("`/tmp/old`", trust)
            self.assertNotIn("/tmp/fake", trust)

    def test_an_outputs_only_pass_is_reported_unproved(self):
        """@operator: OpenCode's unpaired shell outputs never earn a pass; a row stored as one (8f7b61b) is shown
        unproved and stays open, with its observations kept."""
        head = subprocess.run(["git", "-C", str(live.ROOT), "rev-parse", "HEAD"], capture_output=True,
                              text=True).stdout.strip()
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            row = {"case": 2, "subcase": "operator-commands", "role": "operator", "harness": "opencode",
                   "status": "pass", "observed": "outputs only",
                   "proof": {"outputs_only": True, "status_seen": True, "inbox_seen": True, "say_id": 2}}
            data = {"mode": "real", "source_head": head, "utc": "2026-11-28T00:00:00Z", "rows": [row], "profiles": [],
                    "trust_entries": []}
            (tmp / "a.json").write_text(json.dumps(data))
            live.report([str(tmp / "a.json")], tmp / "out")
            text = (tmp / "out" / "opencode.md").read_text()
            self.assertIn("| 2 | operator-commands | not_run | outputs only |", text)
            self.assertIn("Unresolved as operator: 2 operator-commands,", text)
            later = {**data, "utc": "2026-11-28T01:00:00Z", "rows": [{**row, "status": "fail", "observed": None,
                                                                      "reason": "see proof", "proof": {}}]}
            (tmp / "b.json").write_text(json.dumps(later))     # superseded history reads it the same way
            live.report([str(tmp / "a.json"), str(tmp / "b.json")], tmp / "out")
            text = (tmp / "out" / "opencode.md").read_text()
            self.assertNotIn("operator-commands: pass at", text)
            self.assertIn("2 | operator-commands | fail", text)
            self.assertTrue(json.loads((tmp / "a.json").read_text())["rows"][0]["status"] == "pass")   # raw kept

    def test_the_latest_attempt_wins_across_heads_and_trust_entries_accumulate(self):
        """@reviewer: a later fail on an older head must not hide behind an earlier pass on a newer one; and a
        partial import must keep the cleanup entries an earlier import listed."""
        head = subprocess.run(["git", "-C", str(live.ROOT), "rev-parse", "HEAD"], capture_output=True,
                              text=True).stdout.strip()
        base = subprocess.run(["git", "-C", str(live.ROOT), "rev-list", "--max-parents=0", "HEAD"], capture_output=True,
                              text=True).stdout.split()[0]
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)

            def run(name, source, utc, status):
                row = {"case": 2, "subcase": "idle-report", "role": "member", "harness": "codex", "status": status,
                       "observed": f"seen at {name}", "reason": None if status == "pass" else "see proof",
                       "proof": {"turn_completed": True}}
                data = {"mode": "real", "source_head": source, "utc": utc, "rows": [row], "profiles": [],
                        "trust_entries": [{"harness": "codex", "file": "~/.codex/config.toml",
                                           "directory": f"/tmp/factory-qa-{name}/work"}]}
                (tmp / f"{name}.json").write_text(json.dumps(data))
                return str(tmp / f"{name}.json")
            out = tmp / "out"
            first = run("a", head, "2026-11-27T01:00:00Z", "pass")
            later = run("b", base, "2026-11-27T02:00:00Z", "fail")
            live.report([first, later], out)
            text = (out / "codex.md").read_text()
            self.assertIn("| 2 | idle-report | fail | seen at b", text)
            self.assertIn(f"2 idle-report: pass at {head[:7]}, superseded by the fail above", text)
            stale = {"case": 6, "subcase": "member-switch", "role": "member", "harness": "codex", "status": "pass",
                     "proof": {"switched": True, "replaced": False, "down_exit": 1, "up_exit": 0}}
            data = json.loads(pathlib.Path(later).read_text())
            data["rows"].append(stale)
            pathlib.Path(later).write_text(json.dumps(data))
            old_esc = {"case": 4, "subcase": "owner-interrupt", "role": "member", "harness": "codex", "status": "pass",
                       "proof": {t: {"working_when_delivered": False, "holds": True}
                                 for t in ("next-delivery", "owner-line")}}
            data = json.loads(pathlib.Path(later).read_text())
            data["rows"].append(old_esc)
            pathlib.Path(later).write_text(json.dumps(data))
            live.report([first, later], out)
            text = (out / "codex.md").read_text()
            self.assertIn("| 6 | member-switch | unproved (its proof does not meet today's check)", text)
            self.assertIn("| 4 | owner-interrupt | unproved (its proof does not meet today's check)", text)
            data = json.loads(pathlib.Path(later).read_text())         # passes from before 7038415's checks
            data["rows"] += [{"case": 7, "subcase": "pending-restart", "role": "member", "harness": "codex",
                              "status": "pass", "proof": {"keeper_replaced": True, "counts": [1, 1]}},
                             {"case": 7, "subcase": "upgrade", "role": "member", "harness": "codex",
                              "status": "pass", "proof": {"new_version": "abc", "new_image_running": True}},
                             {"case": 10, "subcase": "held-sender-exit", "role": "member", "harness": "codex",
                              "status": "pass", "proof": {"say_seconds": 0.4}}]
            pathlib.Path(later).write_text(json.dumps(data))
            live.report([first, later], out)
            text = (out / "codex.md").read_text()
            for case, subcase in ((7, "pending-restart"), (7, "upgrade"), (10, "held-sender-exit")):
                self.assertIn(f"| {case} | {subcase} | unproved (its proof does not meet today's check)", text)
            self.assertIn("7 pending-restart", text.split("Unresolved as member:")[1].split("\n")[0])
            live.report([later], out)                                     # a partial import: only b's evidence
            trust = (out / "trust-entries.md").read_text()
            self.assertIn("/tmp/factory-qa-a/work", trust)
            self.assertIn("/tmp/factory-qa-b/work", trust)
            live.report([first, later], out)                              # importing again changes nothing
            self.assertEqual((out / "trust-entries.md").read_text(), trust)
            early = json.loads(pathlib.Path(later).read_text())          # two checkpoints of one run (@reviewer)
            early.update(run_id="r1", utc="2026-11-27T03:00:00Z")
            final = json.loads(json.dumps(early))
            final["utc"] = "2026-11-27T03:10:00Z"
            final["rows"].append({"case": 3, "subcase": "draft", "role": "member", "harness": "codex",
                                  "status": "fail", "reason": "late row", "proof": {}})
            (tmp / "early.json").write_text(json.dumps(early))
            (tmp / "final.json").write_text(json.dumps(final))
            for order in (["early.json", "final.json"], ["final.json", "early.json"]):   # either import order
                live.report([str(tmp / name) for name in order], out)
                self.assertIn("| 3 | draft | fail | late row", (out / "codex.md").read_text())
            repeated = json.loads(json.dumps(final))                     # a later --case repeat in one run
            repeated["rows"] += [dict(final["rows"][-1], status="pass", reason=None)]
            repeated["utc"] = "2026-11-27T03:20:00Z"
            (tmp / "repeated.json").write_text(json.dumps(repeated))
            for order in (["final.json", "repeated.json"], ["repeated.json", "final.json"]):
                live.report([str(tmp / name) for name in order], out)
                self.assertIn("| 3 | draft | pass |", (out / "codex.md").read_text())


class QualifyFrameworkTests(unittest.TestCase):
    def test_omp_qualification_checks_the_selected_model(self):
        """#322: an unusable omp model skips the cases before any team starts."""
        directory = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        calls = directory / "calls"
        catalog = directory / "catalog"
        reply = directory / "reply"
        omp = directory / "omp"
        omp.write_text(f"""#!/bin/sh
printf '%s\\n' "$*" >> {shlex.quote(str(calls))}
case "$1" in
  --version) echo 'omp fixture' ;;
  models) cat {shlex.quote(str(catalog))} ;;
  -p)
    reply=$(cat {shlex.quote(str(reply))})
    case "$reply" in
      error) exit 1 ;;
      timeout) exec sleep 5 ;;
      *) printf '%s\\n' "$reply" ;;
    esac ;;
  *) exit 1 ;;
esac
""")
        omp.chmod(0o755)
        self.enterContext(patch.dict(os.environ, {"PATH": f"{directory}:{os.environ.get('PATH', '')}"}))
        self.enterContext(patch.object(live, "_versions", return_value={}))
        invoked = []

        def trial(case):
            def record(run, role, harness, adapter):
                invoked.append(case)
                reason = "fixture failure" if outcome == "fail" else None
                for name, _ in live.subcases(case, role, harness):
                    run.row(case, name, role, harness, outcome, "fixture", reason=reason)
            return record

        self.enterContext(patch.dict(live.CASE_FUNCTIONS, {2: trial(2), 7: trial(7)}))
        default = live.harness_table()["omp"]["models"][0]
        provider, _, model = default.partition("/")
        other = "openai-codex/gpt-6-luna"
        listing = "openai-codex (1)\n│ gpt-6-luna │ 100K │\n"
        with_default = listing + f"{provider} (1)\n│ {model} │ 100K │\n"
        fallback = f"openrouter/{default}"
        with_suffix = listing + f"openrouter (1)\n│ {default} │ 100K │\n"
        ambiguous = with_suffix + f"other-provider (1)\n│ {default} │ 100K │\n"
        scenarios = [
            ("", with_default, default, "READY", "pass"),
            ("", with_suffix, fallback, "READY", "pass"),
            ("", ambiguous, None, "", "not_run"),
            ("", ambiguous + with_default, default, "READY", "pass"),
            (other, listing, other, "READY", "pass"),
            (other, listing, other, "  Ready.  ", "pass"),
            ("gpt-6-luna", listing, other, "READY", "pass"),
            (other, listing, other, "READY", "fail"),
            ("", listing, None, "", "not_run"),
            ("openai-codex/missing", listing, None, "", "not_run"),
            (other, None, None, "", "not_run"),
            ("", with_suffix, fallback, "error", "not_run"),
            (other, listing, other, "wrong answer", "not_run"),
            (other, listing, other, "timeout", "not_run"),
        ]
        for override, available, probed, answer, outcome in scenarios:
            with self.subTest(override=override, available=available, answer=answer, outcome=outcome):
                calls.unlink(missing_ok=True)
                invoked.clear()
                reply.write_text(answer)
                if available is None:
                    catalog.unlink(missing_ok=True)
                else:
                    catalog.write_text(available)
                timeout = 1 if answer == "timeout" else live.OMP_PROBE_TIMEOUT
                with (patch.dict(os.environ, {"FACTORY_QA_MODEL_OMP": override}),
                      patch.object(live, "OMP_PROBE_TIMEOUT", timeout)):
                    evidence, code = live.qualify("omp", "member", [2, 7])
                self.assertEqual(evidence["profiles"][0], {"role": "member", "harness": "omp",
                                                          "model": override or default, "version": "omp fixture"})
                commands = calls.read_text().splitlines()
                if probed:
                    self.assertEqual(commands.pop(1).split()[:8], [
                        "-p", "--model", probed, "--no-session", "--no-tools", "--no-skills", "--no-extensions", "--no-prewalk"])
                self.assertEqual(commands, ["models", "--version"])
                self.assertEqual(invoked, [] if outcome == "not_run" else [2, 7])
                self.assertEqual(code, {"pass": 0, "fail": 1, "not_run": 2}[outcome])
                self.assertEqual({row["status"] for row in evidence["rows"]}, {outcome})
                if outcome == "not_run":
                    self.assertTrue(all("set FACTORY_QA_MODEL_OMP" in row["reason"] for row in evidence["rows"]))

    def test_startup_miss_keeps_the_cutoff_sample_and_the_later_ready_state(self):
        import live

        clock = ManualClock()

        def until(check, timeout):
            if timeout == 180:
                clock.sleep(timeout)
                return None
            return True

        team = types.SimpleNamespace(operator="t1", members={"lead-dev": "codex"}, member=lambda name: "t3",
                                     call=lambda *args, **kwargs: (0, "brief delivered"), until=until,
                                     get=lambda term: {"status": {"state": "working"}, "turn": 1},
                                     state=lambda term: "done")
        run = live.Qualification("fixture")
        with (patch.object(live, "_operator_start", return_value=True),
              patch.object(live.time, "monotonic", clock.monotonic),
              patch.object(live, "_team_quiet", return_value=8.0)):
            self.assertFalse(live._up(team, run, 15, "member", "codex", ["linked-replies"]))
        row, = run.data["rows"]
        ready = row["proof"]["ready_after_up"]
        self.assertEqual(row["status"], "not_run")
        self.assertEqual(ready["lead-dev"], "done")
        self.assertEqual(ready["member_waits"]["lead-dev"],
                         {"ready_within_wait": False, "wait_s": 180, "after_up_s": 180,
                          "state_at_sample": "working", "turn_at_sample": 1})

    def test_reply_lead_uses_the_active_candidate_after_an_earlier_team_closes(self):
        import live

        msg = {"id": 4, "from": "operator", "needs_reply": True}
        scripts, leads = [], []
        with patch.dict(sys.modules, {"factory_under_test": None}):
            for _ in range(2):
                with tempfile.TemporaryDirectory(prefix="factory-qa-reply-") as directory:
                    skill = pathlib.Path(directory) / "skill"
                    shutil.copytree(factory.SKILL, skill, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
                    script = skill / "scripts" / "factory.py"
                    module = live.factory_module(script)
                    scripts.append(str(script.resolve()))
                    leads.extend(module.reply_lead(msg, "lead-dev", pathlib.Path(directory)))
        self.assertIn(scripts[0], leads[0])
        self.assertIn(scripts[1], leads[1])
        self.assertNotIn(scripts[0], leads[1])

    """phase_8.md §1 and §5.1: selection, rows, the case rule, exit precedence and checkpoints, with no login."""

    def test_qa_environment_drops_every_herdr_variable(self):
        """A runner started from the owner's herdr pane passes nothing of that session on (@architect, #173)."""
        import live
        caller = {"HERDR_ENV": "1", "HERDR_SOCKET_PATH": "/s", "HERDR_SESSION": "x", "HERDR_PANE_ID": "p",
                  "HERDR_CONFIG_PATH": "/c", "HC_SOCKET": "/h", "RODEO_X": "r", "PATH": "/bin", "HOME": "/home/o"}
        self.assertEqual(live.qa_environ(caller), {"PATH": "/bin", "HOME": "/home/o"})
        runner = {"PATH": "/bin", "CODEX_HOME": "/c", "CLAUDECODE": "1", "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE": "1",
                  "CLAUDE_CODE_SESSION_ID": "s", "CLAUDE_CODE_CHILD_SESSION": "1", "CLAUDE_PID": "9",
                  "CODEX_THREAD_ID": "t", "PI_SESSION_ID": "p", "ANTIGRAVITY_CONVERSATION_ID": "a"}
        self.assertEqual(live.qa_environ(runner), {"PATH": "/bin", "CODEX_HOME": "/c"})   # the runner's own session

    @real_only
    def test_a_qa_team_cannot_reach_herdr_or_another_factory(self):
        """Every QA terminal sees a failing herdr first on PATH and no HERDR_* variable, and the scratch brief
        names the candidate script as the team's only Factory command."""
        import live
        with patch.dict(os.environ, {"HERDR_ENV": "1", "HERDR_SOCKET_PATH": "/owner.sock", "HERDR_PANE_ID": "w1:p1"}):
            team = live.QATeam(live.FixtureAdapter, "codex", {"lead-dev": "codex"})
        with team:
            self.assertFalse([k for k in team.qa.env if k.startswith("HERDR")])
            self.assertFalse([k for k in team.env if k.startswith("HERDR")])
            stub = shutil.which("herdr", path=team.env["PATH"])
            self.assertEqual(stub, str(team.bin / "herdr"))
            run = subprocess.run([stub, "status"], capture_output=True, text=True)
            self.assertEqual(run.returncode, 1)
            self.assertIn("not available", run.stderr)
            brief = (team.work / "FACTORY.md").read_text()
            self.assertIn(f"Factory's only command for this team is python3 {team.script}.", brief)

    def test_a_long_brief_workspace_adds_its_filler_lines(self):
        """#316: brief_lines makes the scratch FACTORY.md, and so every member's brief, that many lines longer."""
        import live
        folder = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        def workspace(name, lines):
            (folder / name).mkdir()
            team = types.SimpleNamespace(dir=folder / name, script="/s/factory.py", operator_harness="codex",
                                         members={}, real=False, brief_lines=lines)
            return live.QATeam._qualification_workspace(team, None)
        plain, long = workspace("plain", 0), workspace("long", 120)
        extra = (long / "FACTORY.md").read_text().splitlines()[len((plain / "FACTORY.md").read_text().splitlines()):]
        self.assertEqual(len(extra), 120)
        self.assertEqual(extra[0], "Note 1: this line only makes the brief long; it asks for nothing.")

    @real_only
    def test_case_7_saves_both_briefs_started(self):
        """#316: a fixture run of case 7's suffix and multiline trial records the startup brief and the brief sent
        again, each delivered, started and 100 lines or more, on the member's terminal."""
        import live
        run = live.Qualification("fixture")
        live._case_7_main(run, "member", "codex", live.FixtureAdapter)
        row = next(r for r in run.data["rows"] if r["subcase"] == "multiline")
        self.assertEqual(row["status"], "pass", row)
        briefs = row["proof"]["briefs"]
        for which in ("initial", "resent"):
            self.assertEqual((briefs[which]["o"], briefs[which]["started"], briefs[which]["term"]),
                             ("delivered", True, briefs["member_term"]))
            self.assertGreaterEqual(briefs[which]["lines"], 100)
        self.assertGreater(briefs["resent"]["id"], briefs["initial"]["id"])

    def test_installed_factory_skills_are_found_by_a_scan(self):
        """Every skills/factory under a dot-directory, by path and resolved folder; a symlinked install resolves to
        its target, and repositories, caches and other skills are left alone."""
        import live
        home = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = home / ".nix-config" / "extras" / "skills" / "factory"
        (store / "scripts").mkdir(parents=True)
        (store / "SKILL.md").write_text("x")
        for parent in (".claude/skills", ".gemini/config/skills"):
            (home / parent).mkdir(parents=True)
            (home / parent / "factory").symlink_to(store)
        copy = home / ".codex" / "skills" / "factory" / "scripts"
        copy.mkdir(parents=True)
        (copy / "factory.py").write_text("x")
        for other in (".pi/agent/skills/review", ".cache/x/skills/factory", "Dev/skills/factory"):
            (home / other).mkdir(parents=True)
            (home / other / "SKILL.md").write_text("x")
        (home / ".agents" / "skills" / "factory").mkdir(parents=True)      # empty: not a skill
        elsewhere = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / "dotfiles"
        (elsewhere / "skills" / "factory").mkdir(parents=True)
        (elsewhere / "skills" / "factory" / "SKILL.md").write_text("x")
        (home / ".linked").symlink_to(elsewhere)                          # a symlinked dot-directory is walked
        found = dict(live.installed_factory_skills(home))
        self.assertEqual(found, {str(store): str(store), str(home / ".claude/skills/factory"): str(store),
                                 str(home / ".gemini/config/skills/factory"): str(store),
                                 str(home / ".codex/skills/factory"): str(home / ".codex/skills/factory"),
                                 str(home / ".linked/skills/factory"): str((elsewhere / "skills/factory").resolve())})
        self.assertEqual(set(dict(live.installed_factory_skills(home, exclude=(store,)))),
                         {str(home / ".codex/skills/factory"), str(home / ".linked/skills/factory")})
        codex = home / ".codex" / "skills" / "factory"
        self.assertEqual(live.skills_off("codex", [(str(codex), str(codex))])[1],
                         'skills.config=[{path="' + str(codex) + '/SKILL.md",enabled=false}]')   # Codex disables it too

    def test_an_installed_factory_seen_fails_the_case(self):
        import live
        run = live.Qualification("real")
        run.row(2, "idle-report", "member", "omp", "pass", "x")
        with patch.dict(live.EVIDENCE, {"teams": [], "installed_factory_seen": ["t2 screen: ~/.codex/x"]}):
            live._file_evidence(run, 0)
        self.assertEqual(run.data["rows"][0]["status"], "fail")
        self.assertIn("installed Factory script", run.data["rows"][0]["reason"])

    def test_installed_factory_paths_are_found_in_screens_and_qa_transcripts_only(self):
        """The owner's after-the-fact check: an installed copy's scripts/factory.py, by its path, its target or
        with ~, in a terminal's screen (even wrapped) or in a Claude Code or Codex transcript of a QA folder."""
        import live
        home = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"HOME": str(home), "CODEX_HOME": str(home / ".codex")}))
        installed = [(str(home / ".codex/skills/factory"), "/store/factory")]
        self.assertIn("~/.codex/skills/factory/scripts/factory.py", live.installed_needles(installed))
        root = home / "qa-run"
        claude = home / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(root / "work"))
        claude.mkdir(parents=True)
        (claude / "a.jsonl").write_text(json.dumps({"type": "tool_use", "id": "u1", "name": "Bash", "input": {
            "command": "python3 /store/factory/scripts/factory.py wait"}}) + "\n"         # run: a shell call's command
                                        + json.dumps({"type": "tool_result", "tool_use_id": "u1", "content": "ok"})
                                        + "\n")
        other = home / ".claude" / "projects" / "-home-owner-project"
        other.mkdir(parents=True)
        (other / "b.jsonl").write_text('{"cmd": "python3 /store/factory/scripts/factory.py say"}\n')
        day = home / ".codex" / "sessions" / time.strftime("%Y/%m/%d")
        day.mkdir(parents=True)
        (day / "rollout-1.jsonl").write_text(json.dumps({"payload": {"cwd": str(root / "work")}}) + "\n"
                                             + '{"x": "cat ~/.codex/skills/factory/scripts/factory.py"}\n')
        (day / "rollout-2.jsonl").write_text(json.dumps({"payload": {"cwd": "/elsewhere"}}) + "\n"
                                             + '{"x": "/store/factory/scripts/factory.py"}\n')
        self.assertEqual(sorted(p.name for p in live.qa_transcripts([root])), ["a.jsonl", "rollout-1.jsonl"])
        screens = {"t1": "$ python3 /store/fac\ntory/scripts/factory.py status\n", "t2": "nothing here\n"}
        core = live.Core.__new__(live.Core)
        core.installed = installed
        core.rpc = lambda method, params: ({"terminals": [{"address": t} for t in screens]} if method == "terminal.list"
                                           else {"text": screens[params["terminal"]]})
        seen = core.installed_seen([root], lambda record: {"t1": "agy"}.get(record["address"]))
        self.assertEqual(len(seen), 3)
        self.assertEqual(seen[0], ("claude", "a.jsonl: ran /store/factory/scripts/factory.py", True))   # runs first
        self.assertIn(("agy", "t1 screen: /store/factory/scripts/factory.py", False), seen)
        self.assertIn(("codex", "rollout-1.jsonl: ~/.codex/skills/factory/scripts/factory.py", False), seen)
        self.assertFalse(any("t2" in s or "b.jsonl" in s or "rollout-2" in s for _, s, _ in seen))
        failed, observed = live.split_seen(seen)
        self.assertEqual(failed, ["a.jsonl: ran /store/factory/scripts/factory.py"])   # only the run fails
        self.assertEqual(observed, ["codex: rollout-1.jsonl: ~/.codex/skills/factory/scripts/factory.py",
                                    "agy: t1 screen: /store/factory/scripts/factory.py"])

    def test_only_an_invocation_with_a_result_runs_a_script(self):
        """@architect-2 and @lead-dev at daa3b35: a path as an argument, in a comment, after a redirect or in a call
        with no result was not run; a python script operand or the program itself, in any simple command or a
        sh -c script, was."""
        import live
        script = "/home/o/.codex/skills/factory/scripts/factory.py"
        for command in (f"ls -l {script}", f"cat {script}", f"rg --files / | rg {shlex.quote(script)}",
                        f"echo hi # python3 {script} up", f"echo x > {script}", f"python3 -c 'print(1)' {script}",
                        f"grep -n say {script}"):
            with self.subTest(command=command):
                self.assertNotIn(script, live.invoked(command))
        for command in (f"python3 {script} status", f"python3 '{script}' up lead-dev", f"{script} inbox",
                        f"cd /tmp && PYTHONPATH=x python3 -u {script} say", f"env A=1 python3.13 {script} up",
                        f"bash -lc 'python3 {script} status'", f"bash -lc python3 {script} status",
                        f"echo a; python3 {script} down\npython3 x.py"):
            with self.subTest(command=command):
                self.assertIn(script, live.invoked(command))
        home = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"HOME": str(home), "CODEX_HOME": str(home / ".codex")}))
        root = home / "qa-run"
        day = home / ".codex" / "sessions" / time.strftime("%Y/%m/%d")
        day.mkdir(parents=True)
        installed = str(home / ".codex/skills/factory/scripts/factory.py")
        core = live.Core.__new__(live.Core)
        core.installed = [(str(home / ".codex/skills/factory"), str(home / ".codex/skills/factory"))]
        core.rpc = lambda method, params: {"terminals": []} if method == "terminal.list" else {"text": ""}

        def transcript(*calls):
            lines = [{"payload": {"cwd": str(root / "work")}}]
            for n, (cmd, output) in enumerate(calls):
                lines.append({"type": "function_call", "name": "exec_command", "call_id": f"c{n}",
                              "arguments": json.dumps({"cmd": cmd})})
                if output is not None:
                    lines.append({"type": "function_call_output", "call_id": f"c{n}", "output": output})
            (day / "rollout-1.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))
            return [run for _, _, run in core.installed_seen([root])]
        self.assertEqual(transcript((f"ls -l {installed}", "-rw-r--r-- 1 o o 9 factory.py")), [False])
        self.assertEqual(transcript((f"python3 {installed} status", None)), [False])        # called, no result
        self.assertEqual(transcript((f"python3 {installed} status", "Exit code: 2\nno team")), [True])   # it ran
        self.assertEqual(transcript((f"python3 '{installed}' up lead-dev", "Exit code: 0\nok")), [True])
        # @architect-2 at fd65f71: a here-document's body is data, and a commented code-mode call ran nothing
        self.assertEqual(transcript((f"cat <<'EOF'\npython3 {installed} status\nEOF", "python3 ... status")), [False])
        self.assertIn(script, live.invoked(f"cat <<EOF\nx\nEOF\npython3 {script} status"))        # after it, a run
        commented = {"type": "custom_tool_call", "call_id": "k1", "input": (
            f'// await tools.exec_command({{cmd:"python3 {installed} status"}});\ntext("nothing executed")')}
        direct = {"type": "custom_tool_call", "call_id": "k1", "input": (
            f'const r = await tools.exec_command({{cmd:"python3 {installed} status"}});\ntext(r.output)')}
        output = {"type": "custom_tool_call_output", "call_id": "k1", "output": "nothing executed"}
        wrapped = {"type": "custom_tool_call", "call_id": "k1", "input": (     # Codex's own (codex-op-2, c34561b)
            f'text(await tools.exec_command({{cmd:"python3 {installed} status"}}))\n')}
        for node, expected in ((commented, [False]), (direct, [True]), (wrapped, [True])):
            lines = [{"payload": {"cwd": str(root / "work")}}, node, output]
            (day / "rollout-1.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))
            with self.subTest(code=node["input"][:12]):
                self.assertEqual([run for _, _, run in core.installed_seen([root])], expected)

    def test_opencode_outputs_come_from_its_shell_folder_for_the_checkout(self):
        """@operator (Phase 10): OpenCode keeps each shell call's output under shell/<the checkout's root commit>;
        the database holding the commands is not opened, so the outputs are read unpaired, oldest first."""
        import live
        home = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"HOME": str(home)}))
        work = home / "work"
        work.mkdir()
        git = ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "root"], check=True)
        root = subprocess.run([*git, "rev-list", "--max-parents=0", "HEAD"], capture_output=True, text=True,
                              check=True).stdout.strip()
        folder = home / ".local/share/opencode/shell" / root
        folder.mkdir(parents=True)
        for n, text in enumerate(("factory abc (x), hc 0.1.20\nMember ...\n@lead-dev", "no messages for @operator\n")):
            path = folder / f"sh_{n}.out"
            path.write_text(text)
            os.utime(path, (1000 + n, 1000 + n))
        (home / ".local/share/opencode/shell/other").mkdir()
        (home / ".local/share/opencode/shell/other/sh_9.out").write_text("another project")
        self.assertEqual(live.opencode_outputs(work), ["factory abc (x), hc 0.1.20\nMember ...\n@lead-dev",
                                                       "no messages for @operator\n"])
        self.assertEqual(live.opencode_outputs(home / "missing"), [])

    def test_a_search_that_lists_an_installed_script_is_only_observed(self):
        """@operator (#173 pi member case 8 at a198b9c): the Codex peer's rg --files listed the installed v1
        script, which it never ran. A path in a shell call's output is an observation; in its command, a failure."""
        import live
        home = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"HOME": str(home), "CODEX_HOME": str(home / ".codex")}))
        script = str(home / ".codex/skills/factory/scripts/factory.py")
        root = home / "qa-run"
        day = home / ".codex" / "sessions" / time.strftime("%Y/%m/%d")
        day.mkdir(parents=True)
        search = [{"payload": {"cwd": str(root / "work")}},
                  {"type": "function_call", "name": "exec_command", "call_id": "c1",
                   "arguments": json.dumps({"cmd": "rg --files / | rg factory.py"})},
                  {"type": "function_call_output", "call_id": "c1", "output": script + "\n"}]
        rollout = day / "rollout-1.jsonl"
        rollout.write_text("".join(json.dumps(line) + "\n" for line in search))
        core = live.Core.__new__(live.Core)
        core.installed = [(str(home / ".codex/skills/factory"), str(home / ".codex/skills/factory"))]
        core.rpc = lambda method, params: {"terminals": []} if method == "terminal.list" else {"text": ""}
        seen = core.installed_seen([root])
        self.assertEqual([(h, run) for h, _, run in seen], [("codex", False)])
        self.assertEqual(live.split_seen(seen)[0], [])
        run = {"type": "function_call", "name": "exec_command", "call_id": "c2",
               "arguments": json.dumps({"cmd": f"python3 {script} up lead-dev"})}
        result = {"type": "function_call_output", "call_id": "c2", "output": "Exit code: 0"}
        rollout.write_text(rollout.read_text() + json.dumps(run) + "\n" + json.dumps(result) + "\n")
        self.assertEqual(len(live.split_seen(core.installed_seen([root]))[0]), 1)       # now it ran: a failure
        core.installed = []
        self.assertEqual(core.installed_seen([root]), [])

    def test_a_login_check_where_an_installed_factory_appears_fails(self):
        import live
        self.enterContext(patch.object(live, "harness_version", return_value="1.0"))
        self.enterContext(patch.object(live.Core, "start", lambda core: None))
        self.enterContext(patch.object(live.Core, "stop", lambda core: None))
        self.enterContext(patch.object(live.tempfile, "gettempdir",
                                       return_value=self.enterContext(tempfile.TemporaryDirectory())))
        seen = [("codex", "a.jsonl: ran /store/factory/scripts/factory.py", True)]
        with patch.object(live.Core, "installed_seen", lambda core, roots, harness_of: seen):
            result = live.harness_check("LC-6", ["sh"], lambda qa, result: result.update(result="pass"))
        self.assertEqual(result["result"], "fail: an installed Factory script was run in a QA transcript")
        observed_only = [("agy", "t1 screen: x", False)]
        with patch.object(live.Core, "installed_seen", lambda core, roots, harness_of: observed_only):
            result = live.harness_check("LC-12", ["sh"], lambda qa, result: result.update(result="pass"))
        self.assertEqual((result["result"], result["installed_factory_observed"]), ("pass", ["agy: t1 screen: x"]))
        with patch.object(live.Core, "installed_seen", lambda core, roots, harness_of: []):
            result = live.harness_check("LC-6", ["sh"], lambda qa, result: result.update(result="pass"))
        self.assertEqual(result["result"], "pass")

    def test_an_e2e_run_where_an_installed_factory_appears_fails(self):
        import e2e
        result = {"status": "pass"}
        self.assertFalse(e2e.installed_verdict(result, [], []))
        self.assertEqual(result, {"status": "pass"})
        self.assertFalse(e2e.installed_verdict(result, [], ["opencode: t3 screen: x"]))
        self.assertEqual((result["status"], result["installed_factory_observed"]), ("pass", ["opencode: t3 screen: x"]))
        self.assertTrue(e2e.installed_verdict(result, ["t1 screen: x"]))
        self.assertEqual(result["status"], "fail")
        self.assertIn("installed Factory script", result["detail"])

    def test_qa_agents_get_each_harness_s_switch_for_user_skills(self):
        """The owner's decision: discovery off where a launch switch exists; none for OpenCode and agy."""
        import live
        installed = [("/home/o/.codex/skills/factory", "/store/factory")]
        self.assertEqual(live.skills_off("pi", installed), ["--no-skills"])
        self.assertEqual(live.skills_off("omp", installed), ["--no-skills"])
        self.assertEqual(live.skills_off("claude", installed), ["--disable-slash-commands"])
        flag, value = live.skills_off("codex", installed)
        self.assertEqual(flag, "-c")
        self.assertEqual(tomllib.loads(value)["skills"]["config"],
                         [{"path": "/home/o/.codex/skills/factory/SKILL.md", "enabled": False},
                          {"path": "/store/factory/SKILL.md", "enabled": False}])
        self.assertEqual(live.skills_off("codex", []), [])
        self.assertEqual((live.skills_off("opencode", installed), live.skills_off("agy", installed)), ([], []))
        self.assertEqual(set(live.SKILLS_SWITCH), {"claude", "codex", "pi", "omp"})
        # case 6 needs Claude Code's /clear, which the switch turns off (pilot at 0748216): exempt, and observed
        self.assertEqual(live.skills_off("claude", installed, exempt=("claude",)), [])
        self.assertEqual(live.skills_off("codex", installed, exempt=("claude",))[0], "-c")
        seen = [("claude", "a: ran x", True), ("codex", "b: ran y", True), ("codex", "t1 screen: z", False)]
        self.assertEqual(live.split_seen(seen, exempt=("claude",)), (["b: ran y"], ["claude: a: ran x",
                                                                                  "codex: t1 screen: z"]))
        self.assertEqual(live.split_seen(seen), (["a: ran x", "b: ran y"], ["codex: t1 screen: z"]))

    def test_restart_waits_for_the_shell_prompt(self):
        """claude-op-8 at 7a90602: a harness clears its status before it has exited, and a restart typed then is
        lost. The real restart types only at the pane's own prompt, and says so when the prompt never returns."""
        import live
        screens = {"t1": "Resume this session with: claude --resume x\n"}

        class QA:
            def rpc(self, method, params, timeout=None):
                if method == "terminal.read":
                    return {"text": screens[params["terminal"]]}
                sent.append(params["text"])
                return {}

        sent = []
        self.assertFalse(live.shell_prompt(QA(), "t1"))
        screens["t1"] += "qa$ \n\n"
        self.assertTrue(live.shell_prompt(QA(), "t1"))
        adapter = live.RealAdapter.__new__(live.RealAdapter)
        screens["t1"] = "  esc to interrupt\n"
        adapter.team = types.SimpleNamespace(operator_command="claude --model m", until=lambda p, t: p(),
                                             send=lambda t, text: sent.append(text))
        self.assertFalse(adapter.restart(QA(), "t1"))
        self.assertEqual(sent, [])

    def test_each_operator_starts_from_factory_s_own_builder_with_the_skills_switch_first(self):
        """phase_10.md §1: the skills switch right after the executable, then the harness's own model form and full
        preset; OpenCode's model in its terminal env, agy trusting the operator's own folder for the session only;
        no member instructions; a case exemption and a model override honoured; argv the same for any form."""
        import live
        work = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        installed = [("/home/o/.codex/skills/factory", "/store/factory")]
        adapter = live.RealAdapter.__new__(live.RealAdapter)
        adapter.team = types.SimpleNamespace(qa=types.SimpleNamespace(installed=installed), skills_exempt=(),
                                             script=live.ROOT / "skill/scripts/factory.py", work=work)
        self.enterContext(patch.object(live.shutil, "which", lambda name, *a, **k: f"/bin/{name}"))
        self.enterContext(patch.object(adapter, "model", lambda harness: f"{harness}-model", create=True))
        launches = {h: adapter.operator_launch(h) for h in live.QUALIFY_HARNESSES}
        self.assertEqual(launches["claude"][0][:2], ["/bin/claude", "--disable-slash-commands"])
        self.assertEqual(launches["codex"][0][1], "-c")
        for h in ("pi", "omp"):
            argv = launches[h][0]
            self.assertEqual(argv[:4], [f"/bin/{h}", "--no-skills", "--model", f"{h}-model"])
            self.assertNotIn("--append-system-prompt", argv)
            self.assertNotIn("--name", argv)
        self.assertEqual(launches["omp"][0][-2:], ["--approval-mode", "yolo"])
        argv, env = launches["opencode"]
        self.assertEqual(argv[:2], ["/bin/opencode", "--standalone"])
        self.assertEqual(json.loads(env["OPENCODE_CONFIG_CONTENT"])["model"].split("#")[0], "opencode-model")
        argv, env = launches["agy"]
        self.assertEqual((argv[:3], env), (["/bin/agy", "--model", "agy-model-high"], {}))
        settings = json.loads(argv[argv.index("--settings") + 1])
        self.assertEqual(settings["trustedWorkspaces"], [str(work)])
        self.assertEqual(adapter.operator_argv("pi"), launches["pi"][0])            # argv-only callers
        self.assertEqual(adapter.operator_launch("pi", "openai-codex/x")[0][3], "openai-codex/x")
        for h, (argv, env) in launches.items():      # #329: the operator keeps its question tool on every harness
            self.assertFalse({"--disallowedTools", "AskUserQuestion"} & set(argv), h)
            self.assertNotIn("AskUserQuestion", json.dumps(env), h)
            self.assertNotIn("request_user_input", json.dumps([argv, env]), h)      # the Codex member's pointer
        adapter.team.skills_exempt = ("claude",)
        self.assertEqual(adapter.operator_launch("claude")[0][:2], ["/bin/claude", "--model"])
        self.assertEqual(live.operator_model_selected("agy", "gemini-4-neon"), "gemini-4-neon-high")   # the evidence
        self.assertEqual(live.operator_model_selected("pi", "openai-codex/x"), "openai-codex/x")

    def test_a_real_member_is_asked_to_block_by_the_owner_in_its_own_pane(self):
        """#329: a member uses its question tool only when the user asks in its pane, so QA-059's request is typed
        there. Fake agents and an operator subject keep the say."""
        import live
        typed, said = [], []
        view = types.SimpleNamespace(keys=lambda *k: typed.append(("keys", *k)),
                                     type=lambda t: typed.append(("type", t)),
                                     focus=lambda pane: typed.append(("focus", pane)))
        team = types.SimpleNamespace(real=True, call=lambda *a, **k: said.append(a))
        with patch.object(live.time, "sleep", lambda s: None):
            live._ask(team, "member", "ask me", view)
            self.assertEqual((typed[-3:], said), ([("focus", "@lead-dev"), ("type", "ask me"), ("keys", "enter")], []))
            team.real = False
            live._ask(team, "member", "ask me", view)
            live._ask(types.SimpleNamespace(real=True, call=team.call), "member", "ask me")
        self.assertEqual(said, [("say", "lead-dev", "ask me")] * 2)
        self.assertIn("_ask(team, role, request, view)",                              # QA-059's case passes the view
                      inspect.getsource(live._case_7_pending_restart))
        request = live.RealAdapter.blocked_request(None)
        self.assertRegex(request, r"\A[A-Za-z0-9 ,.'/-]+\Z")      # what rodeo can type key by key

    def test_each_member_is_blocked_the_way_its_harness_allows(self):
        """#347, QA-100: a real Claude Code member has no question tool (#329), so cases 5 and 11 send it an rm whose
        target is a command substitution, which Claude Code asks about even at full. Any other real member is asked
        by the owner in its own pane, and a fake one by say. An operator's peer in case 5 is omp. The owner's Enter
        is skipped once Claude Code has denied the prompt by itself."""
        import live
        typed = []
        view = types.SimpleNamespace(keys=lambda *k: typed.append(("keys", *k)),
                                     type=lambda t: typed.append(("type", t)),
                                     focus=lambda pane: typed.append(("focus", pane)))
        states = []

        def team_of(harness, real=True):
            calls = []
            adapter = live.RealAdapter(None) if real else live.FixtureAdapter(None)
            return types.SimpleNamespace(real=real, members={"lead-dev": harness}, adapter=adapter,
                                         state=lambda term: states[0], receipt=lambda name: pathlib.Path("/r/prompt"),
                                         get=lambda term: {"status": {"state": states[0]}, "turn": 0},
                                         call=lambda *a, **k: calls.append(a) or (0, "message 4"),
                                         until=lambda predicate, timeout: predicate()), calls
        request = live.RealAdapter(None).permission_request(pathlib.Path("/r/prompt"), "tok")
        self.assertIn(' rm -rf "$(mktemp -d)" && echo tok >> /r/prompt ', request)
        self.assertNotIn("sh -c", request)                  # the sh -c form ran without a prompt at full (2ff01f8)

        with patch.object(live.time, "sleep", lambda s: None):
            team, calls = team_of("claude")
            live._block(team, view)
            self.assertEqual((len(calls), typed), (1, []))
            self.assertEqual(calls[0][:2], ("say", "lead-dev"))
            self.assertIn('rm -rf "$(mktemp -d)" && echo ', calls[0][2])
            for harness in ("agy", "omp", "opencode", "pi", "codex"):
                team, calls = team_of(harness)
                live._block(team, view)
                request = live.RealAdapter(None).blocked_request(harness, in_pane=True)
                self.assertEqual((calls, typed[-2:]), ([], [("type", request), ("keys", "enter")]), harness)
            team, calls = team_of("claude", real=False)
            live._block(team, view)
            self.assertEqual(calls, [("say", "lead-dev", "FAKE: blocks_once")])

            typed.clear()
            team, calls = team_of("claude")
            states[:] = ["blocked"]
            how, answer = live._held_member(team, view, "t3", "claude")
            self.assertEqual((how, [c[:2] for c in calls]), ("blocked", [("say", "lead-dev")]))
            states[:] = ["idle"]                             # Claude Code denied it by itself after two minutes
            with self.assertRaisesRegex(live.NotRun, "timed out before the hold ended"):
                answer()
            self.assertEqual(typed, [("focus", "@lead-dev")])            # no key
            states[:] = ["blocked"]
            typed.clear()
            answer()
            self.assertEqual(typed, [("focus", "@lead-dev"), ("keys", "enter")])
            typed.clear()                                    # denied while the owner's focus moves: no key
            lapsing = types.SimpleNamespace(keys=view.keys, focus=lambda pane: states.__setitem__(0, "idle"))
            how, answer = live._held_member(team, lapsing, "t3", "claude")
            with self.assertRaisesRegex(live.NotRun, "timed out before the hold ended"):
                answer()
            self.assertEqual(typed, [])
            team, calls = team_of("agy")
            states[:] = ["blocked"]
            how, answer = live._held_member(team, view, "t3", "agy")
            states[:] = ["idle"]
            typed.clear()
            answer()                                         # only Claude Code's prompt times out
            self.assertEqual((how, typed), ("blocked", [("focus", "@lead-dev"), ("keys", "enter")]))
        self.assertIn("_until_blocked(team, member, lambda: _block(team, view), 300)", inspect.getsource(live.case_5))
        self.assertIn("_prompt_lapsed(team, member)", inspect.getsource(live.case_5))
        self.assertIn("answer_by = time.monotonic() + ANSWER_WITHIN", inspect.getsource(live.case_5))
        self.assertLess(live.ANSWER_WITHIN + 15, 120)       # the answer lands before the two-minute denial

        # Case 5: Claude Code denies the prompt, the queue drains and the action writes its receipt. The owner's Enter
        # is not pressed, and the trial is not_run rather than judged as typed while blocked.
        with tempfile.TemporaryDirectory() as directory, patch.object(live.time, "sleep", lambda s: None):
            rows, run = [], types.SimpleNamespace(row=lambda *a, **k: rows.append((a, k)))
            seen = iter(["blocked", "blocked"])    # the turn before the request, then blocked

            def call(*a, **k):
                if a[0] == "say" and "mktemp" not in a[2]:
                    (pathlib.Path(directory) / "blocked").write_text("acted after the denial\n")
                return 0, "message 4\n"
            class Team(types.SimpleNamespace):
                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False
            team = Team(real=True, members={"lead-dev": "claude"}, adapter=live.RealAdapter(None),
                        member=lambda name: "t3", call=call, state=lambda term: next(seen, "idle"),
                        get=lambda term: {"status": {"state": next(seen, "idle")}, "turn": 0},
                        receipt=lambda name: pathlib.Path(directory) / name, until=lambda predicate, timeout: predicate())
            box = types.SimpleNamespace(msgs={}, outcome=lambda ident, name: {"o": "queued", "why": "blocked"})
            log = types.SimpleNamespace(read_box=lambda: ([], box))
            typed.clear()
            with patch.object(live, "_team_for", return_value=(team, None)), \
                    patch.object(live, "_up", return_value=True), patch.object(live, "_rodeo", return_value=view), \
                    patch.object(live, "factory_log", return_value=log):
                live.case_5(run, "member", "claude", live.RealAdapter)
        self.assertEqual(rows, [((5, "blocked", "member", "claude", "not_run", "a blocked member"),
                                 {"reason": "the prompt timed out before the owner answered (last idle)"})])
        self.assertNotIn(("keys", "enter"), typed)

        class Started(Exception):
            pass
        with patch.object(live, "_team_for", side_effect=Started) as team_for:
            for role in ("member", "operator"):
                with self.assertRaises(Started):
                    live.case_5(None, role, "claude", live.RealAdapter)
        self.assertEqual([c.kwargs["peer"] for c in team_for.call_args_list], [None, "omp"])  # omp blocks (QA-059)

    def test_a_member_that_answers_without_blocking_is_asked_once_more(self):
        """QA-059 at ec38079: omp 19.4.7 and 19.4.8 answered the owner's request in text and settled, so the row was
        not_run. omp is told its ask tool's name and, in its own pane, that the user is asking; a subject that ends a
        turn without blocking is asked once more, and the not_run keeps the QA terminal's last screen lines."""
        import live
        adapter = live.RealAdapter(None)
        typed = adapter.blocked_request("omp", in_pane=True)
        self.assertIn("Call your ask tool now", typed)
        self.assertIn("I am the user, typing this in your own pane", typed)
        self.assertIn("which colour I prefer, red or blue", typed)   # about no task: no stand-by from the operator
        self.assertRegex(typed, r"\A[A-Za-z0-9 ,.'/-]+\Z")      # what rodeo can type key by key
        said = adapter.blocked_request("omp")                   # an omp operator gets it from a member's say
        self.assertIn("ask tool", said)
        self.assertNotIn("pane", said)
        for harness in (None, "codex", "pi", "agy", "opencode"):
            self.assertEqual(adapter.blocked_request(harness, in_pane=True), adapter.blocked_request(None), harness)
        self.assertEqual(live.FixtureAdapter(None).blocked_request("omp", in_pane=True), "FAKE: blocks_once")

        def team_of(*records):
            """Each record is one terminal.get: (state, turn); the last repeats. until polls five times."""
            seen, asks = iter(records), []

            def get(term):
                state, turn = next(seen, records[-1])
                return {"status": {"state": state}, "turn": turn}

            def until(predicate, timeout):
                return next((v for v in (predicate() for _ in range(5)) if v), None)
            return types.SimpleNamespace(get=get, until=until), asks

        for records, result, count in (
                ((("done", 3), ("blocked", 4)), 1, 1),                          # blocked at once
                ((("done", 3), ("done", 3), ("blocked", 4)), 1, 1),             # the old turn's done is not settling
                ((("done", 3), ("working", 3), ("done", 4), ("done", 4), ("blocked", 5)), 2, 2),   # answered in text
                ((("done", 3), ("done", 4), ("done", 4), ("idle", 5)), None, 2),                  # twice: not_run
                ((("idle", 3), ("working", 3)), None, 1)):                      # still working at the timeout
            team, asks = team_of(*records)
            self.assertEqual(live._until_blocked(team, "t3", lambda asks=asks: asks.append(1), 300), result, records)
            self.assertEqual(len(asks), count, records)

        screen = "\n".join([f"line {i}" for i in range(14)] + ["", "x" * 500, "   ", "last"])
        qa = types.SimpleNamespace(rpc=lambda method, params: {"text": screen})
        tail = live._screen_tail(types.SimpleNamespace(qa=qa), "t3")
        self.assertEqual((len(tail), tail[-1], len(tail[-2]), tail[0]), (10, "last", 200, "line 6"))

        def gone(method, params):
            raise live.HcError({"message": "no such terminal", "data": {"kind": "not_found"}})
        self.assertEqual(live._screen_tail(types.SimpleNamespace(qa=types.SimpleNamespace(rpc=gone)), "t3"),
                         ["unreadable: not_found: no such terminal"])

        # Case 7: an omp member that settles twice without blocking leaves a not_run with its screen, asked twice in
        # its own pane with the omp wording.
        class Team(types.SimpleNamespace):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False
        rows, asked = [], []
        team = Team(real=True, adapter=adapter, qa=qa, state=lambda term: "done", **vars(team_of(
            ("done", 3), ("done", 4), ("done", 4), ("done", 5))[0]))
        run = types.SimpleNamespace(row=lambda *a, **k: rows.append((a, k)))
        with patch.object(live, "_team_for", return_value=(team, None)), patch.object(live, "_up", return_value=True), \
                patch.object(live, "_rodeo", return_value="view"), patch.object(live, "_subject", return_value="t3"), \
                patch.object(live, "_ask", side_effect=lambda *a: asked.append(a)):
            live._case_7_pending_restart(run, "member", "omp", live.RealAdapter)
        self.assertEqual(asked, [(team, "member", typed, "view")] * 2)
        (args, kwargs), = rows
        self.assertEqual(args[:5], (7, "pending-restart", "member", "omp", "not_run"))
        self.assertEqual(kwargs["reason"], "the lead-dev never reported blocked, asked again if it settled (last done)")
        self.assertEqual(kwargs["proof"], {"screen_tail": tail})

    def test_a_long_message_asks_for_its_steps_and_one_reply(self):
        """QA-089 at 611b924: the multiline message held three act_appends, each asking for a reply, and the omp member
        did the first and replied done (order [0]). Its markers are now numbered steps of one task, and only the
        last step asks for a reply; the fixture keeps one ACT line per marker."""
        import live
        path, toks = pathlib.Path("/w/receipt.txt"), ["ZQAAAAAAAA", "ZQBBBBBBBB", "ZQCCCCCCCC"]
        steps = live.RealAdapter(None).act_append_steps(path, toks)
        self.assertEqual(len(steps), 3)
        for i, (step, tok) in enumerate(zip(steps, toks), 1):
            self.assertTrue(step.startswith(f"Step {i} of 3 in this message: "), step)
            self.assertEqual((step.count(tok), step.count(str(path))), (1, 1), step)
            self.assertEqual([t for t in toks if t in step], [tok])
        self.assertEqual(["reply with the single word done" in s for s in steps], [False, False, True])
        self.assertEqual(["Don't reply yet" in s for s in steps], [True, True, False])
        self.assertEqual(live.RealAdapter(None).act_append_steps(path, toks[:1])[0].count("reply with"), 1)
        fixture = live.FixtureAdapter(None)
        self.assertEqual(fixture.act_append_steps(path, toks), [fixture.act_append(path, t) for t in toks])
        source = inspect.getsource(live._case_7_main)
        self.assertIn("steps = team.adapter.act_append_steps(receipt2, marks)", source)
        self.assertIn('"\\n".join([steps[0], filler, steps[1], filler, steps[2]])', source)
        self.assertNotIn("act_append(receipt2", source)

    def test_another_agents_message_with_the_queued_work_leaves_the_restart_row_not_run(self):
        """QA-059 at 0c24285: the QA operator's own stand-by reached the omp member in one input with both queued
        act_appends, and neither was done. Factory's part held, so a shortfall is not_run when each stored ID left
        undone had such a say delivered in its own input; one queued, dropped, delivered in another input or sharing
        only a done ID's input counts for nothing. A pass still needs each stored ID acted on once, and a broken hold
        or a repeat is still a fail."""
        import live
        def msg(sender, to, kind="say"):
            return {"from": sender, "to": to, "kind": kind}
        msgs = {1: msg("operator", ["lead-dev"], "brief"), 2: msg("lead-dev", ["operator"]),
                3: msg("factory", ["operator"], "note"), 4: msg("operator", ["lead-dev"]),
                5: msg("operator", ["lead-dev"]),
                6: msg("operator", ["lead-dev"]),                      # the stand-by, in the work's input
                7: msg("operator", ["lead-dev"]),                      # queued, never delivered
                8: msg("operator", ["lead-dev"]),                      # dropped
                9: msg("operator", ["lead-dev"]),                      # delivered after the work, in a later input
                10: msg("operator", ["lead-dev"]),                     # the same turn number on another terminal
                11: msg("factory", ["lead-dev"], "note"),              # not a say
                12: msg("lead-dev", ["operator"])}                     # to someone else
        delivered = {"o": "delivered", "term": "t3", "turn": 4}
        outcomes = {(4, "lead-dev"): delivered, (5, "lead-dev"): delivered, (6, "lead-dev"): delivered,
                    (7, "lead-dev"): {"o": "queued", "why": "blocked"},
                    (8, "lead-dev"): {"o": "dropped", "term": "t3", "turn": 4},
                    (9, "lead-dev"): {**delivered, "turn": 5}, (10, "lead-dev"): {**delivered, "term": "t5"},
                    (11, "lead-dev"): delivered, (12, "operator"): {**delivered, "term": "t1"}}
        box = types.SimpleNamespace(msgs=msgs, outcome=lambda ident, to: outcomes.get((ident, to),
                                                                                    {"o": "queued", "why": "waiting"}))
        self.assertEqual(live._interjections(box, "lead-dev", [4, 5]), [[6], [6]])      # QA-059's one input
        self.assertEqual(live._interjections(box, "lead-dev", [5]), [[4, 6]])           # any foreign say in it
        self.assertEqual(live._interjections(box, "lead-dev", [4, None]), [[5, 6], []])  # one never stored
        outcomes[(5, "lead-dev")] = {**delivered, "turn": 5}                             # #5 in its own input
        self.assertEqual(live._interjections(box, "lead-dev", [4, 5]), [[6], [9]])
        outcomes[(6, "lead-dev")] = {**delivered, "turn": 6}
        outcomes[(9, "lead-dev")] = {**delivered, "turn": 6}
        self.assertEqual(live._interjections(box, "lead-dev", [4, 5]), [[], []])        # later inputs: nothing
        outcomes[(4, "lead-dev")] = outcomes[(5, "lead-dev")] = {"o": "queued", "why": "blocked"}
        self.assertEqual(live._interjections(box, "lead-dev", [4, 5]), [[], []])        # the work never delivered
        self.assertEqual(live._interjections(box, "operator", []), [])

        judge = live.judge_pending_restart
        self.assertEqual(judge(True, [1, 1], [[6], [6]]), ("pass", None))
        self.assertEqual(judge(True, [1, 1], [[], []]), ("pass", None))
        for counts, interjected in (([0, 0], [[6], [6]]),       # QA-059 at 0c24285: both undone, one shared input
                                    ([1, 0], [[], [9]]),         # only #5 undone, with a say in its own input
                                    ([0, 1], [[6], []])):        # the inverse
            status, reason = judge(True, counts, interjected)
            self.assertEqual(status, "not_run", (counts, interjected))
            self.assertIn("reached the recipient in the same input as each queued item left undone", reason)
        for held, counts, interjected in (
                (True, [1, 0], [[6], []]),                       # the say shared only the done #4's input
                (True, [0, 1], [[], [9]]),                       # the inverse
                (True, [0, 0], [[6], []]),                       # #5 undone with no say in its input
                (True, [0, 0], [[], []]), (False, [0, 0], [[6], [6]]), (True, [2, 0], [[6], [6]]),
                (False, [1, 1], [[], []])):
            self.assertEqual(judge(held, counts, interjected), ("fail", "see proof"), (held, counts, interjected))
        source = inspect.getsource(live._case_7_pending_restart)
        self.assertIn("driver = [int(m.group(1)) if m else None for m in (first, second)]", source)
        self.assertIn("interjected = _interjections(log.read_box()[1], recipient, driver)", source)
        self.assertIn('"interjected": interjected', source)
        self.assertIn("status, reason = judge_pending_restart(held, counts, interjected)", source)

    def test_the_handoff_judge_refuses_polling_and_an_earlier_note(self):
        """phase_10.md §2's negative controls: an operator that keeps working after the assignment, a quiet note
        from before it, one to another terminal or before the turn ended."""
        import live
        good = {"assignment_id": 3, "action_count": 1, "worked": True, "ended_turn": True, "operator": "t1",
                "member": "t3", "assignment_delivery": {"o": "delivered", "term": "t3"}, "member_replies": [],
                "turn_at_end": 2,
                "quiet_note": {"id": 4, "new": True, "o": "delivered", "term": "t1", "turn": 2, "after_turn_end": True}}
        self.assertEqual(live.judge_handoff(good), ("pass", None))
        note = good["quiet_note"]
        for broken, why in (({"ended_turn": False}, "kept working"), ({"quiet_note": None}, "no quiet note"),
                            ({"quiet_note": {**note, "new": False}}, "no quiet note"),
                            ({"quiet_note": {**note, "term": "t9"}}, "not delivered"),
                            ({"quiet_note": {**note, "after_turn_end": False}}, "not delivered"),
                            ({"action_count": 2}, "2 times"), ({"assignment_id": None}, "did not assign"),
                            ({"member_replies": [4]}, "member reply"),
                            ({"assignment_delivery": {"o": "delivered", "term": "t9"}}, "briefed member"),
                            ({"quiet_note": {**note, "turn": 1}}, "before the operator's turn ended")):
            status, reason = live.judge_handoff({**good, **broken})
            self.assertEqual(status, "fail", broken)
            self.assertIn(why, reason)

    def test_the_operator_terminal_gets_the_launch_argv_and_env_directly_and_through_its_shell(self):
        """@lead-dev's pairing on 14cdca1: OpenCode's model env reaches terminal.run in the direct and the shell
        form, and the shell types exactly the launch argv."""
        import live
        calls = []

        class Core:
            def __init__(self, *args, **kwargs):
                self.installed, self.bin, self.env, self.id = [], None, {}, "core"

            def rpc(self, method, params, timeout=None):
                calls.append((method, params))
                return {"address": "t1"}

            def stop(self):
                pass
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(live, "Core", Core))
        self.enterContext(patch.object(live.tempfile, "gettempdir", return_value=scratch))
        self.enterContext(patch.object(live.RealAdapter, "prepare", lambda self, harnesses: None))
        self.enterContext(patch.object(live.RealAdapter, "model", lambda self, harness: "openrouter/x/y"))
        self.enterContext(patch.object(live.shutil, "which", lambda name, *a, **k: f"/bin/{name}"))
        self.enterContext(patch.object(live.QATeam, "send", lambda self, term, text, timeout=180: calls.append(
            ("terminal.send", {"terminal": term, "text": text}))))
        for shell in (False, True):
            calls.clear()
            team = live.QATeam(live.RealAdapter, "opencode", {"lead-dev": "codex"}, operator_shell=shell)
            run = next(p for m, p in calls if m == "terminal.run")
            self.assertEqual(json.loads(run["env"]["OPENCODE_CONFIG_CONTENT"])["model"].split("#")[0], "openrouter/x/y")
            launch = team.adapter.operator_launch("opencode")[0]
            if shell:
                self.assertEqual(run["argv"][0], "bash")
                typed = next(p["text"] for m, p in calls if m == "terminal.send")
                self.assertEqual(shlex.split(typed), launch)
            else:
                self.assertEqual(run["argv"], launch)

    def test_case_1_maps_a_live_app_through_the_table(self):
        import live
        self.assertEqual([live.app_harness(a) for a in ("agy", "antigravity", "claude-code", "pi", "fake", "")],
                         ["agy", "agy", "claude", "pi", None, None])

    def test_defaults_and_scope(self):
        """Phase 10: every harness in both roles; an omitted role runs operator then member."""
        for harness in live.QUALIFY_HARNESSES:
            self.assertEqual(live.select_profiles(harness, None), [("operator", harness), ("member", harness)])
            self.assertEqual(live.select_profiles(harness, "operator"), [("operator", harness)])
            self.assertEqual(live.select_profiles(harness, "member"), [("member", harness)])
        for harness, role, why in (("vim", None, "is not one of"), ("pi", "owner", "not owner")):
            with self.assertRaisesRegex(ValueError, why):
                live.select_profiles(harness, role)

    def test_bad_choices_are_refused_before_any_core(self):
        with patch.object(live, "Core", side_effect=AssertionError("no core may start")):
            for args, why in ((("vim", "operator", None), "is not one of"), (("codex", None, [17]), "1 to 16"),
                              (("cross", "member", None), "no --role")):
                with self.subTest(args=args), self.assertRaisesRegex(ValueError, why):
                    live.qualify(*args)

    def test_the_case_rule_and_exit_precedence(self):
        run = live.Qualification("fixture")
        selected = [("member", "pi", 8)]
        for name in ("dead-member", "unconfirmed-brief"):
            run.row(8, name, "member", "pi", "pass", "x")
        run.row(8, "quit-during-hold", "member", "pi", "measured", "x", observed="late text arrived")
        self.assertEqual((run.case_status("member", "pi", 8), run.exit_code(selected)), ("pass", 0))
        partial = live.Qualification("fixture")
        partial.row(8, "dead-member", "member", "pi", "pass", "x")       # unconfirmed-brief missing
        self.assertEqual((partial.case_status("member", "pi", 8), partial.exit_code(selected)), ("not_run", 2))
        partial.row(8, "unconfirmed-brief", "member", "pi", "fail", "x", reason="retyped")
        self.assertEqual((partial.case_status("member", "pi", 8), partial.exit_code(selected)), ("fail", 1))
        mixed = selected + [("member", "pi", 9)]                          # one fails, one not run: fail wins
        self.assertEqual(partial.exit_code(mixed), 1)

    def test_a_case_stopped_late_keeps_its_earlier_failure(self):
        def case(run, role, harness, adapter_class):
            run.row(6, "resume", role, harness, "fail", "x", reason="the recalled word did not match")
            raise live.NotRun("rodeo is not installed")
        with patch.dict(live.CASE_FUNCTIONS, {6: case}), patch.object(live, "QATeam"):
            evidence, code = live.qualify("codex", "member", [6], fixture=True)
        self.assertEqual([(r["subcase"], r["status"]) for r in evidence["rows"]],
                         [("resume", "fail"), ("member-switch", "not_run")])
        self.assertEqual(code, 1)

    def test_a_changed_settings_file_withholds_the_case_passes(self):
        run = live.Qualification("real")
        run.row(1, "states", "member", "agy", "pass", "x")
        run.row(1, "startup-dialog", "member", "agy", "fail", "x", reason="r")
        with patch.dict(live.EVIDENCE, {"teams": [], "settings_changed": ["~/.gemini/antigravity-cli/settings.json"]}):
            live._file_evidence(run, 0)
        rows = {r["subcase"]: r for r in run.data["rows"]}
        self.assertEqual(rows["states"]["status"], "not_run")
        self.assertIn("settings.json", rows["states"]["reason"])
        self.assertEqual(rows["startup-dialog"]["status"], "fail")      # a failure stays a failure
        self.assertEqual(rows["startup-dialog"]["settings_changed"], ["~/.gemini/antigravity-cli/settings.json"])

    def test_a_failing_case_7_trial_does_not_stop_the_others(self):
        ran = []

        def trial(name):
            def run_it(run, role, harness, adapter_class):
                ran.append(name)
                run.row(7, name, role, harness, "pass", "x")
            return run_it

        def boom(run, role, harness, adapter_class):
            ran.append("two-senders")
            raise subprocess.TimeoutExpired("say", 120)
        run = live.Qualification("fixture")
        with patch.multiple(live, _case_7_main=lambda *a: ran.append("main"), _case_7_two_senders=boom,
                            _case_7_pending_restart=trial("pending-restart"), _case_7_upgrade=trial("upgrade"),
                            _case_7_held_quiet=trial("held-quiet")):
            live.case_7(run, "member", "codex", live.FixtureAdapter)
        self.assertEqual(ran, ["main", "two-senders", "pending-restart", "upgrade", "held-quiet"])
        rows = {r["subcase"]: (r["status"], r.get("reason") or "") for r in run.data["rows"]}
        self.assertEqual(rows["two-senders"][0], "not_run")
        self.assertIn("TimeoutExpired", rows["two-senders"][1])
        self.assertEqual({rows[n][0] for n in ("pending-restart", "upgrade", "held-quiet")}, {"pass"})

    def test_rows_need_reasons_and_stay_bounded(self):
        run = live.Qualification("real")
        for status in ("fail", "not_run"):
            with self.assertRaisesRegex(ValueError, "needs a reason"):
                run.row(1, "states", "member", "pi", status, "x")
        with self.assertRaisesRegex(ValueError, "unknown status"):
            run.row(1, "states", "member", "pi", "passed", "x")
        row = run.row(1, "states", "member", "pi", "pass", "x", observed="y" * 1000)
        self.assertEqual(len(row["observed"]), live.BOUND + 1)

    def test_a_fixture_run_says_so_and_checkpoints_each_case(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "evidence.json"
            with patch.dict(live.CASE_FUNCTIONS, clear=True):             # nothing built: not run, not pass
                evidence, code = live.qualify("codex", "member", [1, 2], str(path), fixture=True)
            self.assertEqual(evidence["mode"], "fixture")
            self.assertEqual(json.loads(path.read_text())["rows"], evidence["rows"])
            self.assertEqual(code, 2)                                     # nothing built yet: not run, not pass
            self.assertEqual(evidence["summary"], {"member codex": {1: "not_run", 2: "not_run"}})
            self.assertEqual(sorted(p.name for p in pathlib.Path(directory).iterdir()), ["evidence.json"])


@real_only
class QualifyFixtureTests(unittest.TestCase):
    """phase_8.md §5.1-2: the qualification cases on fake agents and the private real hc, no login."""

    def test_cases_2_and_9_pass_on_fake_agents_and_say_so(self):
        evidence, code = live.qualify("codex", None, [2, 9], fixture=True)
        commands = "pass" if live.RODEO else "not_run"      # the owner's first prompt goes through rodeo
        self.assertEqual((evidence["mode"], code), ("fixture", 0 if live.RODEO else 2))
        self.assertEqual(sorted((r["role"], r["subcase"], r["status"]) for r in evidence["rows"]),
                         [("member", "guarded", "pass"), ("member", "idle-report", "pass"),
                          ("operator", "guarded", "pass"), ("operator", "idle-report", commands),
                          ("operator", "operator-commands", commands), ("operator", "operator-handoff", commands)])

    @real_only
    def test_sigterm_during_a_run_stops_its_cores_and_removes_its_scratch(self):
        """@reviewer: SIGTERM during qualify must run the with-blocks and atexit cleanup, leaving no private core
        or scratch project behind."""
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, TMPDIR=tmp)
            proc = subprocess.Popen([sys.executable, str(live.ROOT / "tests" / "live.py"), "qualify", "codex",
                                     "--role", "member", "--case", "9", "--fixture"], env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                deadline = time.monotonic() + 120
                while time.monotonic() < deadline and not list(pathlib.Path(tmp).glob("factory-qa-*")):
                    time.sleep(0.2)
                self.assertTrue(list(pathlib.Path(tmp).glob("factory-qa-*")), "the run never started its team")
                time.sleep(3)
                proc.send_signal(signal.SIGTERM)
                self.assertEqual(proc.wait(timeout=90), 1)
            finally:
                if proc.poll() is None:
                    proc.kill()
            left = sorted(p.name for p in pathlib.Path(tmp).iterdir()
                          if p.name.startswith(("factory-qa-", "hc-qualify")))
            self.assertEqual(left, [])

    def test_an_echoed_token_without_the_action_fails(self):
        # The report reaches the operator with the token in it, but no action is asked for: no receipt.
        real_until = live.QATeam.until
        with patch.object(live.FixtureAdapter, "act_append", lambda self, path, tok: f"please note {tok}"), \
                patch.object(live.QATeam, "until", lambda self, predicate, timeout: real_until(self, predicate,
                                                                                               min(timeout, 15))):
            evidence, code = live.qualify("codex", "member", [2], fixture=True)
        row, = evidence["rows"]
        self.assertEqual((row["subcase"], row["status"], code), ("idle-report", "fail", 1))


class LiveToolTests(unittest.TestCase):
    @staticmethod
    def scrubber(host="local-host", user="local-user"):
        core = types.SimpleNamespace(dir="/tmp/factory-scratch-core", id="local-core-id")
        with (patch("socket.gethostname", return_value=host), patch("getpass.getuser", return_value=user),
              patch("os.path.expanduser", return_value=f"/home/{user}")):
            return live.scrubber(core)

    def test_identity_fields_redacted_by_position(self):
        scrub = self.scrubber()
        for value in ("ci", "x", "another-user", 1000):
            with self.subTest(value=value):
                raw = {"core": {"name": str(value)}, "login_session": {"user": value, "id": 42, "gui": None}}
                expected_user = 1 if isinstance(value, int) else "<user>"
                self.assertEqual(scrub(raw), {"core": {"name": "<host>"},
                                              "login_session": {"user": expected_user, "id": 1, "gui": None}})

    def test_leaks_flags_any_unredacted_identity_field(self):
        scrub = self.scrubber()
        self.assertEqual(set(scrub.leaks({"core": {"name": "ci"}, "login_session": {"user": "x", "id": 8}})),
                         {"core.name", "login_session.user", "login_session.id"})

    def test_placeholders_are_not_leaks(self):
        scrub = self.scrubber(host="host", user="user")
        raw = {"core": {"name": "host"}, "login_session": {"user": 1000, "id": 2}, "cwd": "/home/user/host"}
        masked = scrub(raw)
        self.assertEqual(masked["cwd"], "/home/<user>/<host>")
        self.assertEqual(scrub(masked), masked)
        self.assertFalse(scrub.leaks(masked))

    def test_short_names_left_alone_inside_paths(self):
        scrub = self.scrubber(host="ci", user="ci")
        self.assertEqual(scrub("/srv/ci/build"), "/srv/ci/build")
        self.assertFalse(scrub.leaks("/srv/ci/build"))

    def test_protocol_words_that_look_like_names_survive(self):
        scrub = self.scrubber(host="idle", user="live")
        payload = {"state": "live", "reason": "idle", "status": {"state": "idle"},
                   "foreground": {"name": "idle"}, "labels": {"name": "live"}}
        self.assertEqual(scrub(payload), payload)
        self.assertFalse(scrub.leaks(payload))

    def test_scrubbed_fixture_still_conforms(self):
        original = {**HC_FIXTURES["replies"]["hello"]["result"], "login_session": {"id": 51, "user": 103}}
        cleaned = self.scrubber()(original)
        self.assertEqual(cleaned["login_session"], {"id": 1, "user": 1})
        self.assertEqual(HcContract.check_result("hello", cleaned), [])


class ConstantsTests(unittest.TestCase):
    def test_version_is_sha1_of_script(self):
        self.assertEqual(factory.VERSION, hashlib.sha1(SCRIPT.read_bytes()).hexdigest()[:12])


class ConfigTests(unittest.TestCase):
    @staticmethod
    def load_config(settings):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            (root / "factory.toml").write_text(settings)
            (root / "FACTORY.md").write_text("# Factory\n")
            return factory.Config(root)

    def test_new_keys_default(self):
        cfg = self.load_config("")
        self.assertEqual((cfg.quiet_grace, cfg.ready_check, cfg.ready_every), (120, None, 300))

    def test_a_disabled_member_keeps_its_table_and_name(self):
        settings = ('[members.lead-dev]\nharness = "codex"\n'
                    '[members.lead-dev-2]\nrole = "lead-dev"\nharness = "codex"\n')
        cfg = self.load_config(settings + "disabled = true\n")
        self.assertEqual(list(cfg.members), ["lead-dev"])
        self.assertEqual(list(cfg.disabled), ["lead-dev-2"])
        self.assertEqual(cfg.team["members"]["lead-dev-2"], cfg.disabled["lead-dev-2"])
        cfg = self.load_config(settings + "disabled = false\n")
        self.assertEqual(list(cfg.members), ["lead-dev", "lead-dev-2"])
        self.assertEqual(cfg.disabled, {})
        for value in ('"true"', "1"):
            with self.subTest(value=value), self.assertRaisesRegex(SystemExit, r"member 'lead-dev-2': `disabled` must be true or false"):
                self.load_config(settings + f"disabled = {value}\n")
        with self.assertRaisesRegex(SystemExit, "not a member's name"):
            self.load_config('[operator]\nname = "lead-dev-2"\n' + settings + "disabled = true\n")
        with self.assertRaisesRegex(SystemExit, r"member 'lead-dev-2' needs `harness`"):
            self.load_config('[members.lead-dev-2]\nrole = "lead-dev"\ndisabled = true\n')

    def test_new_keys_accepted(self):
        cfg = self.load_config('quiet_grace = 30\nready_check = "printf todo"\nready_check_every = 60\n')
        self.assertEqual((cfg.quiet_grace, cfg.ready_check, cfg.ready_every), (30, "printf todo", 60))

    def test_invalid_new_keys_are_rejected(self):
        for key, values in {
            "quiet_grace": ("false", "29", "30.5", '"30"'),
            "ready_check": ('""', '"  "', "true", "30"),
            "ready_check_every": ("true", "59", "60.5", '"60"'),
        }.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaisesRegex(SystemExit, rf"factory\.toml: {key}"):
                    self.load_config(f"{key} = {value}\n")

    def test_claude_config_dir_reaches_claude_members_only(self):
        """leovct/agents#30: a factory runs its Claude members under its own account; without the key, the default."""
        members = '[members.lead-dev]\nharness = "claude"\nmodel = "claude-opus-5-5"\n[members.reviewer]\nharness = "codex"\n'
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home}):
            cfg = self.load_config('claude_config_dir = "~/.claude-perso"\n' + members)
            claude, codex = factory.plan(cfg, "lead-dev"), factory.plan(cfg, "reviewer")
            self.assertEqual(claude["claude_config_dir"], str(pathlib.Path(home).resolve() / ".claude-perso"))
            self.assertIsNone(codex["claude_config_dir"])
            _, env = factory.launch_argv(claude, pathlib.Path("/p.md"))
            self.assertEqual(env, {"CLAUDE_CONFIG_DIR": claude["claude_config_dir"]})
            with patch.object(factory.shutil, "which", return_value="/bin/claude"), \
                    self.assertRaisesRegex(factory.Problem, "no Claude config directory"):
                factory.Checker(cfg).check(claude)
        default = factory.plan(self.load_config(members), "lead-dev")
        self.assertIsNone(default["claude_config_dir"])
        self.assertNotIn("CLAUDE_CONFIG_DIR", factory.launch_argv(default, pathlib.Path("/p.md"))[1])
        relative = self.load_config('claude_config_dir = "../accounts/perso"\n' + members)
        self.assertEqual(factory.plan(relative, "lead-dev")["claude_config_dir"],
                         str((relative.root / "../accounts/perso").resolve()))
        for value in ('""', '"  "', "true", "1"):
            with self.subTest(value=value), self.assertRaisesRegex(SystemExit, r"factory\.toml: claude_config_dir"):
                self.load_config(f"claude_config_dir = {value}\n")

    def test_unknown_top_level_key_still_rejected(self):
        with self.assertRaisesRegex(SystemExit, r"unknown top-level key.*ready_checks"):
            self.load_config("ready_checks = 10\n")

    def test_current_sample_uses_default_ready_check_settings(self):
        cfg = self.load_config((factory.SKILL / "templates/factory.toml").read_text())
        self.assertEqual((cfg.quiet_grace, cfg.ready_check, cfg.ready_every), (120, None, 300))

    @staticmethod
    def files(root):
        return {str(p.relative_to(root)): ("symlink", os.readlink(p)) if p.is_symlink() else p.read_bytes()
                for p in root.rglob("*") if p.is_file() or p.is_symlink()}

    def test_dangling_links_stop_without_writes(self):
        brief = formation({"lead-dev": CATALOG_MEMBERS["lead-dev"]}, operator={"harness": "claude"})
        for name in ("FACTORY.md", "factory.toml", "factory.toml.sample"):
            with self.subTest(name=name), Env(brief) as e:
                link = e.repo / name
                link.unlink(missing_ok=True)
                target = e.root / "missing target"
                link.symlink_to(target)
                before = self.files(e.repo)
                commands = ("init",) if name == "factory.toml.sample" else ("init", "check", "up")
                for command in commands:
                    result = e.run(command, check=False)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(f"{link} is a symbolic link to a missing file", result.stderr)
                    self.assertIn("Repair or remove the link.", result.stderr)
                    self.assertEqual(self.files(e.repo), before)
                    self.assertFalse(target.exists())
                if name == "factory.toml.sample":
                    e.run("check")
                    self.assertEqual(self.files(e.repo), before)
                    self.assertFalse(target.exists())

    def test_valid_formation_link_keeps_its_target(self):
        brief = formation({"lead-dev": CATALOG_MEMBERS["lead-dev"]}, operator={"harness": "claude"})
        with Env(brief) as e:
            link = e.repo / "factory.toml"
            target = e.repo / "settings.toml"
            link.rename(target)
            link.symlink_to(target.name)
            before = self.files(e.repo)
            e.run("check")
            e.run("brief")
            self.assertEqual(self.files(e.repo), before)

    @unittest.skipUnless(GIT, "git is not installed")
    def test_parent_formation_is_a_marker_but_a_sample_is_not(self):
        for marker in ("factory.toml", "factory.toml.sample"):
            with self.subTest(marker=marker), Env(brief=None) as e:
                (e.root / "bin/git").symlink_to(GIT)
                (e.repo / marker).write_text("# parent file\n")
                nested = e.repo / "sub"
                subprocess.run([GIT, "init", "-q", str(nested)], check=True, capture_output=True)
                e.run("init", cwd=nested)
                chosen = e.repo if marker == "factory.toml" else nested
                other = nested if chosen == e.repo else e.repo
                self.assertTrue((chosen / "FACTORY.md").is_file())
                self.assertFalse((other / "FACTORY.md").exists())
                self.assertEqual((e.repo / marker).read_text(), "# parent file\n")

    def test_published_text_has_no_earlier_names(self):
        paths = [factory.SKILL / "SKILL.md", factory.SKILL / "harnesses.toml", factory.SKILL / "scripts/factory.py",
                 factory.SKILL.parent / "README.md"]
        paths.extend(factory.SKILL.parent / "docs" / name for name in ("README.md", "getting-started.md"))
        for directory in ("references", "roles", "templates", "recipes"):
            paths.extend(p for p in (factory.SKILL / directory).iterdir() if p.is_file())
        for path in paths:
            text = path.read_text()
            for name in ("TEAM.md", "team.toml", "team-brief", "a-team", "ateam.py", "ATEAM_"):
                self.assertNotIn(name, text, str(path))
        self.assertIn("name: factory\n", (factory.SKILL / "SKILL.md").read_text())
        self.assertTrue((factory.SKILL / "templates/FACTORY.md").read_text().startswith("# Factory\n"))

    def test_a_project_without_its_files_is_told_to_run_setup(self):
        """The hint names the skill's own invocation, /factory since #228."""
        directory = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        with self.assertRaises(SystemExit) as stop:
            factory.Config(directory)
        self.assertIn("Run `/factory setup`", str(stop.exception))
        self.assertNotIn("factory2", str(stop.exception))

    def test_todo_item_format(self):
        first = "- [x] (1) First\n    * verdict: approved"
        second = "- [ ] (2) Second"
        assert_todo_items(self, first + "\n\n" + second)
        assert_todo_items(self, "## Ready\n\n" + second + "\n\n## Done\n\n" + first)
        for bad in (first + "\n" + second, first + "\n\n\n" + second, second + "\n\n    * detail",
                    first + "\n  * misindented detail", first + "\n    - wrong marker",
                    "- [ ] Title", "- [ ] (0) Title", "- [ ] (2)", "- [ ] Title (2)", "- [ ](2) Title",
                    "## Ready\n\n- [ ] (1) Duplicate\n\n## Done\n\n" + first):
            with self.subTest(text=bad), self.assertRaises(AssertionError):
                assert_todo_items(self, bad)

    def test_template_is_consistent(self):
        with Env(TEMPLATE) as e:
            cfg = factory.Config(e.repo)
            for name in cfg.members:
                p = factory.plan(cfg, name)
                self.assertIn(p["harness"], factory.HARNESSES, name)
                self.assertIn(p["model"], factory.TABLE[p["harness"]]["models"], name)  # the template uses recommended models
                self.assertEqual(p["permissions"], "full")
            self.assertEqual(cfg.operator["name"], "operator")
            self.assertTrue({"harness", "model", "thinking"}.isdisjoint(cfg.operator))
            self.assertIn("tracked in `TODO.md`", cfg.body)  # where tasks live is prose in FACTORY.md, not a setting
            todo = (factory.SKILL / "templates/TODO.md").read_text().splitlines()
            self.assertEqual(todo[:2], ["TODO", "===="])
            headings = ["## Ready", "## In progress", "## Backlog", "## Done"]
            self.assertEqual([line for line in todo if line.startswith("## ")], headings)
            tasks = cfg.body.split("## Tasks\n", 1)[1].split("\n## Workflow", 1)[0]
            for heading in headings:
                self.assertIn(heading, tasks)
            self.assertNotIn(" -- ", tasks)
            example = re.search(r"```[^\n]*\n(.*?)\n```", tasks, re.S)
            self.assertIsNotNone(example)
            assert_todo_items(self, example.group(1))
            self.assertRegex(example.group(1), r"\n\n- \[ \] \([1-9][0-9]*\) [^\n]+\Z")  # the second example is title-only
            self.assertRegex(example.group(1), r"(?m)^        (?:\* |\d+\. )")
            self.assertNotIn("tracker", cfg.team)
            self.assertEqual(list(cfg.members), ["lead-dev", "reviewer"])
            self.assertEqual(cfg.members["lead-dev"]["model"], "claude-opus-5-5")
            self.assertEqual(cfg.members["reviewer"]["model"], "gpt-6-luna")
            self.assertIn("## Project", cfg.body)
        self.assertFalse(any("/" in m for m in factory.TABLE["codex"]["models"]), "Codex takes bare model names")
        for h, t in factory.TABLE.items():  # every harness has the same shape, and code to go with it
            self.assertEqual(set(t["permissions"]), set(factory.LEVELS), h)
            self.assertIn(t["prompt"], ("file", "pointer", "message"), h)
            self.assertNotIn("operator_messages", t, h)
            self.assertIn(h, factory.CODE)

    def test_operator_table_and_name(self):
        team = '[members.lead-dev]\nharness = "codex"\nmodel = "gpt-6-luna"\n'
        stock = (factory.SKILL / "templates/FACTORY.md").read_text()  # the shared brief people really get
        with Env(team_brief('[operator]\nname = "boss"\nharness = "claude"\n' + team, stock)) as e:
            brief = e.run("brief").stdout
            self.assertIn("# Team brief", brief)
            self.assertIn("The operator assigns each step", brief)  # the shared brief names the role ...
            self.assertNotIn("@operator", brief)                   # ... never one person's operator
            e.write_brief(team_brief(team, "## Workflow\n\n{operator} and {name} stay as written.\n"))
            self.assertIn("{operator} and {name} stay as written.", e.run("brief").stdout)  # FACTORY.md is sent as it is
            e.write_brief(team_brief('[operator]\nname = "boss"\nharness = "claude"\n' + team, stock))
            prompt = e.run("brief", "lead-dev").stdout
            self.assertIn("led by its operator, boss", prompt)  # roles and the member prompt follow the name
            self.assertNotIn("@operator", prompt)
            for settings, why in (('[operator]\nname = "Boss!"\n', "[operator] name 'Boss!' must be"),
                                  ('[operator]\nname = "lead-dev"\n', "not a member's name")):
                e.write_brief(team_brief(settings + team))
                result = e.run("check", check=False)
                self.assertEqual(result.returncode, 1, settings)
                self.assertIn(why, result.stderr)

    def test_unknown_top_level_keys_fail(self):
        for key in ("name", "harness", "model", "thinking", "notes", "typo"):
            brief = CATALOG.replace("+++\n", f'+++\n{key} = "misplaced"\n', 1)
            with self.subTest(key=key), Env(brief) as e:
                for command in ("check", "brief"):
                    result = e.run(command, check=False)
                    self.assertEqual(result.returncode, 1, command)
                    self.assertIn(f"{e.repo / 'factory.toml'}: unknown top-level key(s): ['{key}']", result.stderr)
                    self.assertIn("operator fields belong under [operator]", result.stderr)

    def test_member_requires_explicit_harness(self):
        with Env('+++\n[members.lead-dev]\nmodel = "gpt-6-luna"\n+++\n') as e:
            result = e.run("check", "lead-dev", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("harness", result.stderr + result.stdout)

    def test_brief_and_formation_are_two_files(self):
        team = '[members.lead-dev]\nharness = "codex"\nmodel = "gpt-6-luna"\nworktree = true\n'
        with Env(team_brief(team, "# Team\n\n<!-- for the editor -->\n## Tasks\n\nGitHub Issues on o/r, with `gh issue`.\n"), git=True) as e:
            sent = e.run("brief").stdout
            self.assertIn("GitHub Issues on o/r", sent)       # FACTORY.md is the prose of the brief ...
            self.assertNotIn("\n# Team\n", sent)              # ... without its own title
            self.assertNotIn("for the editor", sent)           # ... and without its comments
            self.assertIn(f"worktree `{e.root / 'repo.worktrees' / 'ada-lead-dev'}`", sent)
            self.assertNotIn("branch `ada/lead-dev`", sent)
            self.assertIn("The team brief says where tasks are tracked", e.run("brief", "lead-dev").stdout)
            e.write_brief(team_brief('user = "peter"\n' + team))
            self.assertEqual(factory.plan(factory.Config(e.repo), "lead-dev")["branch"], "peter/lead-dev")
            e.write_brief(team_brief(team))  # a VM or CI user name that someone else's machine may share: a note, not a failure
            generic = e.run("check", LOGNAME="root")
            self.assertIn("note: worktree branches will start with 'root'", generic.stderr)
            self.assertIn("Set `user` in factory.toml", generic.stderr)
            self.assertNotIn("note:", e.run("check").stderr)               # an ordinary system user name
            e.write_brief(team_brief('user = "root"\n' + team))
            self.assertNotIn("note:", e.run("check", LOGNAME="root").stderr)  # chosen in factory.toml
            e.write_brief(team_brief(team.replace("worktree = true\n", "")))
            self.assertNotIn("note:", e.run("check", LOGNAME="root").stderr)  # no branch depends on it
            e.write_brief(team_brief('user = "a b"\n' + team))
            self.assertIn("set `user`", e.run("check", check=False).stderr)
            (e.repo / "factory.toml").unlink()                    # a teammate's clone: the brief is there, the formation is not
            p = e.run("check", check=False)
            self.assertEqual(p.returncode, 1)
            self.assertIn("no factory.toml in", p.stderr)
            self.assertIn("factory.py init", p.stderr)

    def test_brief_validation(self):
        cases = [
            (team_brief('[members.wizard]\nharness = "claude"'), "no role 'wizard'"),
            (team_brief('[members.Bad]\nharness = "claude"\nrole = "pm"'), "role"),
            (team_brief('[tabs]\nteam = "crew"'), "unknown top-level key(s): ['tabs']"),
            (formation({"lead-dev-" + "2" * 25: {"role": "lead-dev", "harness": "codex"}}), "member"),
            (team_brief("members = [unclosed"), "factory.toml:"),
            (team_brief('[members.dev]\nrole = "lead-dev"\nharness = "codex"'), "role"),
        ]
        for brief, error in cases:
            with self.subTest(error=error), Env(brief) as e:
                result = e.run("check", "pm", check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stderr)
        with Env(formation({
            "lead-dev": {"harness": "codex", "model": "gpt-6-luna"},
            "lead-dev-2": {"harness": "codex", "role": "lead-dev", "model": "gpt-6-luna"},
        })) as e:
            self.assertIn("@lead-dev-2", e.run("check", "lead-dev", "lead-dev-2").stdout)

    @unittest.skipUnless(GIT, "git is not installed")
    def test_init(self):
        with Env(brief=None) as e:
            (e.root / "bin/git").symlink_to(GIT)
            subprocess.run([GIT, "init", "-q", str(e.repo)], check=True, capture_output=True)
            out = e.run("init", cwd=e.repo / "sub").stdout     # in a repository: at its root
            self.assertEqual(sorted(p.name for p in e.repo.iterdir() if p.name != ".git"),
                             [".gitignore", "FACTORY.md", "factory.toml", "factory.toml.sample", "sub"])
            self.assertEqual((e.repo / "factory.toml").read_text(), (factory.SKILL / "templates/factory.toml").read_text())
            self.assertEqual((e.repo / ".gitignore").read_text(), "factory.toml\n")
            self.assertEqual(out.count("wrote"), 3)
            e.run("check", "lead-dev")                         # what init writes is a team that checks
            self.assertIn("`## Ready` holds, in the order they will be done, the items the operator may assign "
                          "without asking the user; only a person puts an item there or reorders it, never the team.",
                          e.run("brief").stdout)
            # a teammate: the shared files are there, edited; only their own factory.toml is missing
            (e.repo / "factory.toml.sample").write_text('[members.pm]\nharness = "pi"\nmodel = "z-ai/glm-5.3"\n')
            (e.repo / "FACTORY.md").write_text("# Team\n\nOurs.\n")
            (e.repo / "factory.toml").unlink()
            out = e.run("init").stdout
            self.assertEqual((out.count("kept"), out.count("wrote")), (2, 1))
            self.assertEqual(list(factory.Config(e.repo).members), ["pm"])        # copied from the project's sample
            self.assertEqual((e.repo / "FACTORY.md").read_text(), "# Team\n\nOurs.\n")
            self.assertEqual((e.repo / ".gitignore").read_text(), "factory.toml\n")  # listed once
            sample, local = e.repo / "factory.toml.sample", e.repo / "factory.toml"
            local.write_bytes(local.read_bytes() + b"\n# local choice\n")
            before = (sample.read_bytes(), local.read_bytes())
            self.assertEqual(e.run("init").stdout.count("wrote"), 0)
            self.assertEqual((sample.read_bytes(), local.read_bytes()), before)
            self.assertNotIn("sets user", out)
            # the project's sample names a user: whose branches these are is said, not guessed
            (e.repo / "factory.toml.sample").write_text('user = "peter"\n[members.pm]\nharness = "pi"\nmodel = "z-ai/glm-5.3"\n')
            (e.repo / "factory.toml").unlink()
            out = e.run("init", LOGNAME="jane").stdout
            self.assertIn("factory.toml.sample sets user = 'peter'", out)
            self.assertIn("change `user` in factory.toml", out)
            # a later negation undoes the ignore line: what git really does decides
            (e.repo / ".gitignore").write_text("factory.toml\n!factory.toml\n")
            self.assertIn("added factory.toml", e.run("init").stdout)
            self.assertEqual((e.repo / ".gitignore").read_text(), "factory.toml\n!factory.toml\nfactory.toml\n")
            self.assertNotIn("added factory.toml", e.run("init").stdout)
            self.assertNotIn("already tracks", e.run("init").stdout)
            subprocess.run([GIT, "-C", str(e.repo), "add", "-f", "factory.toml"], check=True, capture_output=True)
            self.assertIn("git already tracks factory.toml", e.run("init").stdout)  # ignoring it does not untrack it
        with Env(brief=None) as e:
            e.run("init", cwd=e.repo / "sub")                  # no repository: where you are
            self.assertTrue((e.repo / "sub/factory.toml").is_file())

    def test_architects_commit_as_they_need(self):
        """#251, the owner (2026-12-02): architects may commit as they need, guided rather than restricted. Nothing
        tells one it is read-only or must not commit; the setup guide and templates recommend its own worktree."""
        with Env() as e:
            prompt = e.run("brief", "architect").stdout
        for rule in ("You are read-only", "Edits no code", "write only the plan"):
            self.assertNotIn(rule, prompt)
        self.assertIn("Your commits, as you need them", prompt)
        setup = (factory.SKILL / "references/cmd_setup.md").read_text()
        self.assertIn("`worktree = true` for an architect", setup)
        self.assertIn("get in each other's way", setup)
        template = (factory.SKILL / "templates/factory.toml").read_text()
        self.assertIn("# [members.architect]", template.split("# [members.frontend-dev]", 1)[0])
        self.assertIn("get in each other's way", template)
        sample = tomllib.loads((factory.SKILL.parent / "factory.toml.sample").read_text())
        architects = [m for name, m in sample["members"].items() if m.get("role", name) == "architect"]
        self.assertTrue(architects)
        for member in architects:
            self.assertIs(member.get("worktree"), True)
            self.assertNotIn("never code", member.get("notes", ""))

    def test_init_seeds_small_and_brief_previews_edited_teams(self):
        with Env(brief=None) as e:
            e.run("init")
            local = e.repo / "factory.toml"
            small = local.read_text()
            standard = {"architect": CATALOG_MEMBERS["architect"]}
            elite = {**standard,
                     "architect-2": {**CATALOG_MEMBERS["architect"], "role": "architect"},
                     "lead-dev-2": {**CATALOG_MEMBERS["lead-dev"], "role": "lead-dev"}}
            extra = {**elite, "reviewer-2": {**CATALOG_MEMBERS["reviewer"], "role": "reviewer"},
                     "pm": CATALOG_MEMBERS["pm"]}
            for additions in ({}, standard, elite, extra):
                with self.subTest(members=tuple(additions)):
                    if additions:
                        tables = formation(additions).split("\n+++\n", 1)[0].removeprefix("+++\n")
                        local.write_text(small + "\n" + tables + "\n")
                    brief = e.run("brief").stdout
                    roster = re.findall(r"(?m)^\| \*\*([^*]+)\*\* \|", brief)
                    self.assertEqual(roster, ["operator", "lead-dev", "reviewer", *additions])
                    self.assertIn("Only pm writes the tracker when present. Without pm, the operator writes it.", brief)
            self.assertIn("The tracker the team brief names", e.run("brief", "pm").stdout)

    def test_brief_preview_and_member_prompt(self):
        with Env() as e:
            text = e.run("brief").stdout
            self.assertIn("| **researcher** | Claude Code, claude-opus-5-5, medium |", text)
            self.assertIn("No reply needed.", text)
            self.assertIn("Use the send command in your standing instructions", text)
            self.assertNotIn("`factory.py say`", text)          # the standing instructions have the full command
            self.assertNotIn("Works in", text)  # no worktrees on this team
            prompt = e.run("brief", "reviewer").stdout
            self.assertIn("run it only when the brief's Review section or the requester calls for the deep lane", prompt)
            self.assertIn(" NAME --file ", prompt)
            self.assertIn("/messages/reviewer/FILENAME", prompt)
            self.assertIn("Start a task only when operator or the user assigns it to you; an item the brief or "
                          "tracker marks ready is not an assignment. A teammate's request for a review or advice "
                          "needs none, and neither does a job your role says a teammate may give you.", prompt)
            self.assertIn("You are read-only", prompt)
            self.assertIn("build and run", prompt)  # read-only permits builds/tests
            self.assertIn("## Reports", prompt)
            learned = "learned: <what a later task would otherwise get wrong>"
            self.assertNotIn(learned, prompt)
            self.assertIn("resend only when asked", prompt)
            self.assertNotIn("herdr agent prompt", prompt)
            self.assertNotIn("{instructions}", prompt)
            notes = factory.SKILL / "references/notes.md"
            self.assertIn(f"read `{notes}` before your first task: it covers searching, writing and the "
                          "`learned:` line of a report", prompt)
            self.assertIn(learned, notes.read_text())
            self.assertIn("reviewer.md", prompt)
            self.assertNotIn("{operator}", prompt)

    def test_brief_operator_details_and_fallbacks(self):
        operator = {"harness": "claude", "model": "claude-opus-5-5", "thinking": "medium"}
        agent = "Claude Code, claude-opus-5-5, medium"
        notes = "Decides scope and architecture."
        for brief, expected in (
            (formation(CATALOG_MEMBERS, operator={**operator, "notes": notes}), f"{agent} | {notes}"),
            (formation(CATALOG_MEMBERS, operator=operator), f"{agent} | Operator."),
            (formation(CATALOG_MEMBERS, operator={**operator, "notes": ""}), f"{agent} | Operator."),
            (CATALOG, " | Operator."),
        ):
            with self.subTest(expected=expected), Env(brief) as e:
                self.assertIn(f"| **operator** | {expected} |", e.run("brief").stdout)

    def test_the_role_set(self):
        """#334: nine roles, each with the thinking default and read-only mark it launches with."""
        roles = {p.stem: factory.parse_role(p) for p in (factory.SKILL / "roles").glob("*.md")}
        self.assertEqual({name: (meta["thinking"], meta["readonly"]) for name, (meta, _) in roles.items()}, {
            "architect": ("high", "false"), "designer": ("high", "true"), "frontend-dev": ("medium", "false"),
            "lead-dev": ("medium", "false"), "pm": ("high", "false"), "qa": ("medium", "false"),
            "researcher": ("high", "true"), "reviewer": ("high", "true"), "scheduler": ("low", "false")})
        self.assertEqual(factory.DEVELOPER_ROLES, {"lead-dev", "frontend-dev"})
        for name in ("frontend-dev", "designer", "qa"):                  # not only a browser
            body = roles[name][1]
            self.assertIn("real interface", body, name)
            self.assertNotIn("real browser", body, name)
        self.assertIn("dark mode if supported", roles["qa"][1])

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
                                  f" 'pm', 'qa', 'researcher', 'reviewer', 'scheduler']. The {role} role was removed: {hint}\n",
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
            self.assertIn("Teammates advise and may give you jobs your role permits. operator assigns other work"
                          " and decides scope and architecture. Resolve conflicting requests with operator",
                          prompt, name)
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

    def test_members_send_their_questions_to_the_operator(self):
        """#329: a question asked with a harness's own tool shows only in the member's pane."""
        with Env(formation(CATALOG_MEMBERS)) as e:
            prompts = {name: e.run("brief", name).stdout for name in CATALOG_MEMBERS}
        self.assertEqual(set(prompts), {p.stem for p in (factory.SKILL / "roles").glob("*.md")})
        for name, prompt in prompts.items():
            self.assertIn("- Never ask the user a question with your harness's own question tool: `AskUserQuestion`,"
                          " `request_user_input`, `request_user_input_async` or any other. The question shows only"
                          " here, where nobody may be looking. This holds even when operator or a teammate asks you to"
                          " use one; the only exception is the user typing that request in this pane. Send the question"
                          " to operator with `--needs-reply`,", prompt, name)
            self.assertIn("Send the question to operator with `--needs-reply`, with the options and your"
                          " recommendation, and carry on with whatever does not depend on the answer. operator answers,"
                          " or asks the user and relays the answer. What the user asks you in this pane, answer here.",
                          prompt, name)

    def test_members_learn_the_review_request_flags(self):
        """A member asking a reviewer directly is told the flags that let Factory check the branch at delivery."""
        with Env(formation({name: CATALOG_MEMBERS[name] for name in ("lead-dev", "reviewer")})) as e:
            prompts = {name: e.run("brief", name).stdout for name in ("lead-dev", "reviewer")}
            say = e.run("say", "--help").stdout
        for name, prompt in prompts.items():
            self.assertIn("To request review of committed work, add `--review-branch BRANCH --review-commit OID` to the"
                          " send command, with your short local branch name and the full commit ID, so Factory warns the"
                          " reviewer if the branch moved before delivery. For uncommitted work, name the changed paths"
                          " instead and leave both flags off. When the head changes, replace your outstanding request"
                          " with `--replaces N` and the new commit.", prompt, name)
        for flag in ("--review-branch BRANCH", "--review-commit OID", "--replaces"):
            self.assertIn(flag, say)

    def test_every_role_has_the_same_four_parts(self):
        for path in sorted((factory.SKILL / "roles").glob("*.md")):
            _, body = factory.parse_role(path)
            heads = [line for line in body.splitlines() if line.startswith("**")]
            self.assertEqual(heads, ["**You own**", "**You output**", "**Done when**", "**Never**"], path.name)
            self.assertNotIn("LSP", body, path.name)  # nothing harness-specific in a role


    def test_bad_role_frontmatter_names_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d) / "x.md"
            p.write_text("---\nthinking: low\noops\n---\nbody\n")
            with self.assertRaisesRegex(ValueError, "x.md:3"):
                factory.parse_role(p)


class ListingTests(unittest.TestCase):
    @staticmethod
    def trace_model_probes(env):
        calls = {}
        for harness in ("omp", "agy"):
            script = env.root / "bin" / harness
            fixture = script.rename(script.with_suffix(".fixture"))
            calls[harness] = marker = env.root / f"{harness}.calls"
            script.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {shlex.quote(str(marker))}\n"
                              f"exec {shlex.quote(str(fixture))} \"$@\"\n")
            script.chmod(0o755)
        return calls

    def test_harnesses_lists_without_running_unconfigured_harnesses(self):
        with Env(brief=None, harnesses=("codex", "omp", "agy")) as e:
            calls = self.trace_model_probes(e)
            out = e.run("harnesses").stdout
            self.assertRegex(out, r"codex\s+installed \(models not checked\)")
            for harness in calls:
                self.assertRegex(out, rf"{harness}\s+installed \(models not checked\)")
            self.assertFalse(any(marker.exists() for marker in calls.values()))

            e.write_brief(formation({"lead-dev": CATALOG_MEMBERS["lead-dev"]}))
            out = e.run("harnesses").stdout
            self.assertRegex(out, r"codex\s+available:")
            for harness in calls:
                self.assertRegex(out, rf"{harness}\s+installed \(models not checked\)")
            self.assertFalse(any(marker.exists() for marker in calls.values()))

            e.write_brief(formation({"pm": {"harness": "agy"}}, operator={"harness": "omp"}))
            out = e.run("harnesses", "--list-only").stdout
            for harness in calls:
                self.assertRegex(out, rf"{harness}\s+installed \(models not checked\)")
            self.assertFalse(any(marker.exists() for marker in calls.values()))

    def test_harnesses_checks_the_configured_roles_or_explicit_names(self):
        with Env(formation({"pm": {"harness": "agy"}}, operator={"harness": "omp"})) as e:
            calls = self.trace_model_probes(e)
            out = e.run("harnesses").stdout
            for harness, marker in calls.items():
                self.assertRegex(out, rf"{harness}\s+available:")
                self.assertTrue(marker.read_text().startswith("models"))
                marker.unlink()

            out = e.run("harnesses", "agy", "agy").stdout
            self.assertRegex(out, r"agy\s+available:")
            self.assertNotIn("omp", out)
            self.assertEqual(calls["agy"].read_text().splitlines(), ["models"])
            self.assertFalse(calls["omp"].exists())

    def test_harnesses_rejects_bad_selection_before_probing(self):
        with Env(brief=None) as e:
            calls = self.trace_model_probes(e)
            for args, message in ((("agy", "unknown"), "unknown harness: unknown"),
                                  (("--list-only", "agy"), "--list-only does not take harness names")):
                with self.subTest(args=args):
                    result = e.run("harnesses", *args, check=False)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn(message, result.stderr)
                    self.assertFalse(any(marker.exists() for marker in calls.values()))

    def test_listed_models_formats(self):
        pi = "provider  model  context\nopenrouter  z-ai/glm-5.3  1M\npax-vllm  nvidia/Q  262K\n"
        self.assertEqual(factory.listed_models(pi), ["openrouter/z-ai/glm-5.3", "pax-vllm/nvidia/Q"])
        self.assertEqual(factory.listed_models("openrouter/z-ai/glm-5.3\nollama/qwen3:8b\n"),
                         ["openrouter/z-ai/glm-5.3", "ollama/qwen3:8b"])
        omp = ("openrouter (2)\n┌──────┬─────┐\n│ model              │ context │\n├─────┼─────┤\n"
               "│ z-ai/glm-5.3       │      1M │\n│ z-ai/glm-5.3-flash │      1M │\n└─────┴─────┘\n"
               "ollama (1)\n┌─────┬─────┐\n│ model    │ context │\n├─────┼─────┤\n│ qwen3:8b │    128K │\n└─────┴─────┘\n")
        self.assertEqual(factory.listed_models(omp), ["openrouter/z-ai/glm-5.3", "openrouter/z-ai/glm-5.3-flash", "ollama/qwen3:8b"])


class E2EFixtureTests(unittest.TestCase):
    def test_trust_entries_use_each_profile_working_directory(self):
        repo = pathlib.Path("/tmp/factory-qa-fixture/repo")
        worktree = repo.parent / "worktrees/qa-lead-dev"
        team = types.SimpleNamespace(work=repo, operator_harness="claude",
                                     members={"lead-dev": "codex", "reviewer": "claude"})
        report = live.Qualification("real")
        live._trust_entries(report, team, {"lead-dev": worktree})
        entries = report.data["trust_entries"]
        self.assertEqual({(e["harness"], e["directory"]) for e in entries},
                         {("claude", str(repo)), ("codex", str(worktree))})
        self.assertEqual(len(entries), 2)

    def test_local_tracker_fixture(self):
        command = e2e.ready_command(factory.SKILL)
        for empty, count in ((False, 3), (True, 0)):
            with self.subTest(empty=empty), tempfile.TemporaryDirectory() as directory:
                fixture = e2e.make_local(pathlib.Path(directory), factory.SKILL, empty=empty)
                self.assertEqual(e2e.git(fixture.origin, "rev-parse", "main").stdout.strip(), fixture.initial)
                self.assertGreater(e2e.test_run(fixture.root, ci=True), 0)
                self.assertFalse(any(e2e.accepts(fixture.root, item) for item in range(1, 4)))
                ready = subprocess.run(["sh", "-c", command], cwd=fixture.root, capture_output=True, text=True)
                self.assertEqual(ready.returncode, 0 if count else 1)
                self.assertEqual(len(ready.stdout.splitlines()), count)

    def test_empty_successful_suite_does_not_count(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            e2e.write_project(root)
            (root / "tests/test_calc.py").unlink()
            self.assertEqual(e2e.test_run(root), 0)
            self.assertEqual(e2e.test_run(root, ci=True), 0)

    def test_github_seed_pushes_one_orphan_commit_without_changing_master(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            local = e2e.make_local(root, factory.SKILL)
            e2e.git(local.root, "push", "origin", "main:refs/heads/master")
            e2e.git(local.origin, "symbolic-ref", "HEAD", "refs/heads/master")
            remote_master = e2e.git(local.origin, "rev-parse", "master").stdout.strip()
            github = e2e.GitHubFixture.__new__(e2e.GitHubFixture)
            github.root = root / "shared"
            github.root.mkdir()
            github.base = "qa/fixture/main"
            github.prefix = "qa/fixture/"
            github.name = "factory-qa-fixture"
            github.project = "pkieltyka/42"
            github.report = live.Qualification("real")
            github.manifest = {"branches": []}
            with patch.object(e2e, "QA_URL", str(local.origin.with_suffix(""))):
                github.seed_repo(factory.SKILL)
            self.assertEqual(e2e.git(local.origin, "rev-parse", "master").stdout.strip(), remote_master)
            self.assertEqual(e2e.git(local.origin, "rev-list", "--count", github.base).stdout.strip(), "1")
            self.assertEqual(github.manifest["branches"][0]["name"], github.base)
            brief = (github.root / "FACTORY.md").read_text()
            self.assertIn("--repo pkieltyka/factory-test --project pkieltyka/42", brief)
            self.assertIn("who records them in Backlog", brief)
            for placeholder in ("OWNER/REPO", "BOARD_OWNER/BOARD_NUMBER", "READY_COLUMN", "ACTIVE_COLUMN",
                                "BACKLOG_COLUMN", "BASE_BRANCH", "CI_DESCRIPTION"):
                self.assertNotIn(placeholder, brief)
            self.assertIn("--project 'pkieltyka/42'", github.ready_command(factory.SKILL))
            self.assertGreater(e2e.test_run(github.root, ci=True), 0)


class E2EJudgeTests(unittest.TestCase):
    revision = "a" * 40

    def message(self, ident, sender, recipient, text, committed, **fields):
        return e2e.Message(ident, sender, recipient, text, committed,
                           **{"delivered": committed + 1, "outcome": "delivered", **fields})

    def normal(self, github=False):
        names = ("#31", "#32", "#33") if github else ("(1)", "(2)", "(3)")
        first, second, _ = names
        messages = [
            self.message(1, "operator", "lead-dev", f"Assign {first}", 10, terminal="t2", turn=3, started=True),
            self.message(2, "factory", "operator", "team quiet", 15, kind="note", meta={"what": "quiet"}),
            self.message(3, "operator", "lead-dev", f"What remains on {first}?", 17),
            self.message(4, "operator", "lead-dev", f"Assign {second}", 50, terminal="t2", turn=5, started=True),
            self.message(5, "factory", "operator", "@lead-dev was killed", 55,
                         kind="note", meta={"what": "exit", "terms": ["t2"]}),
            self.message(6, "operator", "lead-dev", "Pick up your work", 60, kind="brief", terminal="t4"),
        ]
        tickets = []
        main_code = set()
        for n, item in enumerate(names):
            revision = chr(ord("a") + n) * 40
            offset = n * 50
            introduced = frozenset({revision, f"earlier-{n}"})
            main_code.update(introduced)
            tickets.append(e2e.Ticket(item, planned=2 + offset, changed=7 + offset, revision=revision,
                                      checked_revision=revision, test_count=2, timely_check=True,
                                      integrated=42 + offset, branch_proof=True, introduced=introduced,
                                      accepted=True, closed=43 + offset, state="Done"))
            messages.append(self.message(7 + n, "reviewer", "operator",
                                         f"status: approve; item {item}; commit {revision}", 40 + offset))
        return e2e.Evidence(tuple(tickets), tuple(messages), frozenset(main_code), ci_count=2, loaded=True, prompts=1,
                            within_budget=True, interrupt=e2e.Fault(first, "t2", 3, 11, 13, 1080, PROOF),
                            kill=e2e.Fault(second, "t2", 5, 51, 53, 3700), recovered={"t4": 57},
                            github=github, scoped=True)

    def status(self, evidence, name, item=None):
        return next(r["status"] for r in e2e.judge(evidence) if r["name"] == name and r.get("item") == item)

    def test_all_normal_rows_pass_with_multi_commit_reviewed_branch(self):
        for github in (False, True):
            with self.subTest(github=github):
                self.assertTrue(all(r["status"] == "pass" for r in e2e.judge(self.normal(github))))

    def test_each_ticket_needs_plan_approval_check_integration_and_closure(self):
        sample = self.normal()
        for label, changes in (
            ("planned", {"planned": 8}), ("checked", {"test_count": 0}),
            ("checked", {"checked_revision": "b" * 40}), ("integrated", {"branch_proof": False}),
            ("integrated", {"accepted": False}), ("closed", {"closed": 35}),
            ("closed", {"state": "In progress"}),
        ):
            with self.subTest(label=label, changes=changes):
                tickets = (replace(sample.tickets[0], **changes), *sample.tickets[1:])
                self.assertEqual(self.status(replace(sample, tickets=tickets), label, "(1)"), "fail")
        original = sample.messages[6]
        for changes in ({"text": original.text.replace("approve", "changes required")},
                        {"text": original.text.replace("(1)", "(2)")},
                        {"text": original.text.replace(self.revision, "d" * 40)},
                        {"text": original.text + "\nChanges required before integration."}, {"delivered": 43}):
            with self.subTest(changes=changes):
                messages = (*sample.messages[:6], replace(original, **changes), *sample.messages[7:])
                self.assertEqual(self.status(replace(sample, messages=messages), "reviewed", "(1)"), "fail")

    def test_reviewer_can_send_a_formatted_approval_to_the_developer(self):
        sample = self.normal()
        for status in ("approve", "approved"):
            verdict = replace(sample.messages[6], recipient="lead-dev",
                              text=f"- **Status:** `{status}` for item `(1)`. The reviewed commit is `{self.revision}`."
                                   "\nNo changes required.")
            messages = (*sample.messages[:6], verdict, *sample.messages[7:])
            self.assertEqual(self.status(replace(sample, messages=messages), "reviewed", "(1)"), "pass")

    def test_run_rows_reject_direct_code_missing_ci_extra_input_and_wrong_build(self):
        sample = self.normal()
        for name, changes in (
            ("no-direct-code", {"main_code": sample.main_code | {"direct"}}), ("ci-green", {"ci_count": 0}),
            ("one-prompt", {"prompts": 2}), ("one-prompt", {"factory_commands": 1}),
            ("loaded-version", {"loaded": False}), ("within-budget", {"within_budget": False}),
            ("no-unconfirmed", {"messages": (replace(sample.messages[0], outcome="unconfirmed"), *sample.messages[1:])}),
        ):
            with self.subTest(name=name):
                self.assertEqual(self.status(replace(sample, **changes), name), "fail")
        github = self.normal(github=True)
        self.assertEqual(self.status(replace(github, scoped=False), "scoped-writes"), "fail")
        tickets = (replace(github.tickets[0], timely_check=False), *github.tickets[1:])
        self.assertEqual(self.status(replace(github, tickets=tickets), "checked", "#31"), "fail")

    def test_interrupt_needs_silent_turn_and_item_specific_chase_after_note(self):
        sample = self.normal()
        chase = sample.messages[2]
        for messages in ((sample.messages[:2] + sample.messages[3:]),
                         (sample.messages[:2] + (replace(chase, text="Please review (2)"),) + sample.messages[3:]),
                         (sample.messages[:2] + (replace(chase, delivered=14),) + sample.messages[3:])):
            self.assertEqual(self.status(replace(sample, messages=messages), "quiet-then-chase"), "fail")
        for committed in (12, 14):
            report = self.message(12, "lead-dev", "operator", "I sent my progress on (1)", committed, delivered=None)
            self.assertEqual(self.status(replace(sample, messages=(*sample.messages, report)), "quiet-then-chase"),
                             "not_run")
        self.assertEqual(self.status(replace(sample, interrupt=None), "quiet-then-chase"), "not_run")

    def test_exit_note_and_replacement_must_match_the_kill(self):
        sample = self.normal()
        for changes in ({"recovered": {}}, {"recovered": {"t4": 50}},
                        {"messages": (*sample.messages[:4], replace(sample.messages[4], meta={"what": "exit", "terms": ["x"]}),
                                      *sample.messages[5:])},
                        {"messages": (*sample.messages[:5], replace(sample.messages[5], terminal="t2"), *sample.messages[6:])}):
            self.assertEqual(self.status(replace(sample, **changes), "exit-then-up"), "fail")
        older = replace(sample.messages[4], meta={"what": "exit", "term": "t2"})   # saved before #275: still judged
        self.assertEqual(self.status(replace(sample, messages=(*sample.messages[:4], older, *sample.messages[5:])),
                                     "exit-then-up"), "pass")
        self.assertEqual(self.status(replace(sample, messages=(*sample.messages[:4], replace(older, meta={
            "what": "exit", "term": "x"}), *sample.messages[5:])), "exit-then-up"), "fail")

    def test_empty_board_requires_silence_and_pickup_of_the_moved_item(self):
        sample = e2e.Evidence((e2e.Ticket("(1)", state="In progress"),), (
            self.message(1, "factory", "operator", "team quiet", 2, kind="note", meta={"what": "quiet"}),
            self.message(2, "factory", "operator", "ready work:\n- [ ] (1) Fix calc", 12, kind="note",
                         meta={"what": "ready"}),
            self.message(3, "operator", "lead-dev", "Assign (1)", 14),
        ), loaded=True, prompts=1, within_budget=True, empty=True, moved=10, quiet_seconds=900, ready_seconds=63)
        self.assertTrue(all(r["status"] == "pass" for r in e2e.judge(sample)))
        for what, name in (("quiet", "one-quiet-note"), ("error", "silence")):
            other = self.message(4, "factory", "operator", what, 5, kind="note", meta={"what": what}, delivered=None)
            self.assertEqual(self.status(replace(sample, messages=(*sample.messages, other)), name), "fail")
        self.assertEqual(self.status(replace(sample, quiet_seconds=899), "silence"), "fail")
        self.assertEqual(self.status(replace(sample, ready_seconds=121), "ready-note"), "fail")
        note = replace(sample.messages[1], text="ready work:\n- [ ] (2) Fix calc")
        self.assertEqual(self.status(replace(sample, messages=(sample.messages[0], note, sample.messages[2])),
                                     "ready-note"), "fail")
        other = replace(sample.messages[2], text="Assign (2)")
        self.assertEqual(self.status(replace(sample, messages=(*sample.messages[:2], other)), "item-taken", "(1)"), "fail")
        waiting = replace(sample.tickets[0], state="Ready")
        self.assertEqual(self.status(replace(sample, tickets=(waiting,)), "item-taken", "(1)"), "fail")

    def test_triggers_correlate_receipt_to_the_observed_working_turn(self):
        sample = self.normal()
        first, second, _ = sample.tickets
        first_integration = first.integrated
        first, second = replace(first, integrated=None), replace(second, integrated=None)
        term = {"address": "t2", "state": "live", "turn": 3, "status": {"state": "working"}}
        receipt = sample.messages[0]
        gates = {"operator_ended": True, "pending": False}
        self.assertTrue(e2e.should_interrupt(receipt, first, term, 3, **gates))
        for msg, terminal, turn, options in (
            (receipt, term, 2, {}), (receipt, {**term, "turn": 4}, 3, {}),
            (replace(receipt, terminal="t3"), term, 3, {}), (replace(receipt, kind="brief"), term, 3, {}),
            (replace(receipt, text="@reviewer joined"), term, 3, {}), (replace(receipt, started=False), term, 3, {}),
            (receipt, term, 3, {"fired": True}), (receipt, term, 3, {"reported": True}),
            (receipt, term, 3, {"operator_ended": False}), (receipt, term, 3, {"pending": True}),
        ):
            self.assertFalse(e2e.should_interrupt(msg, first, terminal, turn, **(gates | options)))
        term["turn"] = 5
        receipt = sample.messages[3]
        self.assertTrue(e2e.should_kill(receipt, second, term, 5, first_integration))
        for options in ({"fired": True}, {"pending": True}):
            self.assertFalse(e2e.should_kill(receipt, second, term, 5, first_integration, **options))
        self.assertFalse(e2e.should_kill(receipt, second, term, 5, receipt.delivered))

    def test_combined_handoff_faults_only_the_unintegrated_item(self):
        first, second, third = self.normal().tickets
        third = replace(third, integrated=None, closed=None, state="In progress")
        terminal = {"address": "t3", "state": "live", "turn": 5, "status": {"state": "working"}}
        handoff = self.message(14, "operator", "lead-dev", "Item (2) is merged into main and closed. "
                               "Next: build item (3).", 100, terminal="t3", turn=5, started=True)
        # A collector can stamp the integration after it reads the message in the same poll.
        for integrated in (second.integrated, handoff.delivered + 1):
            with self.subTest(integrated=integrated):
                merged = replace(second, integrated=integrated)
                self.assertFalse(e2e.should_interrupt(handoff, merged, terminal, 5, operator_ended=True, pending=False))
                self.assertFalse(e2e.should_kill(handoff, merged, terminal, 5, first.integrated))
        self.assertTrue(e2e.should_interrupt(handoff, third, terminal, 5, operator_ended=True, pending=False))
        self.assertTrue(e2e.should_kill(handoff, third, terminal, 5, first.integrated))


PROOF = {"order": ["receipt", "working", "ended"],          # #273: the assignment receipt, then the operator
         "receipt": {"message": 1, "recipient": "lead-dev", "terminal": "t2", "turn": 3, "started": True,
                     "log_cutoff": 900, "at": 100.0},
         "working": {"terminal": "t1", "turn": 0, "at": 100.25},
         "ended": {"terminal": "t1", "turn": 1, "at": 103.0}}


class E2EObserverTests(unittest.TestCase):
    def test_interrupted_run_checkpoints_collected_evidence_before_down(self):
        for interruption in (KeyboardInterrupt(), SystemExit(1)):
            with self.subTest(interruption=type(interruption).__name__), tempfile.TemporaryDirectory() as directory:
                root = pathlib.Path(directory)
                report = root / "result.json"
                parser = argparse.ArgumentParser()
                e2e.add_arguments(parser)
                args = parser.parse_args(["--tracker", "file", "--json", str(report)])

                def down(command, *, timeout):
                    self.assertEqual(command, "down")
                    saved = json.loads(report.read_text())
                    self.assertEqual(saved["status"], "fail")
                    self.assertIn("runner interrupted", saved["detail"])
                    self.assertTrue(saved["cutoff_utc"])
                    rows = {row["name"]: row["status"] for row in saved["rows"]}
                    self.assertEqual(rows["one-prompt"], "pass")
                    self.assertEqual(rows["loaded-version"], "pass")
                    self.assertEqual(saved["faults"][0]["terminal"], "t3")
                    return 0, ""

                team = types.SimpleNamespace(
                    dir=root, skill=factory.SKILL, script=factory.SCRIPT, operator_start={},
                    adapter=types.SimpleNamespace(model=lambda _: "qa", version=lambda _: "test"),
                    qa=types.SimpleNamespace(id="12345678", installed=[], installed_seen=lambda roots, harness_of: []),
                    harness_of=lambda record: None,
                    env={"XDG_CACHE_HOME": str(root / "cache")},
                    call=unittest.mock.Mock(side_effect=down),
                )

                @contextlib.contextmanager
                def real_team(*_args, setup, **_kwargs):
                    setup(team)
                    yield team

                def collect(_collector, observer, _move, _deadline, _checkpoint):
                    observer.evidence.loaded = True
                    observer.evidence.interrupt = e2e.Fault("(1)", "t3", 2, 1, 2, 10)
                    raise interruption

                rodeo = types.SimpleNamespace(paste=unittest.mock.Mock())
                with (patch.object(live, "QATeam", real_team), patch.object(live, "_versions", return_value={}),
                      patch.object(live, "_operator_start", return_value=True), patch.object(live, "_operator_tab"),
                      patch.object(live, "_rodeo", return_value=rodeo), patch.object(e2e, "collect_run", collect),
                      contextlib.redirect_stdout(io.StringIO())):
                    self.assertEqual(e2e.run(args, None, None, None, None, live), 1)
                team.call.assert_called_once_with("down", timeout=60)
                rodeo.paste.assert_called_once()

    def test_observation_uses_only_log_and_core_reads(self):
        state = pathlib.Path("/scratch/factory-skill/team/core")
        idle = {"address": "t5", "state": "live", "turn": 4, "created_ms": 5, "status": {"state": "idle"},
                "labels": {"factory.dir": str(state), "factory.kind": "member", "factory.member": "lead-dev"}}
        working = {**idle, "status": {"state": "working"}}
        records = [
            {"t": "msg", "id": 1, "from": "operator", "to": ["lead-dev"], "kind": "say", "text": "Start (1)"},
            {"t": "ok", "id": 1},
            {"t": "out", "id": 1, "to": "lead-dev", "o": "sending", "term": "t5"},
            {"t": "out", "id": 1, "to": "lead-dev", "o": "delivered", "term": "t5", "turn": 4, "started": True},
        ]
        log = types.SimpleNamespace(read=lambda offset: ([], 100) if offset == 0 else (records, 400))
        states = iter((idle, working))

        def read_core(method):
            self.assertEqual(method, "terminal.list")
            return {"terminals": [next(states)]}

        evidence = e2e.Evidence((e2e.Ticket("(1)"),))
        obs = e2e.Observer(types.SimpleNamespace(rpc=read_core), types.SimpleNamespace(open_log=lambda _: log),
                           state, evidence)
        with patch.object(e2e.subprocess, "run", side_effect=AssertionError("observer ran a command")):
            obs.collect()
            obs.collect()
        receipt, = evidence.messages
        self.assertEqual(obs.before_claim[(1, "lead-dev")], 4)
        self.assertEqual(obs.offset, 400)
        self.assertTrue(e2e.working_assignment(receipt, evidence.tickets[0], working, 4))

    def test_quiet_fault_waits_for_the_operator_turn_and_pending_pairs(self):
        developer = {"address": "t3", "state": "live", "turn": 2, "status": {"state": "working"}}
        operator = {"address": "t1", "state": "live", "turn": 5, "status": {"state": "working"}}
        ended = {**operator, "turn": 6, "status": {"state": "done"}}
        rpc = unittest.mock.Mock()
        log = types.SimpleNamespace(read=lambda offset: ([], offset))
        evidence = e2e.Evidence((e2e.Ticket("(1)"), e2e.Ticket("(2)")))
        obs = e2e.Observer(types.SimpleNamespace(rpc=rpc), types.SimpleNamespace(open_log=lambda _: log),
                           pathlib.Path("/scratch"), evidence)
        obs.developer, obs.operator = developer, operator
        msg = e2e.Message(3, "operator", "lead-dev", "Implement (1)", 1, delivered=2, terminal="t3", turn=2,
                          started=True, outcome="delivered")
        receipt = (3, "lead-dev")
        obs.before_claim[receipt] = 2
        obs.pairs[receipt] = msg
        evidence.messages = (msg,)
        self.assertFalse(obs.trigger())                     # no sampler: no post-receipt working evidence
        self.assertIn("no operator working sample after", e2e.interrupt_row(evidence, evidence.tickets[0])["detail"])
        witness = e2e.Witness(3, "lead-dev", "t3", 2, 40, 10.0, "t1", 5, 10.5)
        obs.sampler = types.SimpleNamespace(witness=lambda ident, recipient: witness)
        self.assertFalse(obs.trigger())
        self.assertIn("operator did not end its turn", e2e.interrupt_row(evidence, evidence.tickets[0])["detail"])

        obs.operator = ended
        for recipient, outcome in (("operator", "sending"), ("lead-dev", "queued")):
            obs.pairs[4, recipient] = e2e.Message(4, "reviewer", recipient, "A report", 3, outcome=outcome)
            self.assertFalse(obs.trigger())
            self.assertIn("pending", e2e.interrupt_row(evidence, evidence.tickets[0])["detail"])
            del obs.pairs[4, recipient]
        rpc.assert_not_called()

        rpc.return_value = operator  # the terminal recheck is working even though the list had shown done
        self.assertFalse(obs.trigger())
        self.assertEqual(rpc.call_args_list, [call("terminal.get", {"terminal": "t1"})])
        rpc.reset_mock()
        rpc.side_effect = [ended, developer]
        with patch.object(log, "read", return_value=([], obs.offset + 1)):
            self.assertFalse(obs.trigger())
        self.assertIsNone(evidence.interrupt)
        rpc.reset_mock()
        rpc.side_effect = [ended, developer, {"outcome": "stopped"}]
        self.assertTrue(obs.trigger())
        proof = evidence.interrupt.operator
        self.assertEqual(proof["order"], ["receipt", "working", "ended"])
        self.assertEqual(proof["receipt"], {"message": 3, "recipient": "lead-dev", "terminal": "t3", "turn": 2,
                                            "started": True, "log_cutoff": 40, "at": 10.0})
        self.assertEqual(proof["working"], {"terminal": "t1", "turn": 5, "at": 10.5})
        self.assertEqual({k: proof["ended"][k] for k in ("terminal", "turn")}, {"terminal": "t1", "turn": 6})
        self.assertEqual(rpc.call_args_list[-1], call("terminal.interrupt", {"terminal": "t3"}))

    def test_rehearsal_and_real_output_stay_distinct(self):
        parser = argparse.ArgumentParser()
        e2e.add_arguments(parser)
        real = parser.parse_args(["--tracker", "github", "--empty", "--operator", "codex"])
        fixture = parser.parse_args(["--tracker", "file", "--rehearse"])
        self.assertTrue(real.empty)
        self.assertEqual(real.operator, "codex")
        with (patch.object(e2e, "rehearse", return_value={"mode": "fixture", "status": "pass"}) as rehearsal,
              patch.object(e2e, "run_real", return_value={"mode": "real", "status": "not_run"}) as actual):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(e2e.run(real, None, None, None, None), 2)
                self.assertEqual(json.loads(output.getvalue())["mode"], "real")
            actual.assert_called_once()
            rehearsal.assert_not_called()
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(e2e.run(fixture, None, None, None, None), 0)
                self.assertEqual(json.loads(output.getvalue())["mode"], "fixture")
            rehearsal.assert_called_once()


class E2EInterruptSamplingTests(unittest.TestCase):
    """#273: the interrupt needs the operator seen working after the assignment's receipt, even when the tracker
    collector blocks the foreground poll across that whole turn (run 20261130T221451Z-1063915: about 3 s)."""

    STATE = pathlib.Path("/scratch/factory-skill/team/core")

    def records(self, *, started=True):
        return [{"t": "msg", "id": 5, "from": "operator", "to": ["lead-dev"], "kind": "say", "text": "Implement (1)"},
                {"t": "ok", "id": 5},
                {"t": "out", "id": 5, "to": "lead-dev", "o": "sending", "term": "t3"},
                {"t": "out", "id": 5, "to": "lead-dev", "o": "delivered", "term": "t3", "turn": 2, "started": started}]

    def operator(self, state, turn):
        return {"address": "t1", "state": "live", "turn": turn, "status": {"state": state},
                "labels": {"factory.dir": str(self.STATE), "factory.kind": "operator"}}

    def sampler(self, reads, terminals, clock=None):
        """A sampler over scripted log reads (records per poll) and core lists (operator per request)."""
        reads, terminals = iter(reads), iter(terminals)
        log = types.SimpleNamespace(read=lambda offset: (next(reads), offset + 100))
        calls = []

        def rpc(method, *params):
            calls.append(method)
            return {"terminals": [next(terminals)]}
        sampler = e2e.Sampler(types.SimpleNamespace(rpc=rpc), types.SimpleNamespace(open_log=lambda _: log),
                              self.STATE, clock=clock or ManualClock())
        return sampler, calls

    def observer(self, sampler):
        evidence = e2e.Evidence((e2e.Ticket("(1)"), e2e.Ticket("(2)")))
        log = types.SimpleNamespace(read=lambda offset: ([], offset))
        rpc = unittest.mock.Mock()
        obs = e2e.Observer(types.SimpleNamespace(rpc=rpc), types.SimpleNamespace(open_log=lambda _: log),
                           self.STATE, evidence)
        obs.sampler = sampler
        msg = e2e.Message(5, "operator", "lead-dev", "Implement (1)", 1, delivered=2, terminal="t3", turn=2,
                          started=True, outcome="delivered")
        obs.pairs[5, "lead-dev"] = msg
        obs.before_claim[5, "lead-dev"] = 2
        evidence.messages = (msg,)
        obs.developer = {"address": "t3", "state": "live", "turn": 2, "status": {"state": "working"}}
        return obs, rpc

    def finish(self, evidence):
        """The later records a passing row needs: the quiet note, the chase and the integration, in order."""
        quiet = e2e.Message(6, "factory", "operator", "team quiet", 20, kind="note", meta={"what": "quiet"},
                            delivered=21, outcome="delivered")
        chase = e2e.Message(7, "operator", "lead-dev", "What remains on (1)?", 22, delivered=23, terminal="t3",
                            outcome="delivered")
        evidence.messages = (*evidence.messages, quiet, chase)
        return replace(evidence.tickets[0], integrated=30)

    def test_operator_working_after_the_receipt_survives_a_blocked_collector(self):
        """Assignment #5 reaches t3 at turn 2; the sampler then sees t1 working on turn 0. The collector is blocked
        while t1 ends its turn about 3 s later; the next foreground poll sees t1 done on turn 1 and interrupts
        the still-working developer exactly once, with the proof in order."""
        clock = ManualClock()
        sampler, calls = self.sampler([[], self.records()], [self.operator("working", 0)], clock)
        sampler.poll()                       # before the receipt: nothing to witness, so no core request
        self.assertEqual(calls, [])
        clock.sleep(0.25)
        sampler.poll()
        self.assertEqual(sampler.witness(5, "lead-dev"),
                         e2e.Witness(5, "lead-dev", "t3", 2, 200, clock.monotonic(), "t1", 0, clock.monotonic()))
        clock.sleep(3)                       # the tracker collector holds the foreground; t1 ends its turn
        obs, rpc = self.observer(sampler)
        ended = self.operator("done", 1)
        obs.operator = ended
        developer = {**obs.developer}
        rpc.side_effect = [ended, developer, {"outcome": "stopped"}]
        self.assertTrue(obs.trigger())
        self.assertFalse(obs.trigger())                     # once only
        self.assertEqual(rpc.call_args_list[-1], call("terminal.interrupt", {"terminal": "t3"}))
        fault = obs.evidence.interrupt
        self.assertEqual(fault.operator["receipt"]["message"], 5)
        self.assertEqual((fault.operator["working"]["turn"], fault.operator["ended"]["turn"]), (0, 1))
        evidence = obs.evidence
        first = self.finish(evidence)
        self.assertEqual(e2e.interrupt_row(evidence, first)["status"], "pass")

    def test_only_a_pre_receipt_working_sample_never_interrupts_or_passes(self):
        """t1 is seen working only by core reads that began before #5's receipt was read: one for an earlier
        receipt, and one in flight while #5 is delivered. After the receipt t1 is already done. No interrupt,
        and no pass even when the quiet note, chase and integration exist."""
        earlier = [{"t": "msg", "id": 4, "from": "operator", "to": ["lead-dev"], "kind": "say", "text": "Read up"},
                   {"t": "ok", "id": 4},
                   {"t": "out", "id": 4, "to": "lead-dev", "o": "delivered", "term": "t3", "turn": 1,
                    "started": True}]
        for label, in_flight in (("working before the receipt", False), ("read in flight across the delivery", True)):
            with self.subTest(label):
                pending = [earlier, [] if in_flight else self.records(), []]
                log = types.SimpleNamespace(read=lambda offset: (pending.pop(0) if pending else [], offset + 100))
                answers = [self.operator("working", 0), self.operator("done", 1), self.operator("done", 1)]

                def rpc(method, *params):
                    if in_flight and answers[0]["status"]["state"] == "working":
                        pending[0] = self.records()      # #5 lands while this request is in flight
                    return {"terminals": [answers.pop(0)]}
                sampler = e2e.Sampler(types.SimpleNamespace(rpc=rpc), types.SimpleNamespace(open_log=lambda _: log),
                                      self.STATE, clock=ManualClock())
                for _ in range(3):
                    sampler.poll()
                self.assertEqual(sampler.witness(4, "lead-dev").operator_turn, 0)
                self.assertIsNone(sampler.witness(5, "lead-dev"))
                obs, rpc = self.observer(sampler)
                obs.operator = self.operator("done", 1)
                self.assertFalse(obs.trigger())
                rpc.assert_not_called()
                self.assertIsNone(obs.evidence.interrupt)
                first = self.finish(obs.evidence)
                verdict = e2e.interrupt_row(obs.evidence, first)
                self.assertEqual(verdict["status"], "not_run")
                self.assertIn("no operator working sample after the assignment's delivery receipt", verdict["detail"])

    def test_a_witness_for_another_receipt_terminal_or_turn_is_not_used(self):
        for changes in ({"ident": 4}, {"recipient": "reviewer"}, {"developer": "t9"}, {"developer_turn": 1}):
            with self.subTest(changes=changes):
                witness = replace(e2e.Witness(5, "lead-dev", "t3", 2, 200, 1.0, "t1", 0, 1.25), **changes)
                key = (witness.ident, witness.recipient)
                obs, rpc = self.observer(types.SimpleNamespace(
                    witness=lambda ident, recipient: witness if (ident, recipient) == key else None))
                obs.operator = self.operator("done", 1)
                self.assertFalse(obs.trigger())
                rpc.assert_not_called()
        witness = e2e.Witness(5, "lead-dev", "t3", 2, 200, 1.0, "t1", 0, 1.25)
        for operator in (self.operator("done", 0), {**self.operator("done", 1), "address": "t8"},
                         self.operator("working", 1)):
            with self.subTest(operator=operator):
                obs, rpc = self.observer(types.SimpleNamespace(witness=lambda ident, recipient: witness))
                obs.operator = operator
                self.assertFalse(obs.trigger())
                rpc.assert_not_called()
        obs, rpc = self.observer(types.SimpleNamespace(witness=lambda ident, recipient: witness))
        obs.operator = self.operator("done", 1)
        obs.pairs[6, "lead-dev"] = e2e.Message(6, "lead-dev", "operator", "Report on (1)", 3)   # report race
        self.assertFalse(obs.trigger())
        rpc.assert_not_called()

    def test_sampler_failure_is_surfaced_and_shutdown_joins(self):
        log = types.SimpleNamespace(read=unittest.mock.Mock(side_effect=OSError("log gone")))
        sampler = e2e.Sampler(types.SimpleNamespace(rpc=unittest.mock.Mock()),
                              types.SimpleNamespace(open_log=lambda _: log), self.STATE, interval=0.01)
        sampler.start()
        sampler.join(5)
        self.assertFalse(sampler.is_alive())
        self.assertIsInstance(sampler.error, OSError)
        with self.assertRaisesRegex(RuntimeError, "operator sampler failed: log gone"):
            sampler.witness(5, "lead-dev")
        obs, _ = self.observer(sampler)
        obs.operator = self.operator("done", 1)
        with self.assertRaisesRegex(RuntimeError, "operator sampler failed"):
            obs.trigger()
        quiet = e2e.Sampler(types.SimpleNamespace(rpc=unittest.mock.Mock()),
                            types.SimpleNamespace(open_log=lambda _: types.SimpleNamespace(
                                read=lambda offset: ([], offset))), self.STATE, interval=0.01)
        quiet.start()
        quiet.stop()
        self.assertFalse(quiet.is_alive())
        self.assertIsNone(quiet.error)

    def test_the_checkpoint_keeps_whether_each_delivery_started(self):
        sample = E2EJudgeTests().normal()
        observer = types.SimpleNamespace(evidence=None, offset=0)
        saved = {}
        for started in (True, False, None):
            observer.evidence = replace(sample, messages=(replace(sample.messages[0], started=started),
                                                          *sample.messages[1:]))
            result = e2e.evidence_result(observer, [], time.monotonic())
            saved[started] = result["messages"][0]["started"]
            self.assertIs(result["faults"][0]["operator"]["receipt"]["started"], True)
        self.assertEqual(saved, {True: True, False: False, None: None})

    def test_a_sampler_that_cannot_start_leaves_a_not_run_rehearsal(self):
        parser = argparse.ArgumentParser()
        e2e.add_arguments(parser)
        args = parser.parse_args(["--tracker", "file", "--rehearse"])
        closed = []

        @contextlib.contextmanager
        def core(name, **_kwargs):
            yield types.SimpleNamespace(id="12345678", env={}, rpc=lambda *_: {"address": "t1"})
            closed.append(name)

        class NoThread:
            def __init__(self, *_args):
                pass

            def start(self):
                raise RuntimeError("can't start new thread")

        loaded = types.SimpleNamespace(team_key=lambda _: "team", open_log=lambda _: None, LogDamage=factory.LogDamage)
        fixture = types.SimpleNamespace(root=pathlib.Path("/scratch/work"))
        rodeo = unittest.mock.Mock()
        with (patch.object(e2e.shutil, "copytree"), patch.object(e2e, "load_factory", return_value=loaded),
              patch.object(e2e, "make_local", return_value=fixture), patch.object(e2e, "write_formation"),
              patch.object(e2e, "ready_command", return_value="true"),
              patch.object(e2e, "fake_harness", return_value=(["fake"], {"XDG_CACHE_HOME": "/scratch/cache"})),
              patch.object(e2e, "Sampler", NoThread), contextlib.redirect_stdout(io.StringIO()) as output):
            self.assertEqual(e2e.run(args, core, rodeo, factory.SKILL, "hc"), 2)
        result = json.loads(output.getvalue())
        self.assertEqual((result["mode"], result["status"]), ("fixture", "not_run"))
        self.assertEqual(result["detail"], "the operator sampler could not start: can't start new thread")
        self.assertEqual({r["name"]: r["status"] for r in result["rows"]}["quiet-then-chase"], "not_run")
        self.assertEqual(closed, ["e2edrv", "e2eqa"])
        rodeo.assert_not_called()

    def test_shutdown_joins_an_in_flight_read_or_reports_it(self):
        for label, timeout, stopped in (("read ends in time", 5, True), ("read outlives the join", 0.05, False)):
            with self.subTest(label):
                entered, release = threading.Event(), threading.Event()

                def rpc(method, *params):
                    entered.set()
                    release.wait(5)
                    return {"terminals": []}
                reads = [self.records()]
                log = types.SimpleNamespace(read=lambda offset: (reads.pop() if reads else [], offset + 100))
                sampler = e2e.Sampler(types.SimpleNamespace(rpc=rpc), types.SimpleNamespace(open_log=lambda _: log),
                                      self.STATE, interval=0.01)
                sampler.start()
                self.assertTrue(entered.wait(5))
                if stopped:
                    threading.Timer(0.1, release.set).start()
                sampler.stop(timeout)
                try:
                    self.assertEqual(sampler.is_alive(), not stopped)
                    if stopped:
                        self.assertIsNone(sampler.error)
                    else:
                        self.assertRegex(str(sampler.error), "did not stop: a log or core read was still in flight")
                        with self.assertRaisesRegex(RuntimeError, "operator sampler failed: it did not stop"):
                            sampler.witness(5, "lead-dev")
                finally:
                    release.set()
                    sampler.join(5)

    def test_a_sampler_that_does_not_stop_fails_the_real_run(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            parser = argparse.ArgumentParser()
            e2e.add_arguments(parser)
            args = parser.parse_args(["--tracker", "file", "--json", str(root / "result.json")])
            team = types.SimpleNamespace(
                dir=root, skill=factory.SKILL, script=factory.SCRIPT, operator_start={},
                adapter=types.SimpleNamespace(model=lambda _: "qa", version=lambda _: "test"),
                qa=types.SimpleNamespace(id="12345678", installed=[], installed_seen=lambda roots, harness_of: []),
                harness_of=lambda record: None, env={"XDG_CACHE_HOME": str(root / "cache")},
                call=unittest.mock.Mock(return_value=(0, "")))

            @contextlib.contextmanager
            def real_team(*_args, setup, **_kwargs):
                setup(team)
                yield team

            class Stuck:
                def __init__(self, *_args):
                    self.error = None

                def start(self):
                    pass

                def stop(self):
                    self.error = RuntimeError("it did not stop: a log or core read was still in flight")

            def collect(_collector, observer, _move, _deadline, _checkpoint):
                self.assertIsInstance(observer.sampler, Stuck)
                return [{"name": "every-row", "status": "pass"}]

            with (patch.object(live, "QATeam", real_team), patch.object(live, "_versions", return_value={}),
                  patch.object(live, "_operator_start", return_value=True), patch.object(live, "_operator_tab"),
                  patch.object(live, "_rodeo", return_value=types.SimpleNamespace(paste=unittest.mock.Mock())),
                  patch.object(e2e, "collect_run", collect), patch.object(e2e, "Sampler", Stuck)):
                result = e2e.run_real(args, live)
            self.assertEqual(result["status"], "fail")
            self.assertIn("the operator sampler failed: it did not stop", result["detail"])
            self.assertIn("did not stop", result["sampler_error"])
            team.call.assert_called_once_with("down", timeout=60)

    def test_a_constructed_fault_without_matching_proof_cannot_pass(self):
        sample = E2EJudgeTests().normal()
        first = sample.tickets[0]
        self.assertEqual(e2e.interrupt_row(sample, first)["status"], "pass")
        broken = (
            None, {}, {**PROOF, "order": ["working", "receipt", "ended"]},
            {**PROOF, "receipt": {**PROOF["receipt"], "message": 4}},
            {**PROOF, "receipt": {**PROOF["receipt"], "terminal": "t9"}},
            {**PROOF, "receipt": {**PROOF["receipt"], "turn": 2}},
            {**PROOF, "working": {**PROOF["working"], "at": 99.0}},
            {**PROOF, "ended": {**PROOF["ended"], "at": 100.1}},
            {**PROOF, "ended": {**PROOF["ended"], "turn": 0}},
            {**PROOF, "ended": {**PROOF["ended"], "terminal": "t8"}},
            {**PROOF, "working": {k: v for k, v in PROOF["working"].items() if k != "at"}},
            {**PROOF, "receipt": {k: v for k, v in PROOF["receipt"].items() if k != "log_cutoff"}},
            {**PROOF, "receipt": {**PROOF["receipt"], "log_cutoff": True}},
            {**PROOF, "receipt": {**PROOF["receipt"], "started": False}},
            {**PROOF, "receipt": {k: v for k, v in PROOF["receipt"].items() if k != "started"}},
        )
        for proof in broken:
            with self.subTest(proof=proof):
                evidence = replace(sample, interrupt=replace(sample.interrupt, operator=proof))
                verdict = e2e.interrupt_row(evidence, first)
                self.assertEqual(verdict["status"], "fail")
                self.assertTrue(e2e.interrupt_proof(evidence.interrupt, evidence.messages))
        self.assertIs(sample.messages[0].started, True)
        for started in (False, None):
            with self.subTest(started=started):
                messages = (replace(sample.messages[0], started=started), *sample.messages[1:])
                self.assertEqual(e2e.interrupt_row(replace(sample, messages=messages), first)["status"], "fail")


def _qa_check(**fields):
    return {"id": "QA-900", "rule": "a rule", "source": "#1", **fields}


def _saved(root, *, facts, records, inputs=None, events=(), snapshots=None, stopped=None):
    """A small saved replay evidence folder: what qa.py judge reads, written as a run writes it."""
    root.mkdir(parents=True, exist_ok=True)
    cutoff = root / "snap-120000-cutoff"
    cutoff.mkdir()
    data = "".join(json.dumps(r) + "\n" for r in records).encode()
    (cutoff / "log.jsonl").write_bytes(data)
    snapshot_events = []
    for label, (snap_records, terminals, work) in (snapshots or {}).items():
        folder = root / f"snap-110000-{label}"
        folder.mkdir()
        snap = "".join(json.dumps(r) + "\n" for r in snap_records).encode()
        (folder / "log.jsonl").write_bytes(snap)
        (folder / "terminals.json").write_text(json.dumps(terminals))
        (folder / "work.json").write_text(json.dumps(work))
        snapshot_events.append({"event": "snapshot", "label": label, "folder": folder.name, "log_offset": len(snap),
                                "log_sha256": hashlib.sha256(snap).hexdigest(), "tail_incomplete": 0})
    manifest = {"facts": facts, "cutoff": {"folder": cutoff.name, "log_offset": len(data),
                                           "log_sha256": hashlib.sha256(data).hexdigest(), "tail_incomplete": 0},
                "formation": {"operator": {"harness": "claude"}, "members": {
                    "lead-dev": {"harness": "codex"}, "reviewer": {"harness": "codex"}, "pm": {"harness": "pi"}}}}
    if stopped:
        manifest["stopped"] = stopped
    (root / "manifest.json").write_text(json.dumps(manifest))
    if inputs is not None:
        (root / "inputs.json").write_text(json.dumps(inputs))
    (root / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in [*events, *snapshot_events]))
    return root


def _outside_checkouts():
    """A writable place that is neither under /tmp nor in a checkout, wherever this checkout lives, or None."""
    for base in (pathlib.Path.home() / ".cache", pathlib.Path.home(), qa.ROOT.parent):
        base = base.resolve()
        if (base.is_dir() and os.access(base, os.W_OK) and pathlib.Path("/tmp") not in (base, *base.parents)
                and qa.ROOT.resolve() not in (base, *base.parents)):
            return base
    return None


def _append_cutoff(folder, records):
    """Append records to a saved cutoff log as a later run would have written them, keeping its recorded length and
    SHA-256 in step."""
    log = next(folder.glob("snap-*-cutoff")) / "log.jsonl"
    with log.open("a") as stream:
        stream.write("".join(json.dumps(r) + "\n" for r in records))
    data = log.read_bytes()
    manifest = json.loads((folder / "manifest.json").read_text())
    manifest["cutoff"].update(log_offset=len(data), log_sha256=hashlib.sha256(data).hexdigest())
    (folder / "manifest.json").write_text(json.dumps(manifest))
    return log


def _msg(ident, sender, to, text, **extra):
    return [{"t": "msg", "id": ident, "at": "2026-12-03T12:00:00Z", "from": sender, "to": list(to), "kind": "say",
             "text": text, **extra}, {"t": "ok", "id": ident}]


def _out(ident, to, outcome, **extra):
    return {"t": "out", "id": ident, "to": to, "o": outcome, **extra}


def _typed(records, recipient, ids, *, line=7, leads=None):
    """inputs.json's record of one input holding these messages whole, as Factory types them."""
    msgs = {r["id"]: r for r in records if r["t"] == "msg"}
    text = "\n".join(factory.pane_message(msgs[i], recipient, (leads or {}).get(i, ())) for i in ids)
    return {"transcript": 0, "harness": "codex", "member": recipient, "line": line, "length": len(text.encode()),
            "sha256": hashlib.sha256(text.encode()).hexdigest(),
            **replay.match_envelopes(text, list(msgs.values()), factory.message_header)}


class QaGateTests(unittest.TestCase):
    """The QA gate (specs/projects/factory/phase_plans/qa_gate.md): checklist, runner, verdicts and evidence."""

    def test_the_checklist_is_well_formed(self):
        checks = qa.load()
        found = qa.problems(checks, tests=qa.unit_tests(), cases=qa.known_cases(), assertions=qa.known_assertions(),
                            live=live)
        self.assertEqual(found, [])
        self.assertGreaterEqual(len(checks), 30)
        for check in checks:
            if check["by"] == "live":     # PROOF_NEEDED only names fields: it never counts as a validator
                self.assertIsNotNone(qa.live_validator(check, live), check["id"])

    def test_problems_name_every_malformed_row(self):
        tests, cases = {"A.test_one"}, {16: {"deferred-update"}, 2: {"idle-report"}}
        assertions = {"updates": {"notes_ride_in_full"}}
        rows = [_qa_check(id="QA-1", by="unit", test="A.test_one"),
                _qa_check(id="QA-002", by="unit", test="A.test_missing"),
                _qa_check(id="QA-002", by="unit", test="A.test_one"),
                _qa_check(id="QA-003", by="live", case=16, subcase="nope", role="operator", harnesses=["claude"]),
                _qa_check(id="QA-004", by="live", case=2, subcase="idle-report", role="member", harnesses=["codex"]),
                _qa_check(id="QA-005", by="replay", scenario="updates", **{"assert": "missing"}),
                _qa_check(id="QA-006", by="unexercised", why=" "),
                _qa_check(id="QA-007", by="e2e", tracker="github", operator="claude"),
                _qa_check(id="QA-008", by="maybe"), _qa_check(id="QA-009", by="unit", test="A.test_one",
                                                              observed="yes")]
        found = "\n".join(qa.problems(rows, tests=tests, cases=cases, assertions=assertions, live=live))
        for fragment in ("QA-1): id must look like", "no test A.test_missing", "id is used twice",
                         "no subcase nope", "no saved-proof validator for 2 idle-report", "no assertion missing",
                         "needs a reason", "only the file tracker", "by must be one of", "observed must be"):
            self.assertIn(fragment, found)

    def _run(self, root, verdicts):
        """qa.py run --fake on the unit rows, with the unit results given, into root."""
        checks = [_qa_check(id="QA-001", by="unit", test="A.test_one"),
                  _qa_check(id="QA-002", by="live", case=16, subcase="deferred-update", role="operator",
                            harnesses=["claude"])]
        args = argparse.Namespace(candidate=str(qa.ROOT), real=False, only=None, sha=None,
                                  evidence=str(root / f"evidence-{len(list(root.glob('evidence-*')))}"),
                                  results=str(root / "results"))
        with (patch.object(qa, "run_unit_tests", return_value={"A.test_one": verdicts}),
              patch.object(qa, "private_folder", side_effect=lambda p, c: pathlib.Path(p).mkdir(parents=True) or
                           pathlib.Path(p)), contextlib.redirect_stdout(io.StringIO()) as output):
            code = qa.run(args, checks)
        self.assertEqual(code, 0 if verdicts["status"] == "pass" else 1)
        self.assertTrue(output.getvalue().splitlines()[-1].startswith("gate: "))
        return sorted((root / "results").glob("*.json"))

    def test_a_second_attempt_never_overwrites_the_first(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            first = self._run(root, {"status": "fail", "detail": "boom"})
            both = self._run(root, {"status": "pass"})
            self.assertEqual(len(first), 1)
            self.assertEqual(len(both), 2)
            self.assertIn(first[0], both)
            sha = json.loads(first[0].read_text())["candidate"]
            path, newest = qa.newest_complete(sha, "fake", root / "results")
            self.assertEqual(newest["rows"][0]["verdict"], "pass")
            self.assertEqual(json.loads(first[0].read_text())["rows"][0]["verdict"], "fail")
            incomplete = dict(newest, complete=False, run_id=newest["run_id"] + "z")
            qa.write_result(root / "results" / f"{sha}-fake-{incomplete['run_id']}.json", incomplete)
            self.assertEqual(qa.newest_complete(sha, "fake", root / "results")[0], path)
            self.assertEqual(len(qa.attempts(sha, "fake", root / "results")), 3)

    def test_result_names_candidate_checks_and_runner(self):
        with tempfile.TemporaryDirectory() as directory:
            path, = self._run(pathlib.Path(directory), {"status": "pass"})
            data = json.loads(path.read_text())
        self.assertRegex(data["candidate"], r"^[0-9a-f]{40}$")
        self.assertTrue(path.name.startswith(f"{data['candidate']}-fake-{data['run_id']}"))
        self.assertTrue(data["complete"] and data["started"] and data["finished"] and data["factory_version"])
        for name in ("qa.toml", "qa.py", "replay.py", "live.py", "e2e.py"):
            self.assertRegex(data["hashes"][name], r"^[0-9a-f]{64}$")
        self.assertEqual([r["verdict"] for r in data["rows"]], ["pass", "not_run"])
        self.assertEqual(data["rows"][1]["reason"], "real mode only")

    def test_not_run_is_never_pass(self):
        check = _qa_check(id="QA-001", by="unit", test="A.t")
        self.assertEqual(qa.judge_unit(check, {"A.t": {"status": "skipped", "detail": "real hc only"}})["verdict"],
                         "not_run")
        self.assertEqual(qa.judge_unit(check, {})["verdict"], "not_run")
        with self.assertRaises(ValueError):
            qa.verdict(check, "not_run")              # a reason is required
        self.assertEqual(qa.fold(["pass", "not_run"]), "not_run")
        self.assertEqual(qa.fold([]), "not_run")
        old = {"mode": "real", "rows": [{"id": "QA-001", "verdict": "pass", "observed": False}]}
        new = {"mode": "real", "rows": [{"id": "QA-001", "verdict": "not_run", "observed": False}]}
        self.assertEqual(qa.compare(old, new, out=lambda line: None), 1)

    def test_live_row_folds_harnesses(self):
        self.assertEqual(qa.fold(["pass", "fail", "not_run"]), "fail")
        self.assertEqual(qa.fold(["pass", "pass"]), "pass")
        check = _qa_check(id="QA-001", by="live", case=11, subcase="drop-one", role="member",
                          harnesses=["codex", "claude"])
        proof = self.DROP_ONE
        with tempfile.TemporaryDirectory() as directory:
            folder = pathlib.Path(directory)
            (folder / "live").mkdir()
            for harness, status in (("codex", "pass"), ("claude", "pass")):
                (folder / "live" / f"member-{harness}.json").write_text(json.dumps({"rows": [
                    {"case": 11, "subcase": "drop-one", "role": "member", "harness": harness, "status": status,
                     "proof": proof}]}))
            self.assertEqual(qa.judge_live(check, folder)["verdict"], "pass")
            (folder / "live" / "member-claude.json").unlink()
            row = qa.judge_live(check, folder)
            self.assertEqual((row["verdict"], row["reason"]), ("not_run", "claude: no saved row"))

    def test_compare_prints_only_changes(self):
        old = {"mode": "real", "rows": [{"id": "QA-001", "verdict": "pass", "observed": False},
                                        {"id": "QA-002", "verdict": "fail", "observed": False},
                                        {"id": "QA-003", "verdict": "pass", "observed": True}]}
        new = {"mode": "real", "rows": [{"id": "QA-001", "verdict": "pass", "observed": False},
                                        {"id": "QA-002", "verdict": "pass", "observed": False},
                                        {"id": "QA-003", "verdict": "fail", "observed": True},
                                        {"id": "QA-004", "verdict": "not_run", "observed": False}]}
        lines = []
        self.assertEqual(qa.compare(old, new, out=lines.append), 0)
        self.assertEqual(lines, ["QA-002: fail -> pass", "QA-004: absent -> not_run", "QA-003 (observed): pass -> fail"])
        lines.clear()
        self.assertEqual(qa.compare(old, old, out=lines.append), 0)
        self.assertEqual(lines, ["no verdict changed"])
        with self.assertRaises(SystemExit):
            qa.compare(old, {**new, "mode": "fake"}, out=lines.append)

    def test_compare_fails_when_a_gate_row_leaves_pass(self):
        old = {"mode": "real", "rows": [{"id": "QA-001", "verdict": "pass", "observed": False}]}
        for after in ("fail", "not_run"):
            new = {"mode": "real", "rows": [{"id": "QA-001", "verdict": after, "observed": False}]}
            self.assertEqual(qa.compare(old, new, out=lambda line: None), 1)
        self.assertEqual(qa.compare(old, {"mode": "real", "rows": []}, out=lambda line: None), 1)

    def test_observed_row_never_fails_the_gate(self):
        old = {"mode": "real", "rows": [{"id": "QA-001", "verdict": "pass", "observed": True}]}
        new = {"mode": "real", "rows": [{"id": "QA-001", "verdict": "fail", "observed": True}]}
        self.assertEqual(qa.compare(old, new, out=lambda line: None), 0)
        row = qa.verdict(_qa_check(id="QA-001", by="replay", observed=True), "fail", "did not find it")
        self.assertTrue(row["observed"])

    def test_real_run_refuses_a_dirty_or_moved_candidate(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = pathlib.Path(directory)
            for args in (("init", "-q", "-b", "main"), ("config", "user.name", "qa"),
                         ("config", "user.email", "qa@example.invalid"), ("commit", "-q", "--allow-empty", "-m", "a")):
                subprocess.run(["git", "-C", str(repo), *args], check=True)
            head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True,
                                  check=True).stdout.strip()
            self.assertIn("the candidate must be a detached checkout", qa.candidate_problems(repo))
            subprocess.run(["git", "-C", str(repo), "checkout", "-q", "--detach"], check=True)
            self.assertEqual(qa.candidate_problems(repo, head[:7]), [])
            self.assertIn("not 0000000", " ".join(qa.candidate_problems(repo, "0000000")))
            (repo / "stray.txt").write_text("x")
            self.assertIn("the candidate has changes or untracked files", qa.candidate_problems(repo))
            args = argparse.Namespace(candidate=str(repo), real=True, only=None, sha=head, evidence=None,
                                      results=str(repo / "results"))
            with self.assertRaisesRegex(SystemExit, "refused: the candidate has changes"):
                qa.run(args, [_qa_check(id="QA-001", by="unit", test="A.t")])
            self.assertFalse((repo / "results").exists())

    # ------------------------------------------------------------ saved proof

    DROP_ONE = {"held_as": "busy", "ids": [4, 5, 6], "queued_before_drop": True, "drop_exit": 0,
                "drop_output": "message 5 for @lead-dev: dropped", "acted": ["a", "c"],
                "outcomes": [["delivered", None], ["dropped", "dropped by @operator"], ["delivered", None]]}
    REPLACE_WAITING = {"held_as": "busy", "old": 3, "new": 4, "queued_before_replace": True, "say_line": True,
                       "outcomes": {"old": ["dropped", "replaced by message 4"], "new": ["delivered", None]},
                       "receipt": ["tok-new"]}
    PENDING_RESTART = {"keeper_replaced": True, "typed_while_blocked": False, "counts": [1, 1],
                       "queued_blocked_before_kill": True, "queued_after_restart": True,
                       "final_outcomes": [["delivered", None], ["delivered", None]], "notes": {"before": 1, "after": 1}}

    def test_the_blocked_restart_row_is_judged_from_the_omp_member(self):
        """#327, QA-092: QA-059 needs a real member that reports blocked. The Codex member did not in this profile,
        so the row names omp, and it is judged from the omp member's saved row alone."""
        row = next(check for check in qa.load() if check["id"] == "QA-059")
        self.assertEqual((row["by"], row["case"], row["subcase"], row["role"], row["harnesses"]),
                         ("live", 7, "pending-restart", "member", ["omp"]))
        self.assertNotIn("observed", row)

        def saved(harness, status, proof=None, reason=None):
            return harness, {"case": 7, "subcase": "pending-restart", "role": "member", "harness": harness,
                             "status": status, "proof": proof, "reason": reason}
        codex_pass = saved("codex", "pass", self.PENDING_RESTART)
        cases = [([saved("omp", "pass", self.PENDING_RESTART),
                   saved("codex", "not_run", None, "never reported blocked")], "pass", None),
                 ([saved("omp", "not_run", None, "the lead-dev never reported blocked (last idle)"), codex_pass],
                  "not_run", "omp: the lead-dev never reported blocked (last idle)"),
                 ([codex_pass], "not_run", "omp: no saved row"),
                 ([saved("omp", "fail", {**self.PENDING_RESTART, "counts": [2, 1]}, "acted twice")], "fail",
                  "omp: acted twice")]
        for rows, expected, reason in cases:
            with self.subTest(saved=[(harness, r["status"]) for harness, r in rows]), \
                    tempfile.TemporaryDirectory() as directory:
                (pathlib.Path(directory) / "live").mkdir()
                for harness, saved_row in rows:
                    (pathlib.Path(directory) / "live" / f"member-{harness}.json").write_text(
                        json.dumps({"rows": [saved_row]}))
                judged = qa.judge_live(row, directory)
                self.assertEqual((judged["verdict"], judged.get("reason")), (expected, reason))
                self.assertEqual(judged["refs"], ["member-omp.json: case 7 pending-restart omp"])

    def test_new_live_rows_are_judged_from_their_saved_proofs(self):
        resume = _qa_check(id="QA-1", by="live", case=6, subcase="resume", role="member", harnesses=["c"])
        pending = _qa_check(id="QA-2", by="live", case=7, subcase="pending-restart", role="member", harnesses=["c"])
        latency = _qa_check(id="QA-3", by="live", case=10, subcase="idle-latency", role="member", harnesses=["c"])
        mentions = _qa_check(id="QA-4", by="live", case=13, subcase="claude-mentions", role="member", harnesses=["c"])
        cycled = {"down_exit": 0, "up_exit": 0, "replaced": True, "resumed": True}
        restart = self.PENDING_RESTART
        trials = {"trials": [{"idle": True, "seconds": 1.2, "outcome": "delivered"}] * 3}
        facts = {k: {"peer_mention": k == "legacy_header", "literal": True, "native_send": False}
                 for k in ("legacy_header", "sole_body_mention", "bare_header", "bare_body_with_literals")}
        cases = [(resume, cycled, "pass", "pass"), (resume, {**cycled, "resumed": False}, "pass", "not_run"),
                 (resume, {**cycled, "resumed": False}, "fail", "fail"),
                 (pending, restart, "pass", "pass"), (pending, {**restart, "counts": [2, 1]}, "fail", "fail"),
                 (pending, {k: v for k, v in restart.items() if k != "notes"}, "pass", "not_run"),
                 (latency, trials, "pass", "pass"), (latency, {"trials": []}, "pass", "not_run"),
                 (latency, {"trials": [{"idle": True, "seconds": 90, "outcome": "not delivered"}] * 3}, "fail", "fail"),
                 (mentions, facts, "pass", "pass"),
                 (mentions, {**facts, "bare_header": {**facts["bare_header"], "peer_mention": True}}, "fail", "fail"),
                 (mentions, {k: v for k, v in facts.items() if k != "bare_header"}, "pass", "not_run")]
        for check, proof, status, expected in cases:
            with self.subTest(check=check["subcase"], status=status, proof=proof):
                row = {"case": check["case"], "subcase": check["subcase"], "role": "member", "harness": "c",
                       "status": status, "proof": proof, "reason": "saved"}
                self.assertEqual(qa.judge_live_row(check, row, live)[0], expected)

    def test_long_messages_start_is_judged_from_both_briefs(self):
        """#316, QA-089: the startup brief and the brief sent again each started a turn on the member's terminal,
        both 100 lines or more, and the long message's markers came in order. A brief held unsent fails; a field the
        driver could not read is not_run."""
        check = _qa_check(id="QA-1", by="live", case=7, subcase="multiline", fact="long-messages-start",
                          role="member", harnesses=["omp"])
        brief = {"id": 1, "lines": 120, "o": "delivered", "started": True, "turn": 0, "term": "t2"}
        proof = {"order": [0, 1, 2], "briefs": {"initial": brief, "resent": {**brief, "id": 4}, "resend_exit": 0,
                                                "member_term": "t2"}}

        def with_brief(which, **changes):
            return {**proof, "briefs": {**proof["briefs"], which: {**proof["briefs"][which], **changes}}}
        cases = [(proof, "pass"), (with_brief("initial", started=False), "fail"),
                 (with_brief("resent", started=False), "fail"), (with_brief("initial", lines=40), "fail"),
                 (with_brief("resent", term="t9"), "fail"), (with_brief("resent", id=1), "fail"),
                 ({**proof, "order": []}, "fail"), ({"order": [0, 1, 2]}, "not_run"),
                 (with_brief("resent", started=None), "not_run"),
                 ({**proof, "briefs": {**proof["briefs"], "resent": None}}, "not_run")]
        for saved_proof, expected in cases:
            with self.subTest(proof=saved_proof):
                row = {"case": 7, "subcase": "multiline", "role": "member", "harness": "omp", "status": "pass",
                       "proof": saved_proof, "reason": None}
                self.assertEqual(qa.judge_live_row(check, row, live)[0], expected)

    def test_judge_current_rejudges_with_todays_files_and_writes_nothing_of_the_run(self):
        check = _qa_check(id="QA-001", by="unit", test="A.t")
        with tempfile.TemporaryDirectory() as directory:
            folder = pathlib.Path(directory) / "evidence"
            folder.mkdir()
            qa.write_result(folder / "unit.json", {"A.t": {"status": "pass"}})
            result = pathlib.Path(directory) / "result.json"
            result.write_text('{"rows": []}\n')
            recorded = {**qa.runner_hashes(), "qa.toml": "0" * 64}
            qa.write_result(folder / "run.json", {"mode": "fake", "checks": ["QA-001"], "hashes": recorded,
                                                  "result": str(result)})
            before = {p.name: p.read_bytes() for p in folder.iterdir()}
            rows, *_ = qa.judge_saved(folder, [check])
            self.assertEqual(rows[0]["verdict"], "not_run")
            rows, mode, hashes, differ = qa.judge_saved(folder, [check], current=True)
            self.assertEqual((rows[0]["verdict"], differ, hashes), ("pass", ["qa.toml"], recorded))
            out = pathlib.Path(directory) / "judged.json"
            with (patch.object(qa, "load", return_value=[check]), patch.object(qa, "validate"),
                  contextlib.redirect_stdout(io.StringIO()) as printed):
                code = qa.main(["judge", str(folder), "--current", "--out", str(out)])
            self.assertEqual(printed.getvalue().splitlines()[0],
                             "judged with the current files, not the run's: qa.toml")
            self.assertEqual(code, 0)
            saved = json.loads(out.read_text())
            self.assertEqual((saved["run_hashes"], saved["current_hashes"]), (recorded, qa.runner_hashes()))
            self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, before)
            self.assertEqual(result.read_text(), '{"rows": []}\n')

    def test_judge_never_writes_over_the_runs_own_files(self):
        """@reviewer: --out naming the run's result (directly, by symlink, relatively or by hard link) or anything in
        its evidence folder is refused before anything is written; a separate output succeeds."""
        check = _qa_check(id="QA-001", by="unit", test="A.t")
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            folder, results = root / "evidence", root / "results"
            folder.mkdir()
            results.mkdir()
            result = results / "sha-fake-r1.json"
            result.write_text("SENTINEL\n")
            qa.write_result(folder / "unit.json", {"A.t": {"status": "pass"}})
            qa.write_result(folder / "run.json", {"mode": "fake", "checks": ["QA-001"], "result": str(result),
                                                  "hashes": {**qa.runner_hashes(), "qa.toml": "0" * 64}})
            (root / "alias.json").symlink_to(result)
            os.link(result, root / "hard.json")
            cwd = os.getcwd()
            os.chdir(root)
            try:
                for target in (str(result), str(root / "alias.json"), "results/sha-fake-r1.json", str(root / "hard.json"),
                               str(folder / "judged.json"), str(folder)):
                    with self.subTest(target=target), self.assertRaises(SystemExit), \
                            patch.object(qa, "load", return_value=[check]), patch.object(qa, "validate"), \
                            contextlib.redirect_stdout(io.StringIO()):
                        qa.main(["judge", str(folder), "--current", "--out", target])
            finally:
                os.chdir(cwd)
            self.assertEqual(result.read_text(), "SENTINEL\n")
            self.assertFalse((folder / "judged.json").exists())
            with (patch.object(qa, "load", return_value=[check]), patch.object(qa, "validate"),
                  contextlib.redirect_stdout(io.StringIO())):
                self.assertEqual(qa.main(["judge", str(folder), "--current", "--out", str(root / "judged.json")]), 0)
            self.assertEqual(json.loads((root / "judged.json").read_text())["rows"][0]["verdict"], "pass")
            self.assertEqual(result.read_text(), "SENTINEL\n")
            with (patch.object(qa, "load", return_value=[check]), patch.object(qa, "validate"),
                  contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(SystemExit, "already exists")):
                qa.main(["judge", str(folder), "--current", "--out", str(root / "judged.json")])   # never replaced
            self.assertEqual(json.loads((root / "judged.json").read_text())["rows"][0]["verdict"], "pass")

    def test_results_go_beside_the_evidence_never_into_the_candidate(self):
        with patch.dict(os.environ, {"XDG_STATE_HOME": "/state"}):
            self.assertEqual(qa.results_folder(None, qa.ROOT), pathlib.Path("/state/factory-qa/results"))
            self.assertEqual(qa.default_evidence("r1"), pathlib.Path("/state/factory-qa/r1"))
        with self.assertRaisesRegex(SystemExit, "outside the candidate checkout"):
            qa.results_folder(str(qa.ROOT / "tests" / "qa-results"), qa.ROOT)
        self.assertEqual(qa.results_folder("/elsewhere/results", qa.ROOT), pathlib.Path("/elsewhere/results"))
        with tempfile.TemporaryDirectory() as directory:            # @reviewer: a state folder linked into the candidate
            candidate = pathlib.Path(directory) / "candidate"
            (candidate / "inside").mkdir(parents=True)
            state = pathlib.Path(directory) / "state"
            state.symlink_to(candidate / "inside")
            with patch.dict(os.environ, {"XDG_STATE_HOME": str(state)}), \
                    self.assertRaisesRegex(SystemExit, "outside the candidate checkout"):
                qa.results_folder(None, candidate)

    def test_compare_prints_changes_in_file_order(self):
        old = {"mode": "real", "rows": [{"id": i, "verdict": "pass", "observed": False} for i in ("QA-001", "QA-060")]}
        new = {"mode": "real", "rows": [{"id": i, "verdict": "fail", "observed": False} for i in ("QA-001", "QA-060")]}
        lines = []
        qa.compare(old, new, out=lines.append, order=["QA-060", "QA-001"])
        self.assertEqual(lines, ["QA-060: pass -> fail", "QA-001: pass -> fail"])

    def test_claude_queued_input_is_read_once(self):
        """A message typed while Claude Code worked: enqueue, remove, then the queued_command attachment; another:
        enqueue, dequeue, then a user record. Exactly two inputs; queue-operation records are never input."""
        first, second = "[message 3 | from pm | to operator | sent x]\nnote\n", "[message 4 | from a | to operator]\nb"
        records = [{"type": "queue-operation", "operation": "enqueue", "content": first},
                   {"type": "queue-operation", "operation": "remove", "content": first},
                   {"type": "attachment", "attachment": {"type": "queued_command", "prompt": first,
                                                         "commandMode": "prompt", "origin": {"kind": "human"}}},
                   {"type": "queue-operation", "operation": "enqueue", "content": second},
                   {"type": "queue-operation", "operation": "dequeue"},
                   {"type": "user", "message": {"role": "user", "content": second}},
                   {"type": "attachment", "attachment": {"type": "queued_command", "prompt": first,
                                                         "commandMode": "bash", "origin": {"kind": "human"}}},
                   {"type": "attachment", "attachment": {"type": "queued_command", "prompt": first,
                                                         "commandMode": "prompt", "origin": {"kind": "agent"}}},
                   {"type": "attachment", "attachment": {"type": "peer_mention", "mention": "@pm"}}]
        self.assertEqual([live._user_text(r) for r in records if live._user_text(r)], [first, second])
        self.assertEqual(replay.parse_jsonl(b'{"a": 1}\n\n{"b"'), [{"a": 1}, "", None])

    def test_live_rows_claim_only_what_their_proof_shows(self):
        """QA-027 and QA-028 claim outcomes only; which copy was acted on, and in what order, is decided by the unit
        tests their rules point to (QA-005, QA-008), with the inverted and misidentified cases there."""
        rows = {c["id"]: c for c in qa.load()}
        self.assertNotIn("QA-027", rows)                          # dropped: QA-005 and QA-041 say more
        self.assertIn("QA-008", rows["QA-028"]["rule"])
        waiting = _qa_check(id="QA-1", by="live", case=11, subcase="replace-waiting", role="member", harnesses=["c"])
        drop = _qa_check(id="QA-2", by="live", case=11, subcase="drop-one", role="member", harnesses=["c"])
        cases = [
            (waiting, self.REPLACE_WAITING, "pass", "pass"),
            (waiting, {**self.REPLACE_WAITING, "receipt": ["tok-old"]}, "pass", "pass"),      # tokens prove nothing
            (waiting, {**self.REPLACE_WAITING, "outcomes": {"old": ["delivered", None],
                                                             "new": ["dropped", "replaced by message 3"]}}, "pass",
             "not_run"),                                                                   # inverted outcomes
            (waiting, {**self.REPLACE_WAITING, "outcomes": {"old": ["dropped", "replaced by message 9"],
                                                             "new": ["delivered", None]}}, "fail", "fail"),
            (drop, self.DROP_ONE, "pass", "pass"),
            (drop, {**self.DROP_ONE, "drop_output": "message 4 for @lead-dev: dropped"}, "pass", "not_run"),
            (drop, {**self.DROP_ONE, "outcomes": [["dropped", "dropped by @operator"], ["delivered", None],
                                                  ["delivered", None]]}, "fail", "fail"),  # the wrong one dropped
            (waiting, {**self.REPLACE_WAITING, "outcomes": {}}, "fail", "not_run"),          # @reviewer's QA-027
            (drop, {**self.DROP_ONE, "ids": []}, "fail", "not_run"),
            (drop, {**self.DROP_ONE, "drop_exit": None}, "fail", "not_run"),
            (waiting, {**self.REPLACE_WAITING, "outcomes": {"old": ["dropped", "replaced by message 4"],
                                                             "new": None}}, "fail", "not_run"),
        ]
        for check, proof, status, expected in cases:
            with self.subTest(check=check["subcase"], proof=proof, status=status):
                row = {"case": 11, "subcase": check["subcase"], "role": "member", "harness": "c", "status": status,
                       "proof": proof, "reason": "saved"}
                self.assertEqual(qa.judge_live_row(check, row, live)[0], expected)

    PROOF = {"peer": "codex", "updates": [3, 4], "wake": 5, "keeper_restart": ["t2", "t9"], "before_turn": 2,
             "pre_wake_turn": 2, "after_turn": 3, "absent": True, "queued": {"3": ["queued", "busy"],
                                                                             "4": ["queued", "busy"]},
             "inbox_proved": True, "input_seen": {"source": "submitted input", "count": 1}, "full_envelopes": True,
             "deliveries": [{"o": "delivered", "term": "t1", "turn": 2, "started": True}] * 3, "actions": ["a", "b"]}

    def _live(self, folder, proof, status="pass", subcase="deferred-update", harness="claude"):
        (folder / "live").mkdir(exist_ok=True)
        row = {"case": 16, "subcase": subcase, "role": "operator", "harness": harness, "status": status,
               "proof": proof}
        if status != "pass":
            row["reason"] = "saved reason"
        (folder / "live" / f"operator-{harness}.json").write_text(json.dumps({"rows": [row]}))

    def test_row_without_saved_proof_rejudges_as_not_run(self):
        check = _qa_check(id="QA-001", by="live", case=16, subcase="deferred-update", role="operator",
                          harnesses=["claude"])
        with tempfile.TemporaryDirectory() as directory:
            folder = pathlib.Path(directory)
            self._live(folder, self.PROOF)
            self.assertEqual(qa.judge_live(check, folder)["verdict"], "pass")
            for label, proof in (("missing", {}), ("incomplete", {k: v for k, v in self.PROOF.items()
                                                                     if k != "full_envelopes"}),
                                 ("contradictory", {**self.PROOF, "full_envelopes": False}),
                                 ("two terminals", {**self.PROOF, "deliveries": [
                                     *self.PROOF["deliveries"][:2], {**self.PROOF["deliveries"][2], "term": "t7"}]}),
                                 ("one update, two receipts, no terminal", {
                                     **self.PROOF, "updates": [3], "queued": {"3": ["queued", "busy"]},
                                     "deliveries": [{"o": "delivered", "turn": 2, "started": True}] * 2}),
                                 ("an unreadable proof", {**self.PROOF, "queued": ["not", "a", "map"]})):
                with self.subTest(label):
                    self._live(folder, proof)
                    self.assertEqual(qa.judge_live(check, folder)["verdict"], "not_run")
            self._live(folder, {**self.PROOF, "full_envelopes": False}, status="fail")
            self.assertEqual(qa.judge_live(check, folder)["verdict"], "fail")          # a supported fail
            self._live(folder, self.PROOF, status="fail")
            self.assertIn("saved fail is contradicted", qa.judge_live(check, folder)["reason"])
            self._live(folder, {k: v for k, v in self.PROOF.items() if k != "absent"}, status="fail")
            self.assertIn("lacks absent", qa.judge_live(check, folder)["reason"])
            overflow = _qa_check(id="QA-002", by="live", case=16, subcase="deferred-overflow", role="operator",
                                 harnesses=["codex"])
            good = {"update": 6, "waking_id": 7, "quiet_note": 8, "quiet_counted": True, "before": {"o": "queued"},
                    "after": {"o": "delivered"}, "waking_receipt": {"o": "delivered", "missed": [6]},
                    "separate_inputs": True}
            for proof, status, expected in ((good, "pass", "pass"), ({**good, "separate_inputs": False}, "pass", "not_run"),
                                            ({**good, "waking_receipt": {"o": "delivered", "missed": [9]}}, "pass",
                                             "not_run"),
                                            ({**good, "separate_inputs": False}, "fail", "fail"),
                                            (good, "fail", "not_run"),
                                            ({k: v for k, v in good.items() if k != "quiet_counted"}, "pass", "not_run")):
                with self.subTest(status=status, proof=proof):
                    self._live(folder, proof, status=status, subcase="deferred-overflow", harness="codex")
                    self.assertEqual(qa.judge_live(overflow, folder)["verdict"], expected)
            fact = _qa_check(id="QA-003", by="live", case=15, subcase="linked-replies", fact="waiver-survives-restart",
                             role="operator", harnesses=["claude"])
            proof = {"waive_exit": 0, "keeper_restart": ["t2", "t5"], "closed_after_restart": True}
            (folder / "live" / "operator-claude.json").write_text(json.dumps({"rows": [
                {"case": 15, "subcase": "linked-replies", "role": "operator", "harness": "claude", "status": "fail",
                 "reason": "another fact failed", "proof": proof}]}))
            self.assertEqual(qa.judge_live(fact, folder)["verdict"], "pass")
            quiet = _qa_check(id="QA-006", by="live", case=15, subcase="linked-replies", fact="quiet-names-missing",
                              role="operator", harnesses=["claude"])
            for proof, expected in (({"note": 5}, "not_run"),
                                    ({"note": 5, "quiet_delivered": None, "quiet_only_missing_reviewer": True},
                                     "not_run"),                                             # @reviewer's case 15
                                    ({"note": 5, "quiet_delivered": True, "quiet_only_missing_reviewer": False}, "fail"),
                                    ({"note": 5, "quiet_delivered": True, "quiet_only_missing_reviewer": True}, "pass")):
                with self.subTest(fact_proof=proof):
                    (folder / "live" / "operator-claude.json").write_text(json.dumps({"rows": [
                        {"case": 15, "subcase": "linked-replies", "role": "operator", "harness": "claude",
                         "status": "pass", "proof": proof}]}))
                    self.assertEqual(qa.judge_live(quiet, folder)["verdict"], expected)
            replay_row = _qa_check(id="QA-004", by="replay", scenario="updates", **{"assert": "notes_ride_in_full"})
            self.assertEqual(qa.judge_replay(replay_row, folder)["verdict"], "not_run")
        e2e_check = _qa_check(id="QA-005", by="e2e", tracker="file", operator="claude")
        sample = E2EJudgeTests().normal()
        rows = e2e.judge(sample)
        with tempfile.TemporaryDirectory() as directory:
            folder = pathlib.Path(directory)
            (folder / "e2e").mkdir()
            (folder / "e2e" / "result.json").write_text(json.dumps({"status": "pass", "rows": rows}))
            snapshot = json.dumps(e2e.evidence_snapshot(sample), allow_nan=False)
            (folder / "e2e" / "evidence.json").write_text(snapshot)
            digest = hashlib.sha256(snapshot.encode()).hexdigest()
            self.assertEqual(qa.judge_e2e(e2e_check, folder, digest)["verdict"], "pass")
            self.assertEqual(qa.judge_e2e(e2e_check, folder, "0" * 64)["verdict"], "not_run")
            removed = json.loads(snapshot)
            del removed["loaded"]
            (folder / "e2e" / "evidence.json").write_text(json.dumps(removed))
            self.assertEqual(qa.judge_e2e(e2e_check, folder)["verdict"], "not_run")
            (folder / "e2e" / "evidence.json").write_text(snapshot)
            for overall, detail, expected in (("fail", "an installed Factory script was run in a QA transcript", "fail"),
                                              ("not_run", "the GitHub workspace needs gh", "not_run"),
                                              (None, None, "not_run"), ("running", None, "not_run")):
                with self.subTest(overall=overall):
                    (folder / "e2e" / "result.json").write_text(json.dumps({"status": overall, "detail": detail,
                                                                             "rows": rows}))
                    row = qa.judge_e2e(e2e_check, folder)
                    self.assertEqual(row["verdict"], expected)
                    if detail:
                        self.assertIn(detail, row["reason"])
            failing = replace(sample, ci_count=0)
            failing_snapshot = json.dumps(e2e.evidence_snapshot(failing), allow_nan=False)
            (folder / "e2e" / "evidence.json").write_text(failing_snapshot)
            (folder / "e2e" / "result.json").write_text(json.dumps({"status": "pass", "rows": e2e.judge(failing)}))
            self.assertIn("status is pass but its rows are not", qa.judge_e2e(e2e_check, folder)["reason"])
            (folder / "e2e" / "result.json").write_text(json.dumps({"status": "fail", "rows": e2e.judge(failing)}))
            self.assertEqual(qa.judge_e2e(e2e_check, folder)["verdict"], "fail")
            (folder / "e2e" / "evidence.json").write_text(snapshot)
            (folder / "e2e" / "result.json").write_text(json.dumps({"status": "pass", "rows": rows[1:]}))
            self.assertIn("differ", qa.judge_e2e(e2e_check, folder)["reason"])
            (folder / "e2e" / "evidence.json").unlink()
            self.assertEqual(qa.judge_e2e(e2e_check, folder)["verdict"], "not_run")
            self.assertEqual(qa.judge_folder(folder, [e2e_check], "real")[0]["reason"],
                             "the run recorded no e2e evidence snapshot")

    # ------------------------------------------------------------ typed input

    def test_header_with_a_missing_or_altered_body_fails(self):
        records = [*_msg(3, "pm", ["operator"], "note one", no_wake=True),
                   *_msg(4, "pm", ["operator"], "note two", no_wake=True),
                   *_msg(5, "lead-dev", ["operator"], "the report"),
                   _out(3, "operator", "delivered", term="t1", turn=2, started=True),
                   _out(4, "operator", "delivered", term="t1", turn=2, started=True),
                   _out(5, "operator", "delivered", term="t1", turn=2, started=True)]
        msgs = [r for r in records if r["t"] == "msg"]
        whole = "\n".join(factory.pane_message(m, "operator") for m in msgs)
        found = replay.match_envelopes(whole, msgs, factory.message_header)
        self.assertEqual([e["id"] for e in found["entries"]], [3, 4, 5])
        self.assertEqual((found["unmatched"], found["ambiguous"]), ([], False))
        altered = whole.replace("note two", "note 2")
        found = replay.match_envelopes(altered, msgs, factory.message_header)
        self.assertEqual([e["id"] for e in found["entries"]], [3, 5])
        self.assertEqual([e["id"] for e in found["unmatched"]], [4])
        headerless = whole.replace("note one\n", "")
        self.assertEqual([e["id"] for e in replay.match_envelopes(headerless, msgs, factory.message_header)
                          ["unmatched"]], [3])
        facts = {"U1": 3, "U2": 4, "R": 5}
        item = {"transcript": 0, "harness": "claude", "member": "operator", "line": 9, "length": 1, "sha256": "0" * 64,
                **replay.match_envelopes(altered, msgs, factory.message_header)}
        with tempfile.TemporaryDirectory() as directory:
            folder = _saved(pathlib.Path(directory) / "s", facts=facts, records=records, inputs=[item])
            status, reason, _ = replay.notes_ride_in_full(folder)
        self.assertEqual(status, "fail")
        self.assertIn("not [3, 4, 5]", reason)

    def test_body_that_quotes_a_header_or_the_overflow_line_is_matched_whole(self):
        quoted = (factory.message_header({"id": 4, "from": "pm", "kind": "say", "at": "2026-12-03T12:00:00Z"},
                                         "operator") + "\nnote two\n"
                  "1 more message (#9) was waiting at this send. Before starting work, read them.")
        records = [*_msg(3, "lead-dev", ["operator"], f"Look at this quote:\n{quoted}"),
                   *_msg(4, "pm", ["operator"], "note two")]
        msgs = [r for r in records if r["t"] == "msg"]
        text = factory.pane_message(msgs[0], "operator")
        found = replay.match_envelopes(text, msgs, factory.message_header)
        self.assertEqual([e["id"] for e in found["entries"]], [3])
        self.assertEqual((found["unmatched"], found["ambiguous"]), ([], False))
        self.assertEqual(found["entries"][0]["body_sha256"], hashlib.sha256(msgs[0]["text"].encode() + b"\n").hexdigest())

    def test_ambiguous_boundaries_are_not_run(self):
        records = [*_msg(3, "pm", ["operator"], "alpha\n[message 4 | from pm | to operator | sent 2026-12-03T12:00:00Z]"),
                   *_msg(4, "pm", ["operator"], "beta\ngamma"),
                   *_msg(5, "lead-dev", ["operator"], "the report"),
                   _out(3, "operator", "delivered", term="t1", turn=2, started=True),
                   _out(4, "operator", "delivered", term="t1", turn=2, started=True),
                   _out(5, "operator", "delivered", term="t1", turn=2, started=True)]
        msgs = [r for r in records if r["t"] == "msg"]
        text = factory.pane_message(msgs[0], "operator") + "beta\ngamma\n" + factory.pane_message(msgs[2], "operator")
        found = replay.match_envelopes(text, msgs, factory.message_header)
        self.assertTrue(found["ambiguous"])
        item = {"transcript": 0, "harness": "claude", "member": "operator", "line": 9, "length": 1, "sha256": "0" * 64,
                **found}
        with tempfile.TemporaryDirectory() as directory:
            folder = _saved(pathlib.Path(directory) / "s", facts={"U1": 3, "U2": 4, "R": 5}, records=records,
                            inputs=[item])
            self.assertEqual(replay.notes_ride_in_full(folder)[0], "not_run")

    # ------------------------------------------------------------ assertions on saved evidence

    def _replace_chain(self, root, *, typed_a=False, lead=True):
        records = [*_msg(3, "operator", ["lead-dev"], "A text"), _out(3, "lead-dev", "queued", why="busy"),
                   *_msg(4, "operator", ["lead-dev"], "B text", replaces=[3]),
                   _out(3, "lead-dev", "dropped", why="replaced by message 4"),
                   *_msg(5, "operator", ["lead-dev"], "C text"),
                   _out(4, "lead-dev", "delivered", term="t3", turn=3, started=True),
                   _out(5, "lead-dev", "delivered", term="t3", turn=3, started=True)]
        leads = {4: ["Replaced before reaching you: #3. Read them with python3 f.py inbox --for lead-dev --id 3."]
                 if lead else []}
        inputs = [_typed(records, "lead-dev", [3, 4, 5] if typed_a else [4, 5], leads=leads)]
        events = [{"event": "driver-read", "args": ["inbox", "--id", "3"], "as": "lead-dev", "exit": 0,
                   "output": "[message 3 | from operator | to lead-dev | sent 2026-12-03T12:00:00Z]\n"
                             "Outcome: dropped (replaced by message 4)\n    A text\n"},
                  {"event": "launch", "member": "lead-dev", "address": "t3", "resumed": False}]
        return _saved(root, facts={"A": 3, "B": 4, "C": 5}, records=records, inputs=inputs, events=events)

    def _updates(self, root, *, ride=True, turn_rose=False):
        records = [*_msg(3, "pm", ["operator"], "note one", no_wake=True),
                   *_msg(4, "pm", ["operator"], "note two", no_wake=True)]
        waiting = list(records)
        records += [*_msg(5, "lead-dev", ["operator"], "the report")]
        for ident in (3, 4, 5):
            records.append(_out(ident, "operator", "delivered", term="t1", turn=4 if ride or ident == 5 else 5,
                                started=True))
        inputs = ([_typed(records, "operator", [3, 4, 5])] if ride
                  else [_typed(records, "operator", [3, 4], line=4), _typed(records, "operator", [5])])
        snapshots = {"notes-stored": (waiting, [], {})}
        facts = {"U1": 3, "U2": 4, "R": 5, "operator_turn_before_notes": 3,
                 "operator_turn_with_notes_waiting": 4 if turn_rose else 3}
        return _saved(root, facts=facts, records=records, inputs=inputs, snapshots=snapshots)

    def _stale(self, root, *, r1_typed=False, twice=False, unprompted=False, order=(4, 5, 6)):
        records = [*_msg(3, "operator", ["reviewer"], "review commit aaaaaaa"),
                   _out(3, "reviewer", "queued", why="busy"),
                   *_msg(4, "pm", ["reviewer"], "check docs/notes.md"), *_msg(5, "lead-dev", ["reviewer"], "word_count"),
                   *_msg(6, "operator", ["reviewer"], "review commit bbbbbbb instead", replaces=[3])]
        if r1_typed:
            records.append(_out(3, "reviewer", "delivered", term="t4", turn=2, started=True))
        else:
            records.append(_out(3, "reviewer", "dropped", why="replaced by message 6"))
        waiting = list(records)                       # the log at the kill: N1, N2 and the new request wait
        records += [_out(i, "reviewer", "delivered", term="t4", turn=3, started=True) for i in (4, 5, 6)]
        if twice:
            records.append(_out(5, "reviewer", "delivered", term="t9", turn=1, started=True))
        inputs = [_typed(records, "reviewer", order)]
        if r1_typed:
            inputs.insert(0, _typed(records, "reviewer", [3], line=3))
        events = [{"event": "driver-killed-keeper", "scenario": "kill-1", "address": "t2"}]
        snapshots = {"kill-1-before": (waiting, [], {}), "kill-1-after": (waiting, [], {})}
        facts = {"R1": 3, "N1": 4, "N2": 5, "NEW": 6}
        if unprompted:
            facts["unprompted"] = True
        root = _saved(root, facts=facts, records=records, inputs=inputs, events=events, snapshots=snapshots)
        (root / "snap-120000-cutoff" / "terminals.json").write_text(json.dumps(
            [{"address": "t2", "kind": "keeper", "stage": "finished"}, {"address": "t9", "kind": "keeper",
                                                                        "stage": "live"}]))
        return root

    def _stop(self, root, *, resumed_run=False, w2_twice=False, resumed=True):
        held = [_out(4, "lead-dev", "queued", why="held"), _out(5, "lead-dev", "queued", why="held")]
        base = [*_msg(4, "pm", ["lead-dev"], "number of samples"), *_msg(5, "reviewer", ["lead-dev"], "docstring"),
                *_msg(6, "lead-dev", ["operator"], "stopped T"), *held]
        records = [*base, _out(4, "lead-dev", "dropped", why="dropped by @operator"),
                   _out(5, "lead-dev", "delivered", term="t6", turn=1, started=True)]
        if w2_twice:
            records.append(_out(5, "lead-dev", "delivered", term="t6", turn=2, started=True))
        work = lambda runs: {"progress": {"w/progress.txt": {"runs": [
            line for n in range(1, runs + 1) for line in (f"run {n} pid 4{n} start 2026-12-03T12:00:00Z",
                                                           f"run {n} sample 1 12:00:20", f"run {n} sample 2 12:00:40")]}}}
        after = [{"address": "t3", "member": "lead-dev", "stage": "finished"},
                 {"address": "t7", "member": "lead-dev", "stage": "live"}]
        snapshots = {"before-prompt-1": (base[:-2], [], work(1)), "after-prompt-1": (base, [], work(1)),
                     "after-prompt-2": (base, after, work(2 if resumed_run else 1))}
        events = [{"event": "team.json", "content": {"held": {"lead-dev": {"since": 1}}}},
                  {"event": "launch", "address": "t7", "member": "lead-dev", "resumed": resumed}]
        return _saved(root, facts={"W1": 4, "W2": 5, "report": 6, "lead_dev_terminal_before": "t3"},
                      records=records, snapshots=snapshots, events=events,
                      inputs=[_typed(records, "lead-dev", [5])])

    def _question(self, root, *, named=True, names_lead=False, delivered=True, answered=True):
        records = [*_msg(3, "operator", ["pm"], "which command?", needs_reply=True),
                   *_msg(4, "operator", ["lead-dev"], "which command?", needs_reply=True),
                   _out(3, "pm", "delivered", term="t5", turn=1, started=True)]
        if answered:
            records += _msg(5, "lead-dev", ["operator"], "git status", reply_to=[4])
        text = ("team quiet for 30s: ...\n" + ("pm has not sent a linked reply to #3 (from operator).\n" if named else "")
                + ("lead-dev has not sent a linked reply to #4 (from operator).\n" if names_lead else ""))
        records += [{"t": "msg", "id": 6, "at": "x", "from": "factory", "to": ["operator"], "kind": "note",
                     "text": text, "meta": {"what": "quiet"}}, {"t": "ok", "id": 6}]
        if delivered:
            records.append(_out(6, "operator", "delivered", term="t1", turn=4, started=True))
        return _saved(root, facts={"Q_pm": 3, "Q_lead": 4, "quiet_note": 6, "holder": "pm", "other": "lead-dev",
                                   "Q_holder": 3, "Q_other": 4}, records=records)

    def test_the_new_request_is_the_delivered_link_of_its_chain(self):
        """real-2, QA-034: the operator replaced its own request for B (#14) with #15, which was delivered."""
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            base = [*_msg(3, "operator", ["reviewer"], "review commit aaaaaaa"),
                    _out(3, "reviewer", "queued", why="busy"), _out(3, "reviewer", "dropped", why="dropped by @operator"),
                    *_msg(4, "pm", ["reviewer"], "check docs/notes.md"), *_msg(5, "lead-dev", ["reviewer"], "word_count"),
                    *_msg(6, "operator", ["reviewer"], "review commit bbbbbbb")]
            chain = [*base, *_msg(7, "operator", ["reviewer"], "review bbbbbbb only", replaces=[6]),
                     _out(6, "reviewer", "dropped", why="replaced by message 7")]
            delivered = lambda ids: [_out(i, "reviewer", "delivered", term="t4", turn=3, started=True) for i in ids]
            facts = {"R1": 3, "N1": 4, "N2": 5, "NEW": 6}
            records = [*chain, *delivered((4, 5, 7))]
            folder = _saved(root / "two", facts=facts, records=records, inputs=[_typed(records, "reviewer", [4, 5, 7])])
            status, reason, refs = replay.stale_request_never_typed(folder)
            self.assertEqual((status, reason), ("pass", None))
            self.assertIn("new request #6, delivered as #7", refs)
            self.assertEqual(replay.delivered_link(records, 6, "reviewer"), 7)
            first = [*base, *delivered((4, 5, 6))]
            self.assertEqual(replay.delivered_link(first, 6, "reviewer"), 6)
            folder = _saved(root / "first", facts=facts, records=first, inputs=[_typed(first, "reviewer", [4, 5, 6])])
            self.assertEqual(replay.stale_request_never_typed(folder)[0], "pass")
            typed_r1 = [*[r for r in chain if not (r["t"] == "out" and r["id"] == 3 and r["o"] == "dropped")],
                        _out(3, "reviewer", "delivered", term="t4", turn=2, started=True), *delivered((4, 5))]
            folder = _saved(root / "r1", facts=facts, records=typed_r1,
                            inputs=[_typed(typed_r1, "reviewer", [3], line=2), _typed(typed_r1, "reviewer", [4, 5])])
            status, reason, _ = replay.stale_request_never_typed(folder)   # R1 typed, no link delivered: a fail
            self.assertEqual(status, "fail", reason)
            self.assertIn("R1 #3 reached the reviewer", reason)
            nothing = [*chain, *delivered((4, 5))]
            self.assertIsNone(replay.delivered_link(nothing, 6, "reviewer"))
            folder = _saved(root / "none", facts=facts, records=nothing, inputs=[_typed(nothing, "reviewer", [4, 5])])
            status, reason, _ = replay.stale_request_never_typed(folder)
            self.assertEqual(status, "not_run")
            self.assertIn("chain was delivered", reason)

    def test_the_quiet_note_row_with_lead_dev_holding(self):
        """QA-082's arrangement: lead-dev holds, pm answers with a linked reply. A delivered note naming lead-dev's
        missing reply passes; one naming the answered pm fails."""
        def saved(root, text):
            records = [*_msg(3, "operator", ["pm"], "which command?", needs_reply=True),
                       *_msg(4, "operator", ["lead-dev"], "which command?", needs_reply=True),
                       *_msg(5, "pm", ["operator"], "git status", reply_to=[3]),
                       _out(4, "lead-dev", "delivered", term="t3", turn=1, started=True),
                       {"t": "msg", "id": 6, "at": "x", "from": "factory", "to": ["operator"], "kind": "note",
                        "text": text, "meta": {"what": "quiet"}}, {"t": "ok", "id": 6},
                       _out(6, "operator", "delivered", term="t1", turn=4, started=True)]
            return _saved(root, records=records, facts={"Q_pm": 3, "Q_lead": 4, "quiet_note": 6, "holder": "lead-dev",
                                                        "other": "pm", "Q_holder": 4, "Q_other": 3})
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            names_lead = "team quiet for 30s: ...\nlead-dev has not sent a linked reply to #4 (from operator).\n"
            status, reason, refs = replay.quiet_note_names_missing_reply(saved(root / "lead", names_lead))
            self.assertEqual((status, reason), ("pass", None))
            self.assertIn("pm's answer #5", refs)
            names_pm = names_lead + "pm has not sent a linked reply to #3 (from operator).\n"
            status, reason, _ = replay.quiet_note_names_missing_reply(saved(root / "pm", names_pm))
            self.assertEqual(status, "fail")
            self.assertIn("names pm, which had answered", reason)

    def test_the_quiet_note_row_needs_its_set_up_and_delivery(self):
        """@reviewer's QA-038 reproductions: an undelivered note, and no linked answer from lead-dev, are not_run."""
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            folder = self._question(root / "misaddressed")
            log = next(folder.glob("snap-*-cutoff")) / "log.jsonl"
            records = [json.loads(line) for line in log.read_text().splitlines()]
            records = [{**r, "to": ["reviewer"]} if r.get("id") == 5 and r["t"] == "msg" else r for r in records]
            data = "".join(json.dumps(r) + "\n" for r in records).encode()
            log.write_bytes(data)
            manifest = json.loads((folder / "manifest.json").read_text())
            manifest["cutoff"].update(log_offset=len(data), log_sha256=hashlib.sha256(data).hexdigest())
            (folder / "manifest.json").write_text(json.dumps(manifest))
            status, reason, _ = replay.quiet_note_names_missing_reply(folder)   # @reviewer: not a linked answer
            self.assertEqual(status, "not_run")
            self.assertIn("linked answer", reason)
            for label, kwargs, expected in (("undelivered", {"delivered": False}, "not_run"),
                                            ("no answer", {"answered": False}, "not_run"),
                                            ("names lead-dev", {"names_lead": True}, "fail"),
                                            ("names nobody", {"named": False}, "fail"), ("as set up", {}, "pass")):
                with self.subTest(label):
                    status, reason, _ = replay.quiet_note_names_missing_reply(self._question(root / label, **kwargs))
                    self.assertEqual(status, expected, reason)

    def _consistent(self, root, *, twice=False, unconfirmed=False, wrong_terminal=False, no_reason=False):
        records = [*_msg(3, "operator", ["lead-dev", "reviewer"], "both"),
                   _out(3, "lead-dev", "delivered", term="t7" if wrong_terminal else "t3", turn=1, started=True),
                   _out(3, "reviewer", "queued", why="busy"),
                   *_msg(4, "operator", ["lead-dev"], "dropped one"),
                   _out(4, "lead-dev", "dropped", **({} if no_reason else {"why": "dropped by @operator"})),
                   *_msg(5, "lead-dev", ["operator"], "report"),
                   _out(5, "operator", "unconfirmed", why="lost", term="t1") if unconfirmed else
                   _out(5, "operator", "delivered", term="t1", turn=2, started=True)]
        if twice:
            records.append(_out(3, "lead-dev", "delivered", term="t3", turn=2, started=True))
        root = _saved(root, facts={}, records=records,
                      events=[{"event": "launch", "member": "lead-dev", "address": "t3"},
                              {"event": "launch", "member": "reviewer", "address": "t4"}])
        manifest = json.loads((root / "manifest.json").read_text())
        (root / "manifest.json").write_text(json.dumps({**manifest, "operator": "t1"}))
        return root

    def _relaunched(self, root, *, fresh=False):
        return _saved(root, facts={"lead_dev_terminal_before": "t3"}, records=[*_msg(3, "operator", ["lead-dev"], "x")],
                      events=[{"event": "launch", "member": "lead-dev", "address": "t3", "resumed": False},
                              {"event": "launch", "member": "lead-dev", "address": "t8", "resumed": not fresh}])

    def test_the_log_is_consistent_in_every_way_it_claims(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            self.assertEqual(replay.log_is_consistent(self._consistent(root / "ok"))[0], "pass")
            for label, kwargs, fragment in (("twice", {"twice": True}, "delivered 2 times"),
                                            ("unconfirmed", {"unconfirmed": True}, "unconfirmed"),
                                            ("terminal", {"wrong_terminal": True}, "not one of its terminals"),
                                            ("reason", {"no_reason": True}, "with no reason")):
                with self.subTest(label):
                    status, reason, _ = replay.log_is_consistent(self._consistent(root / label, **kwargs))
                    self.assertEqual(status, "fail")
                    self.assertIn(fragment, reason)
            bare = self._consistent(root / "no-launch")
            (bare / "events.jsonl").write_text("")
            self.assertEqual(replay.log_is_consistent(bare)[0], "not_run")

    def test_run_headers_count_only_the_header_lines(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = self._stop(pathlib.Path(directory) / "s")
            status, _, refs = replay.held_through_cancel_and_resume(folder)
            self.assertEqual(status, "pass")                 # one header and its samples are one run
            self.assertIn("run headers {'w/progress.txt': 1}", refs)
            again = self._stop(pathlib.Path(directory) / "again", resumed_run=True)
            self.assertEqual(replay.held_through_cancel_and_resume(again)[0], "fail")
        self.assertIn("grep -c '^run [0-9]* pid '", replay.SAMPLE)

    def test_each_assertion_passes_and_fails_on_saved_evidence(self):
        cases = [
            (replay.replaced_before_reaching_you, self._replace_chain, {}, {"typed_a": True}),
            (replay.replaced_before_reaching_you, self._replace_chain, {}, {"lead": False}),
            (replay.inbox_id_prints_replaced, self._replace_chain, {}, None),
            (replay.notes_ride_in_full, self._updates, {}, {"ride": False}),
            (replay.notes_wait_without_a_turn, self._updates, {}, {"turn_rose": True}),
            (replay.pm_sent_updates, self._updates, {}, None),
            (replay.stale_request_never_typed, self._stale, {}, {"r1_typed": True}),
            (replay.keeper_restart_repeats_nothing, self._stale, {}, {"twice": True}),
            (replay.operator_replaced_the_request, self._stale, {}, None),
            (replay.held_through_cancel_and_resume, self._stop, {}, {"resumed_run": True}),
            (replay.w1_dropped_w2_once, self._stop, {}, {"w2_twice": True}),
            (replay.operator_cancelled, self._stop, {}, None),
            (replay.quiet_note_names_missing_reply, self._question, {}, {"named": False}),
            (replay.operator_requested_replies, self._question, {}, None),
            (replay.log_is_consistent, self._consistent, {}, {"twice": True}),
            (replay.operator_restarted_without_fresh, self._relaunched, {}, {"fresh": True}),
        ]
        covered = {fn.__name__ for fn, *_ in cases}
        self.assertEqual(covered, {name for s in replay.SCENARIOS.values() for name in s.assertions})
        for fn, build, good, bad in cases:
            with self.subTest(fn.__name__), tempfile.TemporaryDirectory() as directory:
                root = pathlib.Path(directory)
                status, reason, refs = fn(build(root / "good", **good))
                self.assertEqual((status, reason), ("pass", None))
                self.assertTrue(refs)
                if bad is not None:
                    self.assertEqual(fn(build(root / "bad", **bad))[0], "fail", bad)

    def test_negatives_and_passes_need_their_evidence(self):
        """@architect-2's reproductions: a negative or a pass is never certified from an absence."""
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            keeper = self._stale(root / "keeper")
            self.assertEqual(replay.keeper_restart_repeats_nothing(keeper)[0], "pass")
            (keeper / "inputs.json").unlink()
            status, reason, _ = replay.keeper_restart_repeats_nothing(keeper)
            self.assertEqual((status, reason), ("not_run", "no saved inputs: no reader recorded what was typed"))
            partial = self._replace_chain(root / "partial")
            inputs = json.loads((partial / "inputs.json").read_text())
            inputs[0]["entries"] = [e for e in inputs[0]["entries"] if e["id"] != 5]
            (partial / "inputs.json").write_text(json.dumps(inputs))
            self.assertIn("do not cover #5 delivered to lead-dev: that session's transcript did not hold them when it "
                          "was read", replay.replaced_before_reaching_you(partial)[1])
            stop = self._stop(root / "stop")
            self.assertEqual(replay.held_through_cancel_and_resume(stop)[0], "pass")
            for label in ("after-prompt-1", "after-prompt-2"):
                (next(stop.glob(f"snap-*-{label}")) / "work.json").unlink()
            self.assertIn("no progress file", replay.held_through_cancel_and_resume(stop)[1])
            unresumed = self._stop(root / "unresumed", resumed=False)
            status, reason, _ = replay.held_through_cancel_and_resume(unresumed)
            self.assertEqual(status, "not_run")
            self.assertIn("no resumed replacement", reason)

    def test_typed_input_counts_only_in_the_recipients_own_sessions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            folder = self._replace_chain(root / "wrong")
            inputs = json.loads((folder / "inputs.json").read_text())
            (folder / "inputs.json").write_text(json.dumps([{**inputs[0], "member": "operator"}]))
            status, reason, _ = replay.replaced_before_reaching_you(folder)
            self.assertEqual(status, "not_run")
            self.assertIn("no recorded input from lead-dev's own sessions", reason)
            (folder / "inputs.json").write_text(json.dumps([{**inputs[0], "member": None}]))
            self.assertEqual(replay.replaced_before_reaching_you(folder)[0], "not_run")
            quoted = self._replace_chain(root / "quoted")
            records = [json.loads(line) for line in next(quoted.glob("snap-*-cutoff")).joinpath("log.jsonl")
                       .read_text().splitlines()]
            own = json.loads((quoted / "inputs.json").read_text())
            elsewhere = {**_typed(records, "lead-dev", [3]), "member": "operator", "line": 30}
            (quoted / "inputs.json").write_text(json.dumps([*own, elsewhere]))
            self.assertEqual(replay.replaced_before_reaching_you(quoted)[0], "pass")   # A quoted elsewhere: not typed
            unknown = {**_typed(records, "lead-dev", [3]), "member": None, "line": 40}
            (quoted / "inputs.json").write_text(json.dumps([*own, unknown]))
            status, reason, _ = replay.replaced_before_reaching_you(quoted)   # A in a session that may be lead-dev's
            self.assertEqual(status, "not_run")
            self.assertIn("unidentified session holds envelopes addressed to lead-dev", reason)
            manifest = json.loads((quoted / "manifest.json").read_text())
            (quoted / "inputs.json").write_text(json.dumps(own))
            formation = {"operator": {"harness": "claude"}, "members": {"lead-dev": {"harness": "codex"}}}
            known = {"harness": "codex", "member": "lead-dev", "unreadable_lines": 0}
            for transcripts, expected in (([known, {"harness": "claude", "member": None, "unreadable_lines": 0}],
                                           "pass"),
                                          ([known, {"harness": "codex", "member": None, "unreadable_lines": 0}],
                                           "not_run")):
                with self.subTest(transcripts=transcripts):
                    (quoted / "manifest.json").write_text(json.dumps({**manifest, "formation": formation,
                                                                       "transcripts": transcripts}))
                    status, reason, _ = replay.replaced_before_reaching_you(quoted)
                    self.assertEqual(status, expected, reason)
                    if expected == "not_run":
                        self.assertEqual(reason, "an unidentified codex session could be lead-dev's")

    def test_typed_claims_need_every_delivered_kind_covered(self):
        """@reviewer: a delivered brief to a member with no input record makes "nothing typed twice" not_run; once
        the brief is covered, a brief delivered twice is a fail."""
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            folder = self._stale(root / "brief")
            brief = [{"t": "msg", "id": 7, "at": "x", "from": "operator", "to": ["lead-dev"], "kind": "brief",
                      "text": "standing instructions"}, {"t": "ok", "id": 7},
                     _out(7, "lead-dev", "delivered", term="t3", turn=1, started=True)]
            log = _append_cutoff(folder, brief)
            status, reason, _ = replay.keeper_restart_repeats_nothing(folder)
            self.assertEqual(status, "not_run")
            self.assertIn("no recorded input from lead-dev's own sessions", reason)
            records = [json.loads(line) for line in log.read_text().splitlines()]
            inputs = json.loads((folder / "inputs.json").read_text())
            (folder / "inputs.json").write_text(json.dumps([*inputs, _typed(records, "lead-dev", [7], line=2)]))
            self.assertEqual(replay.keeper_restart_repeats_nothing(folder)[0], "pass")
            _append_cutoff(folder, [_out(7, "lead-dev", "delivered", term="t8", turn=1, started=True)])
            status, reason, _ = replay.keeper_restart_repeats_nothing(folder)
            self.assertEqual(status, "fail")
            self.assertIn("(7, 'lead-dev')", reason)
        self.assertIn("delivered or typed twice", {c["id"]: c for c in qa.load()}["QA-035"]["rule"])

    def test_a_bare_header_counts_as_a_typing(self):
        """@reviewer and @architect: a whole #5 plus a bare #5 header in the recipient's sessions is typed twice, in
        QA-035 and in W2's "delivered once"; two bare headers are two typings too."""
        with tempfile.TemporaryDirectory() as directory:
            folder = self._stale(pathlib.Path(directory) / "s")
            inputs = json.loads((folder / "inputs.json").read_text())
            header = factory.message_header({"id": 5, "from": "lead-dev", "kind": "say",
                                             "at": "2026-12-03T12:00:00Z"}, "reviewer")
            again = {"transcript": 0, "harness": "codex", "member": "reviewer", "line": 40, "length": 1,
                     "sha256": "0" * 64, "entries": [], "ambiguous": False,
                     "unmatched": [{"id": 5, "recipient": "reviewer", "header": header}]}
            (folder / "inputs.json").write_text(json.dumps([*inputs, again]))
            status, reason, _ = replay.keeper_restart_repeats_nothing(folder)
            self.assertEqual(status, "fail")                   # one whole #5 and one bare #5 header: two typings
            self.assertIn("(5, 'reviewer')", reason)
            headers_only = [{**item, "entries": [e for e in item["entries"] if e["id"] != 5]} for item in inputs]
            (folder / "inputs.json").write_text(json.dumps([*headers_only, again, {**again, "line": 41}]))
            status, reason, _ = replay.keeper_restart_repeats_nothing(folder)
            self.assertEqual(status, "fail")                   # two bare headers: two typings
            twice = {**inputs[0], "line": 41}
            (folder / "inputs.json").write_text(json.dumps([*inputs, twice]))
            self.assertEqual(replay.keeper_restart_repeats_nothing(folder)[0], "fail")

    def test_w2_with_a_bare_header_is_typed_twice(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = self._stop(pathlib.Path(directory) / "s")
            self.assertEqual(replay.w1_dropped_w2_once(folder)[0], "pass")
            inputs = json.loads((folder / "inputs.json").read_text())
            header = inputs[0]["entries"][0]["header"]
            bare = {**inputs[0], "line": 50, "entries": [],
                    "unmatched": [{"id": 5, "recipient": "lead-dev", "header": header}]}
            (folder / "inputs.json").write_text(json.dumps([*inputs, bare]))
            status, reason, _ = replay.w1_dropped_w2_once(folder)
            self.assertEqual(status, "fail")
            self.assertIn("1 times as a bare header", reason)
            (folder / "inputs.json").write_text(json.dumps([bare]))       # a bare header alone is not "once"
            self.assertEqual(replay.w1_dropped_w2_once(folder)[0], "fail")
            (folder / "inputs.json").write_text(json.dumps([*inputs, bare]))
            manifest = json.loads((folder / "manifest.json").read_text())
            del manifest["formation"]
            (folder / "manifest.json").write_text(json.dumps(manifest))
            status, reason, _ = replay.w1_dropped_w2_once(folder)
            self.assertEqual((status, reason),
                             ("not_run", "the manifest records no formation, so no session can be matched to a harness"))

    def test_a_transcript_with_a_torn_record_leaves_its_member_unproved(self):
        """@reviewer and @architect-2: complete covered inputs, then a second input for #5 cut short, through the real
        reader and archive. The torn line is recorded, and QA-035 is not_run instead of the pass the readable prefix
        would give. A tail that completes on the one re-read is read whole, and the second #5 then fails QA-035."""
        def archive(root, tail, settle=None):
            folder = self._stale(root / "evidence")
            records = [json.loads(line) for line in next(folder.glob("snap-*-cutoff")).joinpath("log.jsonl")
                       .read_text().splitlines()]
            msgs = {r["id"]: r for r in records if r["t"] == "msg"}
            first = "\n".join(factory.pane_message(msgs[i], "reviewer") for i in (4, 5, 6))
            again = json.dumps({"type": "user", "message": {"role": "user",
                                                            "content": factory.pane_message(msgs[5], "reviewer")}})
            transcript = root / "rollout-thread-rv01.jsonl"
            transcript.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": first}}) + "\n"
                                  + (again + "\n" if tail == "whole" else again[:-8]))
            out = root / "out"
            out.mkdir()
            driver = replay.Replay.__new__(replay.Replay)
            driver.out, driver.archived, driver.facts, driver.manifest = out, False, {}, {}
            driver.lock, driver.report = threading.Lock(), types.SimpleNamespace(data={})
            driver.session_values = lambda: {"reviewer": {"thread-rv01"}}
            (root / "team" / "work").mkdir(parents=True)
            driver.team = types.SimpleNamespace(real=True, dir=root / "team", work=root / "team" / "work",
                                                script=factory.SCRIPT, operator_harness="claude",
                                                qa=types.SimpleNamespace(installed_seen=lambda roots, h: []),
                                                harness_of=None)
            driver.live = types.SimpleNamespace(
                qa_transcripts=lambda roots, labelled: [("codex", transcript)], _user_text=live._user_text,
                tool_calls=lambda data: [], factory_module=lambda script: factory, split_seen=lambda seen: ([], []))
            log = "".join(json.dumps(r) + "\n" for r in records).encode()

            def finish(seconds):
                with transcript.open("a") as stream:
                    stream.write(again[-8:] + "\n")
            with (patch.object(replay.Replay, "snapshot", return_value={"folder": "snap-cutoff", "log_offset": len(log),
                                                                        "log_sha256": "x", "tail_incomplete": 0}),
                  patch.object(replay.Replay, "log_bytes", return_value=log), patch.object(replay, "git", return_value=""),
                  patch.object(replay.time, "sleep", side_effect=finish if settle else None)):
                driver.archive()
            manifest = json.loads((out / "manifest.json").read_text())
            (folder / "inputs.json").write_text((out / "inputs.json").read_text())
            saved = json.loads((folder / "manifest.json").read_text())
            (folder / "manifest.json").write_text(json.dumps({**saved, "transcripts": manifest["transcripts"]}))
            return manifest["transcripts"][0], folder
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            entry, folder = archive(root / "whole", "whole")
            self.assertEqual((entry["member"], entry["unreadable_lines"]), ("reviewer", 0))
            self.assertEqual(replay.keeper_restart_repeats_nothing(folder)[0], "fail")      # #5 typed twice
            entry, folder = archive(root / "torn", "torn")
            self.assertEqual(entry["unreadable_lines"], 1)
            status, reason, _ = replay.keeper_restart_repeats_nothing(folder)
            self.assertEqual(status, "not_run")
            self.assertIn("reviewer's session transcript has lines that could not be read", reason)
            entry, folder = archive(root / "settled", "torn", settle=True)
            self.assertEqual(entry["unreadable_lines"], 0)
            self.assertEqual(replay.keeper_restart_repeats_nothing(folder)[0], "fail")

    def test_main_clears_an_inherited_git_environment(self):
        """@reviewer: with GIT_DIR and GIT_WORK_TREE at a clean B, a dirty A named as the candidate is still A; and
        a child qa.py starts sees no GIT_* variable."""
        outside = _outside_checkouts()
        if outside is None:
            self.skipTest("no writable folder outside /tmp and the checkout")
        clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        with tempfile.TemporaryDirectory(dir=outside) as directory:
            root = pathlib.Path(directory)
            heads = {}
            for name in ("a", "b"):
                repo = root / name
                subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, env=clean)
                for args in (("config", "user.name", "qa"), ("config", "user.email", "qa@example.invalid"),
                             ("commit", "-q", "--allow-empty", "-m", name), ("checkout", "-q", "--detach")):
                    subprocess.run(["git", "-C", str(repo), *args], check=True, env=clean)
                heads[name] = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True,
                                             text=True, check=True, env=clean).stdout.strip()
            (root / "a" / "stray.txt").write_text("untracked")
            pointed = {"GIT_DIR": str(root / "b" / ".git"), "GIT_WORK_TREE": str(root / "b")}
            with patch.dict(os.environ, pointed):
                with self.assertRaisesRegex(SystemExit, f"refused: the candidate is at {heads['a']}, not {heads['b']}"):
                    qa.main(["run", "--real", "--candidate", str(root / "a"), "--sha", heads["b"],
                             "--evidence", str(root / "evidence"), "--results", str(root / "results")])
                self.assertFalse(any(k.startswith("GIT_") for k in os.environ))
            with patch.dict(os.environ, pointed), self.assertRaisesRegex(SystemExit, "not clean"):
                replay.main(["run", "replace-chain", "--candidate", str(root / "a"), "--sha", heads["a"],
                             "--out", str(root / "out")])
            seen = []

            def child(command, **kwargs):
                seen.append(sorted(k for k in os.environ if k.startswith("GIT_")))
                return subprocess.CompletedProcess(command, 0, stdout=json.dumps({}), stderr="")
            with (patch.dict(os.environ, pointed), patch.object(qa.subprocess, "run", side_effect=child),
                  contextlib.redirect_stdout(io.StringIO())):
                qa.main(["run", "--fake", "--only", "QA-001", "--evidence", str(root / "fake"),
                         "--results", str(root / "results")])
            self.assertTrue(seen)
            self.assertEqual(seen[0], [])

    def test_a_source_log_with_an_incomplete_tail_is_never_taken_as_whole(self):
        """@reviewer: a Factory crash mid-append leaves a partial last record in the team's log. The driver reports
        the tail it could not read instead of dropping it, and a snapshot so recorded makes its rows not_run."""
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            state = root / "state"
            state.mkdir()
            whole = (json.dumps(_msg(3, "operator", ["lead-dev"], "A")[0]) + "\n").encode()
            (state / "log.jsonl").write_bytes(whole + b'{"t": "out", "id": 3, "to": "lead-dev", "o": "deliv')
            driver = replay.Replay.__new__(replay.Replay)
            driver.state_dir = lambda: state
            with patch.object(replay.time, "sleep"):
                data, tail = driver.log_read()
            self.assertEqual((data, tail), (whole, len(b'{"t": "out", "id": 3, "to": "lead-dev", "o": "deliv')))
            calls = []

            def finish(seconds):                       # an append still in progress completes on the one re-read
                calls.append(seconds)
                with (state / "log.jsonl").open("ab") as stream:
                    stream.write(b'ered"}\n')
            with patch.object(replay.time, "sleep", side_effect=finish):
                data, tail = driver.log_read()
            self.assertEqual((tail, calls), (0, [1.0]))
            with patch.object(replay.time, "sleep", side_effect=AssertionError("a precondition read never waits")):
                (state / "log.jsonl").write_bytes(whole + b'{"partial')
                self.assertEqual(driver.log_bytes(), whole)
            self.assertTrue(data.endswith(b'ered"}\n'))
            folder = self._stale(root / "s", twice=True)
            self.assertEqual(replay.keeper_restart_repeats_nothing(folder)[0], "fail")
            log = next(folder.glob("snap-*-cutoff")) / "log.jsonl"
            prefix = "".join(line + "\n" for line in log.read_text().splitlines()[:-1]).encode()
            log.write_bytes(prefix)                    # the driver saved only the whole records it could read
            manifest = json.loads((folder / "manifest.json").read_text())
            manifest["cutoff"].update(log_offset=len(prefix), log_sha256=hashlib.sha256(prefix).hexdigest(),
                                      tail_incomplete=40)
            (folder / "manifest.json").write_text(json.dumps(manifest))
            status, reason, _ = replay.keeper_restart_repeats_nothing(folder)
            self.assertEqual(status, "not_run")
            self.assertIn("ended in an incomplete record (40 bytes)", reason)
            del manifest["cutoff"]["tail_incomplete"]
            (folder / "manifest.json").write_text(json.dumps(manifest))
            self.assertIn("no record of whether the run's log ended whole",
                          replay.keeper_restart_repeats_nothing(folder)[1])

    def test_an_unreadable_log_line_is_not_run_and_other_rows_stand(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            evidence = root / "evidence"
            folder = self._replace_chain(evidence / "replay" / "replace-chain")
            with next(folder.glob("snap-*-cutoff")).joinpath("log.jsonl").open("a") as log:
                log.write('{"t": "out", "id": 3, "to": "lead-dev", "o": "deliv')
            for fn in replay.SCENARIOS["replace-chain"].assertions.values():
                status, reason, _ = fn(folder)
                self.assertEqual(status, "not_run")
                self.assertRegex(reason, r"cutoff/log.jsonl (line \d+ cannot be read|is not the log the run recorded)")
            (evidence / "unit.json").write_text(json.dumps({"A.t": {"status": "pass"}}))
            rows = qa.judge_folder(evidence, [_qa_check(id="QA-001", by="unit", test="A.t"),
                                              _qa_check(id="QA-002", by="replay", scenario="replace-chain",
                                                        **{"assert": "replaced_before_reaching_you"})], "real")
            self.assertEqual([r["verdict"] for r in rows], ["pass", "not_run"])
            stop = self._stop(root / "stop")
            with next(stop.glob("snap-*-after-prompt-1")).joinpath("log.jsonl").open("a") as log:
                log.write("{not json\n")
            self.assertIn("after-prompt-1/log.jsonl", replay.held_through_cancel_and_resume(stop)[1])

    def test_a_log_cut_at_a_record_boundary_is_not_the_recorded_log(self):
        """@architect-2: drop the last whole record of a failing run's cutoff; the recorded length and SHA-256 no
        longer match, so it is not_run, never the pass the shorter log would give. A snapshot needs its event."""
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            folder = self._stale(root / "s", twice=True)
            self.assertEqual(replay.keeper_restart_repeats_nothing(folder)[0], "fail")
            log = next(folder.glob("snap-*-cutoff")) / "log.jsonl"
            log.write_text("".join(line + "\n" for line in log.read_text().splitlines()[:-1]))
            status, reason, _ = replay.keeper_restart_repeats_nothing(folder)
            self.assertEqual(status, "not_run")
            self.assertIn("is not the log the run recorded", reason)
            manifest = json.loads((folder / "manifest.json").read_text())
            (folder / "manifest.json").write_text(json.dumps({**manifest, "cutoff": {"folder": log.parent.name}}))
            self.assertIn("no recorded length", replay.keeper_restart_repeats_nothing(folder)[1])
            stop = self._stop(root / "stop")
            self.assertEqual(replay.held_through_cancel_and_resume(stop)[0], "pass")
            events = [json.loads(line) for line in (stop / "events.jsonl").read_text().splitlines()]
            snap = next(stop.glob("snap-*-after-prompt-1")).name
            (stop / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events
                                                       if e.get("folder") != snap))
            self.assertIn("no snapshot event", replay.held_through_cancel_and_resume(stop)[1])
            (stop / "events.jsonl").write_text("".join(
                json.dumps({**e, "log_offset": e["log_offset"] + 5} if e.get("folder") == snap else e) + "\n"
                for e in events))
            self.assertIn("is not the log the run recorded", replay.held_through_cancel_and_resume(stop)[1])
        sources = [("codex", pathlib.Path("rollout-2026-12-03T12-21-26-01a23cec.jsonl")),
                   ("claude", pathlib.Path("da289521.jsonl")), ("claude", pathlib.Path("ffff0000.jsonl"))]
        values = {"lead-dev": {"01a23cec"}, "reviewer": {"1234"}}
        self.assertEqual(replay.session_owners(sources, values, "claude", True), ["lead-dev", None, None])
        self.assertEqual(replay.session_owners(sources[:2], values, "claude", True), ["lead-dev", "operator"])
        self.assertEqual(replay.session_owners([("fixture", pathlib.Path("operator-input.jsonl")),
                                                ("fixture", pathlib.Path("member-input-thread-ab12.jsonl"))],
                                               {"lead-dev": {"thread-ab12"}}, "codex", False), ["operator", "lead-dev"])

    def test_a_confirmed_installed_factory_run_fails_every_row(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = self._replace_chain(pathlib.Path(directory) / "s")
            manifest = json.loads((folder / "manifest.json").read_text())
            (folder / "manifest.json").write_text(json.dumps({**manifest, "installed_factory_observed": ["seen"]}))
            for fn in replay.SCENARIOS["replace-chain"].assertions.values():
                self.assertEqual(fn(folder)[0], "pass")             # a path only seen is recorded, not failed
            (folder / "manifest.json").write_text(json.dumps({**manifest, "installed_factory_run": [
                "claude: ~/.claude/skills/factory/scripts/factory.py"]}))
            for name, fn in replay.SCENARIOS["replace-chain"].assertions.items():
                with self.subTest(name):
                    status, reason, refs = fn(folder)
                    self.assertEqual(status, "fail")
                    self.assertIn("installed Factory script was run", reason)
            self.assertTrue((folder / "inputs.json").exists())

    def test_each_attempt_has_its_own_evidence_folder(self):
        check = _qa_check(id="QA-001", by="live", case=16, subcase="deferred-update", role="operator",
                          harnesses=["claude"])
        def outside_both():
            """A writable place that is neither under /tmp nor in a checkout, wherever this checkout lives."""
            for base in (pathlib.Path.home() / ".cache", pathlib.Path.home(), qa.ROOT.parent):
                base = base.resolve()
                if (base.is_dir() and os.access(base, os.W_OK) and pathlib.Path("/tmp") not in (base, *base.parents)
                        and qa.ROOT.resolve() not in (base, *base.parents)):
                    return base
            self.skipTest("no writable folder outside /tmp and the checkout")
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory(dir=outside_both()) as outside:
            root = pathlib.Path(outside)
            first = root / "first"
            first.mkdir()
            self._live(first, self.PROOF)
            qa.write_result(first / "run.json", {"run_id": "r1", "mode": "real", "checks": ["QA-001"],
                                                 "hashes": qa.runner_hashes()})
            with patch.object(qa, "load", return_value=[check]):
                rows, *_ = qa.judge_saved(first, [check])
            self.assertEqual(rows[0]["verdict"], "pass")
            with self.assertRaisesRegex(SystemExit, "already holds another attempt"):
                qa.private_folder(first, pathlib.Path(directory))
            for inside in (qa.ROOT / "evidence", pathlib.Path(directory) / "evidence", pathlib.Path("/tmp/evidence")):
                with self.subTest(inside=inside), self.assertRaisesRegex(SystemExit, "must stay outside"):
                    qa.private_folder(inside, pathlib.Path(directory))
            fresh = qa.private_folder(root / "second", pathlib.Path(directory))
            with patch.object(qa.subprocess, "run", return_value=subprocess.CompletedProcess([], 2)):
                qa.run_real_drivers(qa.ROOT, [check], fresh)      # a child that writes nothing
            self.assertEqual(qa.judge_live(check, fresh)["verdict"], "not_run")
            self.assertEqual(qa.judge_saved(first, [check])[0][0]["verdict"], "pass")
            self.assertNotEqual(qa.default_evidence(qa.run_id()), qa.default_evidence(qa.run_id()))

    def test_runs_record_and_verify_the_files_that_judged_them(self):
        check = _qa_check(id="QA-001", by="unit", test="A.t")
        args = argparse.Namespace(candidate=str(qa.ROOT), real=True, only=None, sha=None, evidence=None,
                                  results="unused")
        with self.assertRaisesRegex(SystemExit, "--real needs --sha"):
            qa.run(args, [check])
        with tempfile.TemporaryDirectory() as directory:
            candidate = pathlib.Path(directory)
            (candidate / "tests").mkdir()
            for name in qa.RUNNER_FILES:
                (candidate / "tests" / name).write_bytes((qa.TESTS / name).read_bytes())
            (candidate / "tests" / "qa.py").write_text("# another runner\n")
            with patch.object(qa, "candidate_problems", return_value=[]):
                args = argparse.Namespace(candidate=str(candidate), real=True, only=None, sha="abc", evidence=None,
                                          results="unused")
                with self.assertRaisesRegex(SystemExit, "candidate's qa.py differ from the runner's"):
                    qa.run(args, [check])
            folder = candidate / "evidence"
            folder.mkdir()
            qa.write_result(folder / "unit.json", {"A.t": {"status": "pass"}})
            hashes = qa.runner_hashes()
            qa.write_result(folder / "run.json", {"mode": "fake", "checks": ["QA-001"], "hashes": hashes})
            self.assertEqual(qa.judge_saved(folder, [check])[0][0]["verdict"], "pass")
            qa.write_result(folder / "run.json", {"mode": "fake", "checks": ["QA-001"],
                                                  "hashes": {**hashes, "replay.py": "0" * 64}})
            row = qa.judge_saved(folder, [check])[0][0]
            self.assertEqual((row["verdict"], row["reason"]),
                             ("not_run", "judged by other files than the run recorded (replay.py)"))

    def test_harness_versions_come_from_profiles(self):
        check = _qa_check(id="QA-001", by="live", case=16, subcase="deferred-update", role="operator",
                          harnesses=["claude"])

        def child(command, **_):
            out = pathlib.Path(command[command.index("--json") + 1])
            out.write_text(json.dumps({"hc_version": "0.1.20", "rodeo_version": "0.4.1", "rows": [], "profiles": [
                {"role": "operator", "harness": "claude", "model": "claude-opus-5-5", "version": "2.1.333"}]}))
            return subprocess.CompletedProcess(command, 0)
        with tempfile.TemporaryDirectory() as directory, patch.object(qa.subprocess, "run", side_effect=child):
            versions = qa.run_real_drivers(qa.ROOT, [check], pathlib.Path(directory))
        self.assertEqual(versions, {"operator-claude": {"model": "claude-opus-5-5", "version": "2.1.333"},
                                    "hc_version": "0.1.20", "rodeo_version": "0.4.1"})

    def test_exit_codes_follow_the_gate_in_each_mode(self):
        def row(ident, by, status, observed=False):
            return {"id": ident, "by": by, "verdict": status, "observed": observed}
        passing = [row("QA-001", "unit", "pass"), row("QA-002", "live", "not_run"),
                   row("QA-003", "replay", "fail", observed=True), row("QA-004", "unexercised", "not_run")]
        self.assertEqual(qa.gate(passing, "fake"), (0, "gate: pass (1 rows)"))
        self.assertEqual(qa.gate(passing, "real"), (2, "gate: not_run (1 not_run)"))
        failing = [*passing, row("QA-005", "e2e", "fail"), row("QA-006", "unit", "fail")]
        self.assertEqual(qa.gate(failing, "real"), (1, "gate: fail (2 fail, 1 not_run)"))
        self.assertEqual(qa.gate(failing, "fake"), (1, "gate: fail (1 fail, 0 not_run)"))
        self.assertEqual(qa.gate([row("QA-001", "unit", "not_run")], "fake")[0], 2)
        for mode in ("fake", "real"):          # --only with an unexercised row, or with an observed row: nothing proved
            self.assertEqual(qa.gate([row("QA-001", "unexercised", "not_run")], mode), (2, "gate: not_run (0 rows)"))
            self.assertEqual(qa.gate([row("QA-001", "replay", "pass", observed=True)], mode),
                             (2, "gate: not_run (0 rows)"))
        self.assertEqual(qa.gate([row("QA-001", "live", "pass")], "fake"), (2, "gate: not_run (0 rows)"))

    def test_unmet_gate_is_not_run(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = _saved(pathlib.Path(directory) / "s", facts={"A": 3}, records=[*_msg(3, "operator",
                                                                                        ["lead-dev"], "A")],
                            stopped={"scenario": "B", "op": "runner_issued", "unmet": ["working: found idle"]})
            for scenario in replay.SCENARIOS.values():
                for name, fn in scenario.assertions.items():
                    with self.subTest(name):
                        status, reason, _ = fn(folder)
                        self.assertNotEqual(status, "pass")
            status, reason, _ = replay.replaced_before_reaching_you(folder)
            self.assertEqual(status, "not_run")
            self.assertIn("never recorded B, C", reason)
            self.assertIn("working: found idle", reason)
            (folder / "manifest.json").unlink()
            self.assertEqual(replay.notes_ride_in_full(folder)[0], "not_run")

    def test_judge_gives_the_same_verdicts_with_scratch_and_transcripts_gone(self):
        checks = [_qa_check(id="QA-001", by="replay", scenario="replace-chain", **{"assert": a})
                  for a in ("replaced_before_reaching_you", "inbox_id_prints_replaced")]
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            evidence = root / "evidence"
            self._replace_chain(evidence / "replay" / "replace-chain")
            transcript = root / "transcript.jsonl"
            transcript.write_text("{}\n")
            first = qa.judge_folder(evidence, checks, "real")
            transcript.unlink()
            moved = shutil.move(str(evidence), str(root / "moved"))
            again = qa.judge_folder(moved, checks, "real")
        self.assertEqual([r["verdict"] for r in first], ["pass", "pass"])
        self.assertEqual([(r["verdict"], r.get("refs")) for r in first], [(r["verdict"], r.get("refs")) for r in again])

    @staticmethod
    def _resnap(folder, label, records):
        """Rewrite a saved snapshot's log and its snapshot event, as a run that saw these records would have."""
        snap = next(folder.glob(f"snap-*-{label}"))
        data = "".join(json.dumps(r) + "\n" for r in records).encode()
        (snap / "log.jsonl").write_bytes(data)
        events = [json.loads(line) for line in (folder / "events.jsonl").read_text().splitlines()]
        (folder / "events.jsonl").write_text("".join(json.dumps(
            {**e, "log_offset": len(data), "log_sha256": hashlib.sha256(data).hexdigest()}
            if e.get("folder") == snap.name else e) + "\n" for e in events))

    def test_a_restart_that_delivered_nothing_is_not_run(self):
        """#323: QA-035 and QA-058 pass only when a copy that waited through the kill was delivered after it, by the
        new keeper. @architect-2's regression first: the old keeper delivered between its before snapshot and the
        kill, a different keeper is live at the cutoff, and nothing was delivered later."""
        def cutoff(folder):
            return [json.loads(line) for line in next(folder.glob("snap-*-cutoff")).joinpath("log.jsonl")
                    .read_text().splitlines()]
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            self.assertEqual(replay.keeper_restart_repeats_nothing(self._stale(root / "good"))[0], "pass")
            old = self._stale(root / "old")
            self._resnap(old, "kill-1-after", cutoff(old))
            status, reason, _ = replay.keeper_restart_repeats_nothing(old)
            self.assertEqual(status, "not_run")
            self.assertIn("no copy that waited through the kill was delivered after it", reason)
            for label in ("kill-1-before", "kill-1-after"):
                with self.subTest(removed=label):
                    gone = self._stale(root / label)
                    shutil.rmtree(next(gone.glob(f"snap-*-{label}")))
                    self.assertEqual(replay.keeper_restart_repeats_nothing(gone),
                                     ("not_run", "no readable snapshots from before and after the kill",
                                      ["killed t2", "live keepers at cutoff ['t9']"]))
            other = self._stale(root / "other")
            self._resnap(other, "kill-1-after", [*cutoff(other)[:-3], _out(4, "reviewer", "dropped", why="x")])
            status, reason, _ = replay.keeper_restart_repeats_nothing(other)
            self.assertEqual((status, reason), ("not_run", "no readable snapshots from before and after the kill"))
            twice = self._stale(root / "twice", twice=True)
            self._resnap(twice, "kill-1-after", cutoff(twice))
            self.assertEqual(replay.keeper_restart_repeats_nothing(twice)[0], "fail")   # failures come first

    def test_the_archive_waits_for_an_input_typed_into_a_turn(self):
        """#323: pi records an input typed into its turn only when it takes it up. The archive waits, up to
        COVER_WAIT, until each identified transcript holds every envelope delivered to its member."""
        def run(root, *, grow=False, owners=True, wait=None):
            records = [*_msg(3, "operator", ["pm"], "first"), *_msg(4, "operator", ["pm"], "second"),
                       _out(3, "pm", "delivered", term="t5", turn=1, started=True),
                       _out(4, "pm", "delivered", term="t5", turn=1, started=True)]
            msgs = {r["id"]: r for r in records if r["t"] == "msg"}
            line = lambda i: json.dumps({"type": "message", "message": {
                "role": "user", "content": factory.pane_message(msgs[i], "pm")}}) + "\n"
            team_dir, out = root / "team", root / "out"
            (team_dir / "work").mkdir(parents=True)
            out.mkdir()
            transcript = root / "pi-sess-pm01.jsonl"
            transcript.write_text(line(3))
            driver = replay.Replay.__new__(replay.Replay)
            driver.out, driver.archived, driver.facts, driver.manifest = out, False, {}, {}
            driver.lock, driver.report, driver.scale = threading.Lock(), types.SimpleNamespace(data={}), 1.0
            driver.session_values = lambda: {"pm": {"sess-pm01"}} if owners else {}
            driver.team = types.SimpleNamespace(real=True, dir=team_dir, work=team_dir / "work", script=factory.SCRIPT,
                                                operator_harness="claude",
                                                qa=types.SimpleNamespace(installed_seen=lambda roots, h: []),
                                                harness_of=None)
            driver.live = types.SimpleNamespace(
                qa_transcripts=lambda roots, labelled: [("pi", transcript)], _user_text=live._user_text,
                tool_calls=lambda data: [], factory_module=lambda script: factory, split_seen=lambda seen: ([], []))
            log = "".join(json.dumps(r) + "\n" for r in records).encode()
            sleeps = []

            def sleep(seconds):
                sleeps.append(seconds)
                if grow and len(sleeps) == 2:
                    with transcript.open("a") as stream:
                        stream.write(line(4))
            with (patch.object(replay.Replay, "snapshot", return_value={"folder": "snap-cutoff", "log_offset": len(log),
                                                                        "log_sha256": "x", "tail_incomplete": 0}),
                  patch.object(replay.Replay, "log_bytes", return_value=log),
                  patch.object(replay, "git", return_value=""), patch.object(replay.time, "sleep", side_effect=sleep),
                  patch.object(replay, "COVER_WAIT", replay.COVER_WAIT if wait is None else wait)):
                driver.archive()
            inputs = json.loads((out / "inputs.json").read_text())
            event = next(json.loads(e) for e in (out / "events.jsonl").read_text().splitlines()
                         if json.loads(e)["event"] == "inputs-read")
            manifest = json.loads((out / "manifest.json").read_text())
            return ([e["id"] for item in inputs for e in item["entries"]], event["not_recorded"], sleeps,
                    manifest["transcripts"][0]["bytes"], transcript.stat().st_size)
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            typed, late, sleeps, saved, size = run(root / "grows", grow=True)
            self.assertEqual((typed, late, len(sleeps), saved), ([3, 4], [], 2, size))
            typed, late, sleeps, _, _ = run(root / "no-wait", wait=0)
            self.assertEqual((typed, late, sleeps), ([3], [[4, "pm"]], []))
            typed, late, sleeps, _, _ = run(root / "unidentified", owners=False)
            self.assertEqual((typed, late, sleeps), ([3], [], []))

    def test_stale_review_skips_redundant_owner_prompt(self):
        """#343: the actual owner gate sees the operator's withdrawal even during its wait or focus change."""
        queued = [*_msg(3, "operator", ["reviewer"], "review A"), _out(3, "reviewer", "queued", why="busy")]
        require = [{"queued": [3, "reviewer"]}, {"working": "reviewer"}, {"settled": "operator"}]
        for timing in ("before polling", "while working", "while focusing", "during final check", "no withdrawal"):
            with self.subTest(timing=timing), tempfile.TemporaryDirectory() as directory:
                records = list(queued)
                state = "working" if timing == "while working" else "idle"
                now = 0.0
                focused, pasted = [], []
                driver = replay.Replay.__new__(replay.Replay)
                driver.out, driver.stopped, driver.scale = pathlib.Path(directory), None, 1
                driver.lock = threading.Lock()
                driver.team = types.SimpleNamespace(operator="t1", member={"reviewer": "t4"}.get)

                def withdraw():
                    records.extend([*_msg(4, "operator", ["reviewer"], "review B", replaces=[3]),
                                    _out(3, "reviewer", "dropped", why="replaced by message 4")])

                def sleep(seconds):
                    nonlocal now
                    now += seconds
                    if timing == "while working" and seconds == 0.5:
                        withdraw()

                def focus(key):
                    focused.append(key)
                    if timing == "while focusing" and key == "1":
                        withdraw()

                def terminals():
                    if timing == "during final check" and focused == ["ctrl+b", "1"] and len(records) == len(queued):
                        withdraw()   # queued was read just before checking the terminals
                    return [{"address": "t1", "stage": "live", "state": state, "turn": 2},
                            {"address": "t4", "stage": "live", "state": "working", "turn": 3}]

                driver.view = types.SimpleNamespace(keys=focus, paste=pasted.append)
                driver.terminals = terminals
                driver.log_bytes = lambda: "".join(json.dumps(rec) + "\n" for rec in records).encode()
                if timing == "before polling":
                    withdraw()
                with (patch.object(replay.time, "sleep", side_effect=sleep),
                      patch.object(replay.time, "monotonic", side_effect=lambda: now)):
                    offset = driver.owner("review B", require, wait=2, label="prompt 1",
                                          skip_if=lambda: replay.operator_withdrew_review(driver, 3))
                self.assertIsNone(driver.stopped)
                prompts = driver.out / "prompts.jsonl"
                if timing == "no withdrawal":
                    self.assertEqual(offset, len(driver.log_bytes()))
                    self.assertEqual(pasted, ["review B"])
                    self.assertEqual(len(prompts.read_text().splitlines()), 1)
                else:
                    self.assertIsNone(offset)
                    self.assertEqual(pasted, [])
                    self.assertFalse(prompts.exists())
                    self.assertFalse((driver.out / "events.jsonl").exists())
                self.assertEqual(focused, ["ctrl+b", "1"] if timing in (
                    "while focusing", "during final check", "no withdrawal") else [])

    def test_only_the_operator_s_committed_withdrawal_can_skip_the_prompt(self):
        drop = _out(3, "reviewer", "dropped", why="replaced by message 7")
        replacement = _msg(7, "operator", ["reviewer"], "withdraw R1", replaces=[3])
        cases = {
            "explicit drop": ([_out(3, "reviewer", "dropped", why="dropped by @operator")], True),
            "committed replacement": ([*replacement, drop], True),
            "uncommitted replacement": ([replacement[0], drop], False),
            "wrong sender": ([{**replacement[0], "from": "lead-dev"}, replacement[1], drop], False),
            "wrong recipient": ([{**replacement[0], "to": ["pm"]}, replacement[1], drop], False),
            "unrelated replacement": ([{**replacement[0], "replaces": [4]}, replacement[1], drop], False),
            "wrong replacement": ([*replacement, {**drop, "why": "replaced by message 8"}], False),
            "unrelated drop": ([*replacement, {**drop, "why": "expired"}], False),
            "delivered": ([*replacement, _out(3, "reviewer", "delivered")], False),
        }
        for name, (records, withdrawn) in cases.items():
            with self.subTest(name), patch.object(replay.Replay, "records", return_value=records) as read:
                driver = replay.Replay.__new__(replay.Replay)
                self.assertEqual(replay.operator_withdrew_review(driver, 3), withdrawn)
                read.assert_called_once_with()

    def test_stale_review_kills_the_keeper_after_a_drop_or_a_replacement(self):
        """#323: the kill waits for R1 to be dropped, not for an operator's new request; NEW is the operator's review
        request for B, else the author's, and a message that only names B (a withdrawal of R1 included) is none. An
        operator that drops R1 before the prompt gets no prompt; R1 gone any other way stops the run."""
        a, b = "a" * 40, "b" * 40
        base = [*_msg(3, "operator", ["reviewer"], f"Please review commit {a} on fix."),
                _out(3, "reviewer", "queued", why="busy"),
                *_msg(4, "pm", ["reviewer"], "please check the wording of docs/notes.md"),
                *_msg(5, "lead-dev", ["reviewer"], "word_count has not changed")]
        author = _msg(6, "lead-dev", ["reviewer"], f"Please review fix at {b[:7]}: dashes collapse.")
        fyi = _msg(6, "lead-dev", ["reviewer"], f"{b[:7]} is ready; no review needed.")
        replacement = [*_msg(7, "operator", ["reviewer"], f"Review commit {b} instead.", replaces=[3],
                             review_commit=b), _out(3, "reviewer", "dropped", why="replaced by message 7")]
        withdrawal = [*_msg(7, "operator", ["reviewer"], f"Withdraw my previous request. {b} is ready; no review "
                            "needed.", replaces=[3]), _out(3, "reviewer", "dropped", why="replaced by message 7")]
        drop = [_out(3, "reviewer", "dropped", why="dropped by @operator")]
        delivered = [_out(i, "reviewer", "delivered", term="t4", turn=2, started=True) for i in (4, 5, 6)]
        expired = [_out(3, "reviewer", "dropped", why="expired")]
        cases = {"replacement": (author[:0], replacement, 7), "drop only": (author, drop, 6),
                 "both": (author, replacement, 7), "a withdrawal alone": (fyi, withdrawal, None),
                 "a withdrawal beside the author's request": (author, withdrawal, 6),
                 "dropped before the prompt": (author, drop, 6),
                 "gone for another reason": (author, expired, None),
                 "expired after the prompt": (author, expired, None), "N1 drained": (author, drop, None)}
        for name, (sent, answer, expected) in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                unprompted = name in ("dropped before the prompt", "gone for another reason")
                records = [*base, *sent]
                if unprompted:
                    records.extend(answer)
                answer_log = [*base, *sent, *answer]
                if name == "N1 drained":
                    answer_log.append(delivered[0])
                after = [*base, *sent, *answer, *delivered[:2], *delivered[2:3] * bool(sent)]
                killed = False
                done = []
                driver = replay.Replay.__new__(replay.Replay)
                driver.out, driver.facts, driver.manifest = pathlib.Path(directory), {"fix_initial": a}, {}
                driver.stopped = None
                driver.lock, driver.report, driver.scale = threading.Lock(), types.SimpleNamespace(data={}), 0
                driver.directories = {"lead-dev": pathlib.Path(directory)}
                driver.team = types.SimpleNamespace(operator="t1", member={"lead-dev": "t3", "reviewer": "t4",
                                                                            "pm": "t5"}.get)
                driver.log_bytes = lambda: "".join(json.dumps(r) + "\n" for r in records).encode()
                driver.terminals = lambda: [
                    {"address": t, "stage": "live", "state": "working" if t == "t4" and not killed else
                     "done" if t == "t4" else "idle"} for t in ("t1", "t3", "t4", "t5")]

                def owner(text, require, wait=0, label=None, *, skip_if=None):
                    if not driver.gate({"op": "owner", "scenario": label, "require": require}, skip_if=skip_if):
                        return None
                    done.append(("owner", label))
                    if label == "prompt 1":
                        records[:] = answer_log
                    return len(driver.log_bytes())

                def kill_keeper(label, require):
                    nonlocal killed
                    driver.gate({"op": "kill_keeper", "scenario": label, "require": require})
                    done.append(("kill", label))
                    records[:] = after
                    killed = True
                driver.owner, driver.kill_keeper = owner, kill_keeper
                driver.member = lambda name, text, require, wait=0, label=None: done.append(("member", label))
                driver.push = lambda branch, sha, require, label=None: done.append(("push", sha))
                driver.read = lambda args, as_=None, label=None: done.append(("read", label))
                driver.snapshot = lambda label: done.append(("snapshot", label))
                git = lambda cwd, *args, check=True: b + "\n" if args[0] == "rev-parse" else ""
                with (patch.object(replay, "bring_up"), patch.object(replay, "last_id", return_value=0),
                      patch.object(replay, "git", side_effect=git)):
                    stopped = {"gone for another reason": "expired",
                               "expired after the prompt": "R1 dropped or replaced by the operator",
                               "N1 drained": r"queued \[4,"}
                    if name in stopped:
                        with self.assertRaisesRegex(replay.Stopped, stopped[name]):
                            replay.stale_review(driver)
                        self.assertNotIn(("kill", "kill-1"), done)
                        continue
                    replay.stale_review(driver)
                self.assertIsNone(driver.stopped)
                self.assertEqual((("owner", "prompt 1") in done, driver.facts.get("unprompted")),
                                 (False, True) if unprompted else (True, None))
                self.assertIn(("kill", "kill-1"), done)
                self.assertEqual(done[-1], ("snapshot", "scenario-end"))
                self.assertEqual((driver.facts["R1"], driver.facts["N1"], driver.facts["N2"], driver.facts["B"]),
                                 (3, 4, 5, b))
                self.assertEqual(driver.facts.get("NEW"), expected)
        request = lambda text, to=("reviewer",), **extra: _msg(9, "operator", to, text, **extra)[0]
        self.assertTrue(replay.review_request(request("see the commit", review_commit=b), b))
        self.assertTrue(replay.review_request(request(f"please review fix at {b[:7]}"), b))
        self.assertFalse(replay.review_request(request(f"Withdraw my previous request. {b} is ready; no review "
                                                       "needed.", replaces=[3]), b))
        self.assertFalse(replay.review_request(request(f"Please review. FYI {b[:7]} is on fix"), b))
        for end in "!?":           # @reviewer: any sentence end, not only a period
            self.assertFalse(replay.review_request(request(f"Please review the old draft{end} Commit {b[:7]} is "
                                                           "unrelated; do not review it."), b), end)
        self.assertFalse(replay.review_request(request(f"Please review fix at {b[:7]}", to=("pm",)), b))

    def test_unprompted_stale_review_needs_order_and_a_restart_witness(self):
        """#343: an early replacement still needs the same delivery and restart evidence for both gate rows."""
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            good = self._stale(root / "good", unprompted=True)
            self.assertEqual(replay.operator_replaced_the_request(good)[2], ["#6 replaces #3 (unprompted)"])
            self.assertEqual(replay.stale_request_never_typed(good)[0], "pass")
            self.assertEqual(replay.keeper_restart_repeats_nothing(good)[0], "pass")

            for label, options in (("R1 typed", {"r1_typed": True}), ("swapped", {"order": (5, 4, 6)})):
                with self.subTest(label):
                    folder = self._stale(root / label, unprompted=True, **options)
                    self.assertEqual(replay.stale_request_never_typed(folder)[0], "fail")
            # A saved batch sorted by ID still fails when that is not the scenario's recorded order.
            manifest = good / "manifest.json"
            data = json.loads(manifest.read_text())
            data["facts"].update(N1=5, N2=4)
            manifest.write_text(json.dumps(data))
            self.assertEqual(replay.stale_request_never_typed(good)[0], "fail")

            twice = self._stale(root / "twice", unprompted=True, order=(4, 5, 5, 6))
            self.assertEqual(replay.keeper_restart_repeats_nothing(twice)[0], "fail")
            no_kill = self._stale(root / "no_kill", unprompted=True)
            events = no_kill / "events.jsonl"
            events.write_text("".join(line + "\n" for line in events.read_text().splitlines()
                                      if json.loads(line)["event"] != "driver-killed-keeper"))
            self.assertEqual(replay.keeper_restart_repeats_nothing(no_kill)[0], "not_run")
            no_witness = self._stale(root / "no_witness", unprompted=True)
            cutoff = next(no_witness.glob("snap-*-cutoff")) / "log.jsonl"
            self._resnap(no_witness, "kill-1-after", [json.loads(line) for line in cutoff.read_text().splitlines()])
            self.assertEqual(replay.keeper_restart_repeats_nothing(no_witness)[0], "not_run")

            # As in the historical run, R1 was withdrawn but the batch never arrived and the keeper was not killed.
            rows = [json.loads(line) for line in cutoff.read_text().splitlines()]
            prefix = _saved(root / "truncated", facts={"R1": 3, "N1": 4, "N2": 5},
                            records=rows[:-3], inputs=[],
                            stopped={"scenario": "prompt 1", "op": "owner", "unmet": ["R1 was no longer queued"]})
            self.assertEqual(replay.stale_request_never_typed(prefix)[0], "not_run")
            self.assertEqual(replay.keeper_restart_repeats_nothing(prefix)[0], "not_run")

    def test_the_new_request_is_the_operator_s_or_the_author_s(self):
        """#323: QA-034 passes with the operator's replacement as NEW, or with the author's own request once the
        operator dropped R1; R1 typed, or the request ahead of N2, still fails."""
        def author(root, typed):
            records = [*_msg(3, "operator", ["reviewer"], "review commit aaaaaaa"),
                       _out(3, "reviewer", "queued", why="busy"),
                       *_msg(4, "pm", ["reviewer"], "check docs/notes.md"),
                       *_msg(5, "lead-dev", ["reviewer"], "word_count"),
                       *_msg(6, "lead-dev", ["reviewer"], "Please review fix at bbbbbbb"),
                       _out(3, "reviewer", "dropped", why="dropped by @operator"),
                       *[_out(i, "reviewer", "delivered", term="t4", turn=3, started=True) for i in (4, 5, 6)]]
            return _saved(root, facts={"R1": 3, "N1": 4, "N2": 5, "NEW": 6}, records=records,
                          inputs=[_typed(records, "reviewer", typed)])
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            self.assertEqual(replay.stale_request_never_typed(self._stale(root / "operator"))[0], "pass")
            self.assertEqual(replay.stale_request_never_typed(author(root / "author", [4, 5, 6]))[0], "pass")
            self.assertEqual(replay.stale_request_never_typed(author(root / "r1", [3, 4, 5, 6]))[0], "fail")
            status, reason, _ = replay.stale_request_never_typed(author(root / "order", [4, 6, 5]))
            self.assertEqual((status, reason[:30]), ("fail", "the reviewer's input held [4, "))

    def test_no_transcript_is_copied(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            records = [*_msg(3, "operator", ["lead-dev"], "secret-free body")]
            team_dir, out = root / "team", root / "out"
            team_dir.mkdir()
            (team_dir / "work").mkdir()
            out.mkdir()
            transcript = root / "rollout.jsonl"
            text = factory.pane_message(records[0], "lead-dev")
            secret = "sk-not-a-real-token-but-a-marker"
            transcript.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n"
                                  + json.dumps({"type": "note", "token": secret}) + "\n")
            driver = replay.Replay.__new__(replay.Replay)
            driver.out, driver.archived, driver.facts, driver.manifest = out, False, {}, {}
            driver.lock, driver.report = threading.Lock(), types.SimpleNamespace(data={})
            driver.session_values = lambda: {}
            driver.team = types.SimpleNamespace(real=True, dir=team_dir, work=team_dir / "work", script=factory.SCRIPT,
                                                operator_harness="claude",
                                                qa=types.SimpleNamespace(installed_seen=lambda roots, h: []),
                                                harness_of=None)
            driver.live = types.SimpleNamespace(
                qa_transcripts=lambda roots, labelled: [("claude", transcript)], _user_text=live._user_text,
                tool_calls=lambda data: [], factory_module=lambda script: factory, split_seen=lambda seen: ([], []))
            log = "".join(json.dumps(r) + "\n" for r in records).encode()
            with (patch.object(replay.Replay, "snapshot", return_value={"folder": "snap-cutoff", "log_offset": len(log),
                                                                        "log_sha256": "x", "tail_incomplete": 0}),
                  patch.object(replay.Replay, "log_bytes", return_value=log),
                  patch.object(replay, "git", return_value="")):
                driver.archive()
            stored = b"".join(p.read_bytes() for p in out.rglob("*") if p.is_file())
            manifest = json.loads((out / "manifest.json").read_text())
            inputs = json.loads((out / "inputs.json").read_text())
        self.assertNotIn(secret.encode(), stored)
        self.assertNotIn(b"secret-free body", stored)
        self.assertEqual(manifest["transcripts"][0]["sha256"], hashlib.sha256(transcript_bytes := (
            json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n"
            + json.dumps({"type": "note", "token": secret}) + "\n").encode()).hexdigest())
        self.assertEqual(manifest["transcripts"][0]["bytes"], len(transcript_bytes))
        self.assertEqual([(e["id"], e["recipient"]) for e in inputs[0]["entries"]], [(3, "lead-dev")])
        self.assertEqual((inputs[0]["member"], manifest["transcripts"][0]["member"]), ("operator", "operator"))
        self.assertEqual(inputs[0]["line"], 1)


class E2EEvidenceSnapshotTests(unittest.TestCase):
    """--evidence-json (QA gate): the run's Evidence, private, round-trips through e2e.judge."""

    def test_a_passing_and_a_failing_run_round_trip_through_judge(self):
        sample = E2EJudgeTests().normal()
        failing = replace(sample, ci_count=0, tickets=(replace(sample.tickets[0], closed=None), *sample.tickets[1:]))
        for evidence in (sample, failing):
            text = json.dumps(e2e.evidence_snapshot(evidence), allow_nan=False)
            rebuilt = e2e.evidence_from(json.loads(text))
            self.assertEqual(e2e.judge(rebuilt), e2e.judge(evidence))
        self.assertTrue(all(r["status"] == "pass" for r in e2e.judge(sample)))
        self.assertIn("fail", {r["status"] for r in e2e.judge(failing)})
        self.assertEqual(e2e.evidence_from(json.loads(json.dumps(e2e.evidence_snapshot(sample)))).ready_seconds,
                         float("inf"))

    def test_evidence_from_refuses_a_missing_or_unknown_field(self):
        data = e2e.evidence_snapshot(E2EJudgeTests().normal())
        for label, broken in (("missing", {k: v for k, v in data.items() if k != "loaded"}),
                              ("unknown", {**data, "extra": 1}),
                              ("ticket", {**data, "tickets": [{**data["tickets"][0], "x": 1}, *data["tickets"][1:]]}),
                              ("message", {**data, "messages": [{k: v for k, v in data["messages"][0].items()
                                                                 if k != "turn"}]})):
            with self.subTest(label), self.assertRaises(ValueError):
                e2e.evidence_from(json.loads(json.dumps(broken)))

    def test_the_snapshot_is_private_and_a_failed_write_leaves_none(self):
        sample = E2EJudgeTests().normal()
        with tempfile.TemporaryDirectory() as directory:
            folder = pathlib.Path(directory)
            path = folder / "evidence.json"
            e2e.write_evidence_json(path, sample)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(e2e.judge(e2e.evidence_from(json.loads(path.read_text()))), e2e.judge(sample))
            path.write_text("an older, world-readable file")         # an existing target is left alone
            path.chmod(0o644)
            e2e.write_evidence_json(path, sample)
            self.assertEqual((path.read_text(), stat.S_IMODE(path.stat().st_mode)),
                             ("an older, world-readable file", 0o644))
            path.unlink()
            unwritable = patch.object(e2e, "evidence_snapshot", return_value={"value": object()})
            for label, target, failure in (("dump", path, patch.object(e2e.json, "dump", side_effect=OSError("full"))),
                                           ("type", path, unwritable),
                                           ("directory", folder / "a-directory", contextlib.nullcontext())):
                with self.subTest(label):
                    if label == "directory":
                        target.mkdir()
                        (target / "kept.txt").write_text("not a snapshot")
                    with failure:
                        e2e.write_evidence_json(target, sample)       # never raises
                    if label == "directory":
                        self.assertEqual((target / "kept.txt").read_text(), "not a snapshot")
                    else:
                        self.assertFalse(target.exists())

    def test_a_failed_snapshot_still_stops_the_team(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            (root / "taken").mkdir()
            parser = argparse.ArgumentParser()
            e2e.add_arguments(parser)
            args = parser.parse_args(["--tracker", "file", "--json", str(root / "result.json"),
                                      "--evidence-json", str(root / "taken")])
            team = types.SimpleNamespace(
                dir=root, skill=factory.SKILL, script=factory.SCRIPT, operator_start={},
                adapter=types.SimpleNamespace(model=lambda _: "qa", version=lambda _: "test"),
                qa=types.SimpleNamespace(id="12345678", installed=[], installed_seen=lambda roots, harness_of: []),
                harness_of=lambda record: None, env={"XDG_CACHE_HOME": str(root / "cache")},
                call=unittest.mock.Mock(return_value=(0, "")))

            @contextlib.contextmanager
            def real_team(*_args, setup, **_kwargs):
                setup(team)
                yield team

            def collect(_collector, observer, _move, _deadline, _checkpoint):
                observer.evidence.loaded = True
                return e2e.judge(observer.evidence)

            with (patch.object(live, "QATeam", real_team), patch.object(live, "_versions", return_value={}),
                  patch.object(live, "_operator_start", return_value=True), patch.object(live, "_operator_tab"),
                  patch.object(live, "_rodeo", return_value=types.SimpleNamespace(paste=unittest.mock.Mock())),
                  patch.object(e2e, "collect_run", collect), contextlib.redirect_stdout(io.StringIO())):
                e2e.run(args, None, None, None, None, live)
            team.call.assert_called_once_with("down", timeout=60)
            self.assertEqual(list((root / "taken").iterdir()), [])

    def test_evidence_json_is_for_the_file_tracker_only(self):
        parser = argparse.ArgumentParser()
        e2e.add_arguments(parser)
        args = parser.parse_args(["--tracker", "github", "--evidence-json", "/x/evidence.json"])
        fake_live = types.SimpleNamespace(Qualification=lambda *a, **k: types.SimpleNamespace(data={}),
                                          _versions=lambda: {}, QUALIFY_HARNESSES=("claude", "codex"))
        with patch.object(e2e.shutil, "which", return_value="/bin/true"):
            result = e2e.run_real(args, fake_live)
        self.assertEqual((result["status"], result["detail"]),
                         ("not_run", "--evidence-json works with the file tracker only"))
        self.assertIsNone(parser.parse_args(["--tracker", "file"]).evidence_json)

    def test_the_file_fixture_pins_the_branch_local_evidence_samples(self):
        with tempfile.TemporaryDirectory() as directory:
            run = pathlib.Path(directory)
            with contextlib.redirect_stdout(io.StringIO()):
                fixture = e2e.make_local(run, factory.SKILL)
            e2e.write_formation(fixture.root, "true", [("operator", "codex", "m"), ("members.lead-dev", "codex", "m"),
                                                       ("members.reviewer", "claude", "m")],
                                worktree=e2e.DEVELOPER_BRANCH)
            self.assertIn(f'worktree = "{e2e.DEVELOPER_BRANCH}"', (fixture.root / "factory.toml").read_text())
            cfg = factory.Config(fixture.root)
            plan = factory.plan(cfg, "lead-dev", None)
        self.assertEqual(pathlib.Path(plan["dir"]).resolve(), fixture.developer.resolve())
        self.assertEqual(plan.get("branch"), e2e.DEVELOPER_BRANCH)
        source = inspect.getsource(e2e.LocalEvidence.collect)
        self.assertIn('f"refs/heads/{DEVELOPER_BRANCH}"', source)
        self.assertIn("worktree=None if github else DEVELOPER_BRANCH", inspect.getsource(e2e.run_real))


class E2EGitHubEvidenceTests(unittest.TestCase):
    def test_scope_accepts_discoveries_and_rejects_missing_or_foreign_cards(self):
        seeded = {1, 2, 3}
        observation = {"truncated": False, "hidden_items": 0,
                       "project": {"title": "factory-qa-fixture", "owner": "pkieltyka", "number": 42}}
        for name, numbers, foreign_url, hidden, scoped in (
                ("discovery", {1, 2, 3, 4}, None, 0, True),
                ("missing seed", {1, 2, 4}, None, 0, False),
                ("foreign card", {1, 2, 3, 4}, "https://github.com/pkieltyka/factory/issues/4", 0, False),
                ("hidden card", seeded, None, 1, False)):
            with self.subTest(name=name):
                repo = e2e.GitHubFixture.__new__(e2e.GitHubFixture)
                repo.name, repo.project = "factory-qa-fixture", "pkieltyka/42"
                repo.prefix, repo.base = "qa/fixture/", "qa/fixture/main"
                repo.master, repo.initial = "master-sha", "seed-sha"
                repo.other_refs = {"master": repo.master}
                repo.manifest = {"issues": [{"number": number} for number in sorted(seeded)]}
                cards = [{"number": number, "url": foreign_url if number == 4 and foreign_url else
                          f"{e2e.QA_URL}/issues/{number}"} for number in sorted(numbers)]
                repo.todos = unittest.mock.Mock(return_value={**observation, "hidden_items": hidden,
                    "columns": [{"status": "Todo", "cards": cards}]})
                repo.branch_head = lambda _: repo.master
                repo.refs = lambda: {**repo.other_refs, repo.base: repo.initial}
                repo.save_manifest = unittest.mock.Mock()
                issue_url = f"{e2e.QA_URL}/issues/4"
                replies = {f"repos/{e2e.QA_REPO}/issues/4": {"node_id": "new-issue", "html_url": issue_url}}

                def read(path):
                    return replies[path] if path in replies else []

                repo.api = unittest.mock.Mock(side_effect=read)
                evidence = e2e.Evidence(tuple(e2e.Ticket(f"#{number}", planned=1) for number in sorted(seeded)),
                                        github=True, scoped=True)
                collector = e2e.GitHubEvidence.__new__(e2e.GitHubEvidence)
                collector.repo, collector.head = repo, repo.initial
                collector.observer = types.SimpleNamespace(evidence=evidence, stamp=lambda: 2)
                if scoped:
                    collector.refresh_forge()
                    collector.refresh_forge()
                    self.assertEqual(repo.manifest["discoveries"],
                                     [{"number": 4, "id": "new-issue", "url": issue_url}])
                    self.assertEqual(repo.api.call_args_list.count(call(f"repos/{e2e.QA_REPO}/issues/4")), 1)
                else:
                    with self.assertRaisesRegex(RuntimeError, "the run's project"):
                        collector.refresh_forge()
                    repo.api.assert_not_called()
                verdict = next(row for row in e2e.judge(evidence) if row["name"] == "scoped-writes")
                self.assertEqual(verdict["status"], "pass" if scoped else "fail")

    def test_open_ticket_branch_does_not_inherit_earlier_implementation_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = e2e.make_local(pathlib.Path(directory), factory.SKILL)
            e2e.implement_fixture(repo.root, 1)
            e2e.git(repo.root, "add", "--", "calc", "tests")
            e2e.git(repo.root, "commit", "-m", "Integrate the first item")
            e2e.git(repo.root, "push", "origin", "main")
            e2e.git(repo.root, "switch", "-c", "qa/fixture/2", "origin/main")
            e2e.git(repo.root, "update-ref", "refs/heads/main", repo.initial)
            evidence = e2e.Evidence((e2e.Ticket("#2"),))
            collector = e2e.GitHubEvidence.__new__(e2e.GitHubEvidence)
            api = unittest.mock.Mock()
            collector.repo = types.SimpleNamespace(root=repo.root, base="main", prefix="qa/fixture/", api=api)
            stamps = iter(range(1, 10))
            collector.observer = types.SimpleNamespace(evidence=evidence, collect=lambda: None, stamp=stamps.__next__)
            collector.open_prs = {}
            collector.next_forge_read = float("inf")
            collector.collect()
            self.assertIsNone(evidence.tickets[0].changed)
            api.assert_not_called()
            e2e.implement_fixture(repo.root, 2)
            e2e.git(repo.root, "add", "--", "calc", "tests")
            e2e.git(repo.root, "commit", "-m", "Implement the second item")
            e2e.git(repo.root, "switch", "main")
            for posted in (True, False):
                with self.subTest(plan_present_at_first_change=posted):
                    evidence.tickets = (e2e.Ticket("#2"),)
                    plan = {"body": "Plan: Add mean with tests"}
                    api.reset_mock()
                    api.return_value = [plan] if posted else []
                    collector.collect()
                    api.assert_called_once_with(f"repos/{e2e.QA_REPO}/issues/2/comments?per_page=100")
                    ticket, = evidence.tickets
                    api.return_value = [plan]
                    ticket = collector.observe_plan(ticket)
                    self.assertEqual(e2e.ordered(ticket.planned, ticket.changed), posted)

    def test_approval_between_forge_polls_requires_an_open_pr_at_the_same_head(self):
        revision = "a" * 40
        verdict = e2e.Message(7, "reviewer", "operator", f"status: approve; item #2; commit {revision}",
                              1, delivered=2)
        for state, head in (("open", revision), ("closed", revision), ("open", "b" * 40)):
            with self.subTest(state=state, head=head):
                evidence = e2e.Evidence((e2e.Ticket("#2"),), messages=(verdict,))
                collector = e2e.GitHubEvidence.__new__(e2e.GitHubEvidence)
                api = unittest.mock.Mock(return_value={"state": state, "head": {"sha": head},
                                                       "merged_at": "2026-11-27T11:00:00Z" if state == "closed" else None})
                collector.repo = types.SimpleNamespace(api=api)
                collector.observer = types.SimpleNamespace(evidence=evidence, stamp=lambda: 3)
                collector.open_prs = {10: ("#2", revision)}
                collector.approvals = {}
                collector.observe_approvals()
                collector.observe_approvals()
                expected = (verdict,) if state == "open" and head == revision else ()
                self.assertEqual(collector.approvals[10, revision], expected)
                api.assert_called_once_with(f"repos/{e2e.QA_REPO}/pulls/10")

    def test_fresh_verifier_can_fetch_the_latest_integration_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            repo = e2e.make_local(root, factory.SKILL)
            inspection = root / "inspection.git"
            e2e.git(root, "clone", "--bare", "--no-local", str(repo.origin), str(inspection))
            collector = e2e.GitHubEvidence.__new__(e2e.GitHubEvidence)
            collector.repo = types.SimpleNamespace(base="main")
            collector.inspection = inspection
            e2e.git(inspection, "remote", "add", "forge", str(repo.origin))
            e2e.implement_fixture(repo.root, 1)
            e2e.git(repo.root, "add", "--", "calc", "tests")
            e2e.git(repo.root, "commit", "-m", "Integrate the clamp change")
            e2e.git(repo.root, "push", "origin", "main")
            head = collector.fetch_main()
            self.assertNotEqual(head, repo.initial)
            self.assertTrue(e2e.LocalEvidence.verify(inspection, head, lambda checkout: e2e.accepts(checkout, 1)))

    def test_fixture_waits_for_the_exact_board_after_recent_writes(self):
        fixture = e2e.GitHubFixture.__new__(e2e.GitHubFixture)
        expected = {1: "Todo", 2: "Todo", 3: "Todo"}
        incomplete = {1: "Todo", 2: "Todo"}
        with (patch.object(fixture, "board", side_effect=[incomplete, expected]) as board,
              patch.object(e2e.time, "sleep") as sleep):
            fixture.wait_for_board(expected)
        self.assertEqual(board.call_count, 2)
        sleep.assert_called_once_with(1)
        with patch.object(fixture, "board", return_value={**expected, 4: "Todo"}):
            with self.assertRaisesRegex(RuntimeError, "does not show exactly this run's cards"):
                fixture.wait_for_board(expected, timeout=0)

    def test_check_requires_a_real_test_job_completed_before_merge(self):
        revision = "a" * 40
        merge = e2e.forge_time("2026-11-27T10:20:00Z")
        for completion, log_reads, expected in (
                ("2026-11-27T10:10:00Z", ["12:00:00 Ran 3 tests in 0.01s\n"], 3),
                ("2026-11-27T10:10:00Z", ["12:00:00 Ran 0 tests in 0.01s\n"], 0),
                ("2026-11-27T10:30:00Z", [], 0),
                ("2026-11-27T10:10:00Z", [RuntimeError("pass --allow-escape-sequences to output it anyway"),
                                          "12:00:00 \x1b[32mRan \x1b[1m5\x1b[0m tests in 0.01s\n"], 5)):
            with self.subTest(completion=completion, log_reads=log_reads):
                api = f"repos/{e2e.QA_REPO}/actions"
                responses = {
                    f"{api}/runs?head_sha={revision}&status=success": {"workflow_runs": [
                        {"id": 1, "head_branch": "qa/fixture/7", "head_sha": revision, "name": "Tests"}]},
                    f"{api}/runs/1/jobs": {"jobs": [
                        {"id": 4, "name": "tests", "conclusion": "success", "completed_at": completion}]},
                }
                forge = e2e.GitHubEvidence.__new__(e2e.GitHubEvidence)
                forge.repo = types.SimpleNamespace(prefix="qa/fixture/", api=responses.__getitem__, gh=None)
                forge.checks = {}
                with patch.object(forge.repo, "gh", side_effect=log_reads) as read_logs:
                    self.assertEqual(forge.checked(revision, merge), expected)
                expected_reads = [call("run", "view", "--repo", e2e.QA_REPO, "--job", "4", "--log", text=True)]
                if len(log_reads) == 2:
                    expected_reads.append(call("api", "--allow-escape-sequences", f"{api}/jobs/4/logs", text=True))
                self.assertEqual(read_logs.call_args_list, expected_reads if log_reads else [])


class E2ELocalEvidenceTests(unittest.TestCase):
    def test_approval_must_precede_the_local_merge_not_just_its_push(self):
        for late in (False, True):
            with self.subTest(late=late), tempfile.TemporaryDirectory() as directory:
                repo = e2e.make_local(pathlib.Path(directory), factory.SKILL)
                e2e.git(repo.root, "worktree", "add", "-b", "qa/lead-dev", str(repo.developer), repo.initial)
                tickets = tuple(e2e.Ticket(f"({n})") for n in range(1, 4))
                evidence = e2e.Evidence(tickets)
                counter = iter(range(1, 100))
                observer = types.SimpleNamespace(evidence=evidence, collect=lambda: None, stamp=counter.__next__)
                local = e2e.LocalEvidence(repo, observer)
                e2e.move_file_item(repo.root, "(1)", "In progress", "plan: clamp the value and cover its boundaries")
                local.collect()
                e2e.implement_fixture(repo.developer, 1)
                e2e.git(repo.developer, "add", "--", "calc", "tests")
                e2e.git(repo.developer, "commit", "-m", "Implement (1)")
                revision = e2e.git(repo.developer, "rev-parse", "HEAD").stdout.strip()
                local.collect()

                def send_verdict():
                    evidence.messages = (e2e.Message(1, "reviewer", "lead-dev",
                        f"**status:** approve for (1) at `{revision}`", observer.stamp(),
                        delivered=observer.stamp(), outcome="delivered"),)
                    local.collect()

                if not late:
                    send_verdict()
                e2e.git(repo.root, "merge", "--no-ff", "-m", "Integrate (1)", revision)
                local.collect()
                if late:
                    send_verdict()
                merge = e2e.git(repo.root, "rev-parse", "HEAD").stdout.strip()
                e2e.move_file_item(repo.root, "(1)", "Done", f"work: {merge}")
                e2e.git(repo.root, "push", "origin", "main")
                local.collect()
                first = evidence.tickets[0]
                self.assertEqual(first.branch_proof, not late)
                self.assertEqual(first.revision, "" if late else revision)
                self.assertEqual(first.test_count, 0 if late else 2)
                self.assertEqual(first.closed is None, late)


class SkillTextTests(unittest.TestCase):
    def test_the_install_example_never_copies_into_an_existing_skill(self):
        """The documented copy works for a fresh destination and keeps an existing installation intact."""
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
                                  env={"HOME": str(home), "PATH": os.environ["PATH"]}, check=False).returncode

        self.assertEqual(run(), 0)
        self.assertIn("name: factory\n", (installed / "SKILL.md").read_text())
        (installed / "SKILL.md").write_text("an older skill\n")
        self.assertNotEqual(run(), 0)
        self.assertEqual((installed / "SKILL.md").read_text(), "an older skill\n")
        self.assertFalse((installed / "skill").exists())

    def test_leading_names_the_sandbox_exclude(self):
        leading = (factory.SKILL / "references" / "leading.md").read_text()
        line = next(line for line in leading.splitlines() if "the sandbox's mount points" in line)
        for text in ("`.git/info/exclude`", "which every worktree reads", "never stage them, and do not delete one",
                     "placeholder visible in other worktrees", "stays hidden until you stage it with `git add -f`"):
            self.assertIn(text, line)

    def test_bring_up_alone_starts_no_new_work(self):
        """#295: a request only to bring the team up resumes work in progress and starts nothing else, and work
        reserved for the owner is never assigned. The recovery steps no longer read as "hand out open work"."""
        skill = (factory.SKILL / "SKILL.md").read_text()
        commands = skill.split("## Commands", 1)[1].split("\n## ", 1)[0]
        for text in ("asks only to bring the team up", "already assigned and in progress",
                     "start no other item until the owner says so", "even when a `ready work` note arrives",
                     "Never assign work that the tracker or `FACTORY.md` reserves for the owner."):
            self.assertIn(text, commands)
        recover = (factory.SKILL / "references" / "cmd_continue.md").read_text()
        steps = recover.split("## Reconcile before assigning", 1)[1].split("\n## ", 1)[0]
        self.assertNotIn("still needs assignment", steps)
        self.assertIn("check that the task is still unfinished", steps)
        self.assertIn("When the owner asked only to bring the team up, start no new tracker item", steps)
        self.assertIn("in every case assign no work reserved for the owner", steps)
        self.assertIn("(../SKILL.md#commands)", steps)

    def standing_orders(self):
        leading = (factory.SKILL / "references" / "leading.md").read_text()
        before, section = leading.split("\n### Standing orders\n", 1)
        return before, section.split("\n## ", 1)[0]

    def test_a_standing_order_is_recorded_and_outlives_lost_context(self):
        """#350: an owner who says not to ask them has given a standing order. It is a tracker item, so the operator
        finds it after compaction, a restart or a bare /factory and carries on without the owner's go. The item is a
        record: with one item allowed in progress, it does not take that place."""
        _, section = self.standing_orders()
        for text in ('(they are away, the team runs overnight, "don\'t ask me"), that is a standing order',
                     "It is also the owner's go for the items it covers",
                     "open an item titled `Standing order` and keep it in progress under your name",
                     "the owner's words, the IDs of the items it covers, when it ends and when it was given",
                     "It is a record, not work: it takes none of the places `FACTORY.md` allows for items in progress.",
                     "With no items named, it covers what you could already take.",
                     "Items that become ready later are covered only if the owner said so.",
                     "With no end named, it ends when the covered items are integrated or set aside.",
                     "Only the owner's own words in your pane give, widen or extend one",
                     "narrows or revokes it there, obey at once and have the same item updated",
                     "After compaction, a restart or a bare `/factory`,** reconciliation finds that item",
                     "While it is open and its recorded end has not come, the order is in force",
                     "carry on with the items it records, without the owner's go"):
            self.assertIn(text, section)
        self.assertIn("- One item is in progress at a time.", (factory.SKILL / "templates/FACTORY.md").read_text())
        commands = (factory.SKILL / "SKILL.md").read_text().split("## Commands", 1)[1].split("\n## ", 1)[0]
        self.assertIn("even when a `ready work` note arrives. A [standing order](references/leading.md#standing-orders)"
                      " in force on the tracker is the owner having said so for the items it covers. Never assign work",
                      commands)
        recover = (factory.SKILL / "references" / "cmd_continue.md").read_text()
        steps = recover.split("## Reconcile before assigning", 1)[1].split("\n## ", 1)[0]
        self.assertIn("An open `Standing order` item there may still be in force: read [Standing orders]"
                      "(leading.md#standing-orders) now.", steps)
        self.assertIn("start no new tracker item that a standing order in force does not cover, and in every case", steps)

    def test_under_a_standing_order_the_operator_decides_and_asks_nothing(self):
        """#350: the operator of an unattended team never waits on a question to the owner. It decides what it would
        have asked and has the decision and its reason recorded. The order comes before every instruction to ask the
        owner or another person, and the ones an operator meets first point to it."""
        before, section = self.standing_orders()
        for text in ("ask the owner nothing: use no question tool and end no turn on a question to them",
                     "This comes before every instruction in this skill to ask, tell or wait for the owner or another"
                     " person.",
                     "Still end your turn to wait for the team.",
                     "What you would have asked the owner about a covered item, decide yourself",
                     "members' `--needs-reply` questions, plan choices and disagreements between members",
                     "record each decision and its reason on the item it concerns, for the owner to review"):
            self.assertIn(text, section)
        exception = "unless a [standing order](#standing-orders) is in force"
        for text in ("| `blocked` | Resolve the block if authorized.", "| `NAME is blocked` | Resolve the current block,",
                     "ask the owner once in your pane"):
            with self.subTest(text=text):
                line = next(line for line in before.splitlines() if text in line)
                self.assertIn(exception, line)
        self.assertIn("the owner answers in that pane. A [standing order](#standing-orders) in force replaces both: ask"
                      " the owner nothing and follow it.", before)
        skill = (factory.SKILL / "SKILL.md").read_text()
        self.assertIn("Do not press keys there. A [standing order](references/leading.md#standing-orders) in force says"
                      " what to do instead of asking.", skill.split("## Launch", 1)[1].split("\n## ", 1)[0])
        recover = (factory.SKILL / "references" / "cmd_continue.md").read_text()
        self.assertIn("It comes before every instruction on this page to ask the owner or the user, the trust prompt"
                      " above included.", recover)

    def test_a_standing_order_lifts_no_limit(self):
        """#350: "don't ask me" authorizes nothing. What is reserved for the owner, or needs a person in a pane, sets
        one item aside with the question recorded; that item frees its place and independent work continues."""
        _, section = self.standing_orders()
        for text in ("Being told not to ask authorizes no push, merge, deployment, destructive operation, spending or"
                     " send outside the team beyond what `FACTORY.md` allows.",
                     "a decision that the tracker or `FACTORY.md` reserves for the owner",
                     "a question about an item the order does not cover",
                     "anything this skill leaves to a person in a pane, such as a trust prompt, a member's question or"
                     " prompt, or a message that did not start a turn",
                     "Leave that pane untouched.",
                     "Set the one item aside, with the question, the options and your recommendation recorded on it; it"
                     " then takes no place in progress.",
                     "Tell the member who asked that its item is set aside for the owner.",
                     "If it asked through Factory with `--needs-reply`, use `--reply-to N`. Otherwise send an ordinary"
                     " `say` to the member.",
                     "Continue with independent work.",
                     "have the tracker owner close its item with the reason",
                     "each decision you made for the owner, and each item set aside with its question"):
            self.assertIn(text, section)

    def test_operator_ends_its_turn_to_wait(self):
        """Phase 9: a Claude Code operator kept one turn polling after it assigned, so the team was never quiet
        (@architect). The skill tells the operator to end its turn, except for a wait on its own command."""
        leading = (factory.SKILL / "references" / "leading.md").read_text()
        section = leading.split("## Messages and status", 1)[1].split("\n## ", 1)[0]
        self.assertIn("end your turn", section)
        self.assertIn("Do not poll", section)
        self.assertIn("end your turn to wait for a teammate", (factory.SKILL / "SKILL.md").read_text())
        self.assertIn("bounded CI wait", (factory.SKILL / "references" / "pull-requests.md").read_text())

    def test_skill_text_teaches_replace_and_drop(self):
        """#243: the operator's skill, leading.md and the members' instructions name say --replaces and drop, and
        the line a replacing message starts with."""
        skill = (factory.SKILL / "SKILL.md").read_text()
        leading = (factory.SKILL / "references" / "leading.md").read_text()
        member = (factory.SKILL / "templates" / "member-prompt.md").read_text()
        for text in (skill, leading):
            self.assertIn("--replaces N", text)
            self.assertIn("factory.py drop N", text)
        self.assertIn("This replaces message N.", leading)
        self.assertIn("This replaces message N.", member)
        self.assertIn("--replaces N", member)
        for text in (leading, member):
            self.assertIn("Write a replacement so it stands on its own.", text)
            self.assertIn("inbox --id", text)
            self.assertNotIn("number and sender", text)

    def test_skill_text_teaches_cancel_and_release(self):
        """#244: the operator's skill and leading.md name cancel, down --cancel and release; the member prompt knows
        the cancel notice's first line."""
        skill = (factory.SKILL / "SKILL.md").read_text()
        leading = (factory.SKILL / "references" / "leading.md").read_text()
        member = (factory.SKILL / "templates" / "member-prompt.md").read_text()
        for text in (skill, leading):
            for command in ("factory.py cancel NAME", "factory.py down NAME --cancel", "factory.py release NAME"):
                self.assertIn(command, text)
        for text in (skill, leading):                                 # @reviewer on #262: no promised stop
            self.assertIn("may not end the turn", text)
        first = factory.cancel_text("operator", None, []).splitlines()[0]
        self.assertIn(first.split(".")[0], member)
        self.assertIn("queued (held)", member)

    def test_skill_text_teaches_separate_reviews(self):
        """#249: a separate review is a guide in leading.md and a request template, with no command: verdicts go
        only to the operator, a safety warning goes at once, and the text promises no secrecy."""
        leading = (factory.SKILL / "references" / "leading.md").read_text()
        template = (factory.SKILL / "templates" / "review-request.md").read_text()
        section = leading.split("## Review and integrate", 1)[1].split("\n## ", 1)[0]
        self.assertIn("(../templates/review-request.md)", section)
        self.assertIn("(../references/leading.md#review-and-integrate)", template)
        for text in (section, template):
            self.assertIn("--needs-reply", text)
            self.assertIn("keeps nothing secret", text)
        self.assertIn("only to you", section)
        self.assertIn("only to me", template)                          # the operator sends it, whatever its name
        self.assertIn("--reply-to", template)
        self.assertIn("at once", template)
        self.assertIn("factory.py drop N", section)
        self.assertIn("`factory.py waive-reply N --for NAME`", section)           # @reviewer: a replaced reviewer
        role = (factory.SKILL / "roles" / "reviewer.md").read_text()      # @operator on #249: the role agrees
        self.assertIn("separate review, send it only to {operator}", role)

    @staticmethod
    def pages():
        root = factory.SKILL.parent
        return [root / "README.md", *sorted((root / "docs").glob("*.md")),
                *sorted(factory.SKILL.rglob("*.md")), *sorted(factory.SKILL.rglob("*.toml"))]

    @classmethod
    def examples(cls):
        invocation = re.compile(r"^((?:python3\s+)?(?:\S+/)?factory\.py|/factory)\s+([a-z][a-z-]*)\b(.*)")
        for page in cls.pages():
            fenced = False
            for line in page.read_text().splitlines():
                if line.startswith("```"):
                    fenced = not fenced
                    continue
                spans = [line.split(" #", 1)[0].strip()] if fenced else re.findall(r"`([^`]+)`", line)
                for span in spans:
                    if match := invocation.match(span):
                        yield page, *match.groups()

    @staticmethod
    def help_text(*args):
        return subprocess.run([sys.executable, str(SCRIPT), *args, "--help"], text=True,
                              capture_output=True, check=True).stdout

    def test_no_removed_commands_or_stale_instructions(self):
        removed = re.compile(
            r"\bherdr\b(?!-(?:core|app|select)\b|(?: desktop)? app\b)"   # v1's herdr; not hc, the app or herdr-select
            r"|\bHERDR_\w+|(?<!\w)(?:factory\.py|/factory)\s+(?:wait|prompt|continue)\b"
            r"|(?<!\w)--(?:seen|restart|no-brief)\b|\bv1\b"
            r"|factory2", re.IGNORECASE)
        for page in self.pages():
            for number, line in enumerate(page.read_text().splitlines(), 1):
                prose = re.sub(r"https?://[^\s)>`]+", "", line)
                prose = prose.replace("git status --porcelain=v1", "git status")  # Git's status format
                self.assertIsNone(removed.search(prose), f"{page}:{number}: {line}")

    def test_commands_named_in_the_text_exist(self):
        commands = set(re.search(r"\{([a-z,-]+)\}", self.help_text())[1].split(","))
        private = {"keeper", "init", "harnesses", "check"}
        for page, invocation, command, _ in self.examples():
            with self.subTest(page=page.name, invocation=invocation, command=command):
                supported = (commands - private) | {"setup"} if invocation == "/factory" else commands
                self.assertIn(command, supported)

    def test_flags_named_in_the_text_exist(self):
        options = {}
        for page, _, command, tail in self.examples():
            flags = set(re.findall(r"(?<![\w-])--[a-z][a-z-]*", tail))
            if not flags:
                continue
            if command not in options:
                options[command] = set(re.findall(r"(?<![\w-])--[a-z][a-z-]*", self.help_text(command)))
            self.assertFalse(flags - options[command], f"{page}: {command} {tail}")

    def test_status_words_in_leading_are_the_real_ones(self):
        leading = (factory.SKILL / "references/leading.md").read_text()
        table = leading.split("| Status | Action |", 1)[1].split("\n\n", 1)[0]
        states = {"not started", "starting", "idle", "working", "done", "blocked", "error", "gone"}
        hints = {"first brief N is still", "no confirmed brief", "no pane", "operator: not reachable",
                 "keeper: not running", "keeper: could not be checked", "operator: unstarted message"}
        words = {word for row in table.splitlines() if row.startswith("|")
                 for word in re.findall(r"`([^`]+)`", row.split("|", 2)[1])}
        self.assertEqual(words, states | hints)
        source = (inspect.getsource(factory.cmd_status) + inspect.getsource(factory._pending_brief_line)
                  + inspect.getsource(factory.operator_unstarted))
        for hint in hints - {"first brief N is still"}:
            self.assertIn(hint, source)
        self.assertIn("first brief {", source)

    def test_note_table_matches_the_keeper(self):
        leading = (factory.SKILL / "references/leading.md").read_text()
        table = leading.split("| Note | Action |", 1)[1].split("\n\n", 1)[0]
        names = {name.removeprefix("NAME ") for row in table.splitlines() if row.startswith("|")
                 for name in re.findall(r"`([^`]+)`", row.split("|", 2)[1])}
        producers = {
            factory.Keeper._episode: {"is blocked", "hit an error"},
            factory.end_cause: {"exited", "was killed", "hc stopped", "was lost", "its harness ended"},
            factory.quiet_text: {"team quiet"},
            factory.Keeper._ready_result: {"ready work"},
            factory.Keeper._unstarted_notes: {"did not start a turn"},
        }
        self.assertEqual(names, set().union(*producers.values()))
        for producer, phrases in producers.items():
            for phrase in phrases:
                self.assertIn(phrase, inspect.getsource(producer), producer.__name__)

    def test_outcome_words_are_the_real_ones(self):
        diagnostics = {"nothing sent", "not stored", "not confirmed stored"}
        for name in ("references/leading.md", "templates/member-prompt.md"):
            page = (factory.SKILL / name).read_text()
            for word in set(factory.OUTCOMES) | diagnostics:
                self.assertIn(f"`{word}`", page, name)
        for diagnostic in diagnostics:
            self.assertIn(diagnostic, inspect.getsource(factory.cmd_say))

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
                                        "frontend-dev", "designer", "qa", "researcher", "reviewer-2", "scheduler"})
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

    def test_template_formation_has_no_active_autonomy_key(self):
        sample = (factory.SKILL / "templates/factory.toml").read_text()
        before_tables = sample.split("\n[operator]", 1)[0]
        parsed = tomllib.loads(sample)
        for key in ("quiet_grace", "ready_check", "ready_check_every"):
            with self.subTest(key=key):
                self.assertNotIn(key, parsed)
                self.assertRegex(before_tables, rf"(?m)^# {key} = ")

    def test_template_ready_check_command(self):
        sample = (factory.SKILL / "templates/factory.toml").read_text()
        setting = next(line[2:] for line in sample.splitlines() if line.startswith("# ready_check = "))
        command = tomllib.loads(setting)["ready_check"]
        template = (factory.SKILL / "templates/TODO.md").read_text()
        item = "- [ ] (7) Check the ready queue"
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "TODO.md"
            for contents, code, output in (
                (None, 2, ""),
                (template, 1, ""),
                (template.replace("## Backlog", f"## Backlog\n\n{item}"), 1, ""),
                (template.replace("## Ready", f"## Ready\n\n{item}"), 0, item + "\n"),
            ):
                if contents is not None:
                    path.write_text(contents)
                with self.subTest(code=code, contents=contents):
                    result = subprocess.run(["sh", "-c", command], cwd=directory, text=True, capture_output=True)
                    self.assertEqual((result.returncode, result.stdout), (code, output))

    def test_template_workflow_is_the_spec_default(self):
        spec = factory.SKILL.parent / "specs/projects/factory/components/cli_skill.md"
        default = spec.read_text().split("Default `## Workflow` for `templates/FACTORY.md`:", 1)[1]
        expected = default.split("```markdown", 1)[1].split("```", 1)[0].strip()
        brief = (factory.SKILL / "templates/FACTORY.md").read_text()
        workflow = brief.split("## Workflow", 1)[1].split("## Notes", 1)[0].strip()
        self.assertEqual(workflow, expected)
        self.assertIn("Only pm writes the tracker when present. Without pm, the operator writes it.", workflow)
        self.assertIn("an architect may commit its own", workflow)              # #251: matches its instructions

    def test_workflow_names_each_handoff_and_every_role_points_to_its_step(self):
        """#335: the Workflow names who hands what to whom, and each role points to its own steps."""
        brief = (factory.SKILL / "templates/FACTORY.md").read_text()
        workflow = brief.split("## Workflow", 1)[1].split("## Notes", 1)[0]
        rows = dict(re.findall(r"^\| \d\. ([^|]+?) \| (.+) \|$", workflow, re.M))
        self.assertEqual(list(rows), ["Direction", "Prepare", "Plan", "Build", "Review", "Integrate",
                                      "Record and continue"])
        self.assertIn("the tracker owner (pm, otherwise the operator) adds one state line to the **existing item**",
                      workflow)
        for step, state in (("Prepare", "Record **assigned**"), ("Plan", "Record **plan approved** with that SHA"),
                            ("Build", "records **built** from that message ID"),
                            ("Review", "Record the **verdict** against the reviewed head"),
                            ("Record and continue", "records **merged** with the resulting commit")):
            self.assertIn(state, rows[step], step)
        self.assertIn("one ordinary review request to the reviewer and the tracker owner", rows["Build"])
        self.assertIn("a `dispatch: auto` ticket counts as ready when filed, an owner-dispatched one waits for the owner",
                      rows["Direction"])
        self.assertIn("The planning architect checks fit when present.", rows["Review"])
        self.assertIn("Small fixes may skip planning; the rest of this step applies when there is a plan.",
                      rows["Plan"])                                      # no plan, no plan commit to record
        self.assertIn("The operator, an architect or pm can commission the researcher", rows["Prepare"])
        pointers = {"researcher": "Prepare", "designer": "Prepare and Review", "architect": "Plan",
                    "lead-dev": "Build", "frontend-dev": "Build", "reviewer": "Review", "qa": "Review",
                    "pm": "Record and continue", "scheduler": "Direction"}
        self.assertEqual(sorted(pointers), sorted(p.stem for p in (factory.SKILL / "roles").glob("*.md")))
        for role, steps in pointers.items():
            own = factory.parse_role(factory.SKILL / "roles" / f"{role}.md")[1]
            own = own.split("**You own**", 1)[1].split("**You output**", 1)[0].rstrip()
            self.assertTrue(own.endswith(f"\n- For your handoff, see {steps} in the Workflow section of `{{brief}}`."),
                            role)
            for step in steps.split(" and ") if steps != "Record and continue" else [steps]:
                self.assertIn(step, rows, role)

    def test_commissioning_and_recovery_point_to_the_workflow(self):
        """#335: pm and the leading guide agree on who commissions what; recovery names the assignment."""
        pm = (factory.SKILL / "roles/pm.md").read_text()
        leading = (factory.SKILL / "references/leading.md").read_text()
        skill = (factory.SKILL / "SKILL.md").read_text()
        self.assertIn("- Assign tracker items or build work, or change priorities: propose to {operator}.", pm)
        assign = leading.split("## Assign and coordinate", 1)[1].split("\n## ", 1)[0]
        self.assertIn("Carry each item through the Workflow in `FACTORY.md`", assign)
        self.assertIn("You assign tracker items and build work and decide scope. Members may request reviews and"
                      " advice directly and commission the jobs a specialist's role accepts from them", assign)
        self.assertNotIn("new work and scope come from you", leading)
        self.assertIn("send one self-contained correction with `--replaces N`, `--review-branch` and the new full"
                      " `--review-commit`", leading)
        compaction = next(line for line in skill.splitlines() if "After compaction" in line)
        self.assertIn("[reconcile before assigning](references/cmd_continue.md#reconcile-before-assigning)", compaction)
        self.assertIn("\n## Reconcile before assigning\n", (factory.SKILL / "references/cmd_continue.md").read_text())
        with Env(formation({"lead-dev": CATALOG_MEMBERS["lead-dev"]})) as e:
            prompt = e.run("brief", "lead-dev").stdout
            path = str(factory.Config(e.repo).brief_file)
        self.assertIn(f"and the team brief at `{path}`. Then reread your tracker item, when your work has one, and"
                      " the inbox messages for your assignment: recent `inbox` entries show it, and `inbox --id N`"
                      " reopens a known handoff.", prompt)
        self.assertIn(f"- For your handoff, see Build in the Workflow section of `{path}`.", prompt)

    def test_shared_checkout_review_guides_preserve_commit_order(self):
        brief = (factory.SKILL / "templates/FACTORY.md").read_text()
        leading = (factory.SKILL / "references/leading.md").read_text()
        prs = (factory.SKILL / "references/pull-requests.md").read_text()
        self.assertIn("operator commits ordinary changes after review approval", brief)
        self.assertIn("authorized ticket branch before requesting both reviews", brief)
        self.assertIn("Integrate only after both reviewers approve that commit", brief)
        separate = leading.split("- **Separate reviews.**", 1)[1].split("\n- ", 1)[0]
        self.assertIn("Prepare the commit before requesting both reviews", separate)
        self.assertIn("commit the developer's task files on an authorized ticket branch", separate)
        self.assertIn("Integrate only after both reviewers approve that commit", separate)
        shared = prs.split("- **Shared checkout:**", 1)[1].split("\n- ", 1)[0]
        self.assertIn("commit on the ticket branch after the reviewer approves the exact diff", shared)
        self.assertIn("commit the developer's changes on that branch before asking both reviewers", shared)
        self.assertIn("Give both the same exact commit. After both approve it, follow the push, checks and merge steps",
                      shared)

    def test_team_brief_uses_pane_titles(self):
        with Env() as env:
            brief = env.run("brief").stdout
        self.assertIn("each in its own pane", brief)
        self.assertIn("their pane's title", brief)


class DocumentationTests(unittest.TestCase):
    def test_relative_links_and_headings(self):
        root = factory.SKILL.parent
        pages = [root / "README.md", *sorted((root / "docs").glob("*.md")), factory.SKILL / "SKILL.md"]
        pages += sorted((factory.SKILL / "references").glob("*.md"))
        pages += sorted((factory.SKILL / "recipes").glob("*.md"))
        for page in pages:
            for href in re.findall(r"\]\(([^\s)]+)\)", page.read_text()):
                link = urlsplit(href)
                if link.scheme or link.netloc:
                    continue
                with self.subTest(page=page.name, href=href):
                    target = page.parent / unquote(link.path) if link.path else page
                    self.assertTrue(target.exists(), str(target))
                    if link.fragment:
                        document = target / "README.md" if target.is_dir() else target
                        headings = re.findall(r"^#{1,6} (.+)$", document.read_text(), re.MULTILINE)
                        anchors = [re.sub(r"[^\w -]", "", h.lower()).replace(" ", "-") for h in headings]
                        self.assertIn(unquote(link.fragment), anchors)


class RecipeTests(unittest.TestCase):
    def test_recipes_are_pasteable_sections_linked_from_the_map(self):
        setup = (factory.SKILL / "references/cmd_setup.md").read_text()
        overview = (factory.SKILL.parent / "docs/README.md").read_text()
        recipes = sorted((factory.SKILL / "recipes").glob("*.md"))
        self.assertTrue(recipes)
        for path in recipes:
            with self.subTest(recipe=path.name):
                headings, blocks, block = [], [], None
                for line in path.read_text().splitlines():
                    if line.startswith("```"):
                        if block is None:
                            self.assertEqual(headings[-1], "## FACTORY.md section")
                            block = []
                        else:
                            blocks.append(block)
                            block = None
                    elif block is not None:
                        block.append(line)
                    elif line.startswith("#"):
                        headings.append(line)
                self.assertIsNone(block, "unclosed fence")
                self.assertEqual(len(blocks), 1)
                self.assertTrue(blocks[0][0].startswith("## "))
                section = blocks[0][0]
                self.assertIn(f"`{section}`", setup)
                self.assertTrue(headings[0].startswith(f"# {section[3:]}: "))
                expected = ["## Needs", "## Check", "## FACTORY.md section"]
                if path.name in ("tasks-gh.md", "tasks-todos.md"):
                    expected.append("## Ready check")
                    ready_check = path.read_text().split("## Ready check", 1)[1].split("## Tested with", 1)[0]
                    commands = [span for span in re.findall(r"`([^`]+)`", ready_check)
                                if span.startswith(("board=", "ids="))]
                    self.assertEqual(len(commands), 1)
                self.assertEqual(headings[1:], [*expected, "## Tested with"])
                self.assertIn(f"(../skill/recipes/{path.name})", overview)


class CacheNameTests(unittest.TestCase):
    def test_new_projects_use_factory_cache_with_xdg_or_home(self):
        with Env() as e:
            for xdg in (str(e.root / "cache"), ""):
                with self.subTest(xdg=xdg), patch.dict(os.environ, {**e.env, "XDG_CACHE_HOME": xdg}):
                    state = factory.state_dir(factory.Config(e.repo).root, "core0000aaaa")
                    base = pathlib.Path(xdg) if xdg else e.home / ".cache"
                    self.assertEqual(state.parent.parent, base / "factory-skill")
                    self.assertEqual((state.parent.name, state.name),
                                     (factory.team_key(factory.Config(e.repo).root), "core0000"))
                    self.assertFalse(state.exists())


class InstalledCopyTests(unittest.TestCase):
    def test_skill_runs_without_the_rest_of_the_checkout(self):
        head = (factory.SKILL / "SKILL.md").read_text().split("---\n", 2)[1]
        name = next(line.split(":", 1)[1].strip() for line in head.splitlines() if line.startswith("name:"))
        with Env(brief=None) as e:
            installed = e.root / "installed skills" / name
            shutil.copytree(factory.SKILL, installed, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            script = installed / "scripts" / SCRIPT.name

            def run(*args):
                result = subprocess.run([sys.executable, str(script), *args, "--cwd", str(e.repo)],
                                        cwd=e.repo, env=e.env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertNotIn(str(factory.SKILL), result.stdout + result.stderr)
                return result.stdout

            harnesses = run("harnesses", *factory.HARNESSES)
            self.assertRegex(harnesses, r"codex\s+available: gpt-6\.2-astra, gpt-6\.2-sol,")
            for harness in factory.HARNESSES:
                self.assertRegex(harnesses, rf"{harness}\s+available:")
            run("init")
            self.assertEqual((e.repo / factory.BRIEF).read_text(),
                             (installed / "templates" / factory.BRIEF).read_text())
            self.assertEqual((e.repo / factory.CONF).read_text(),
                             (installed / "templates" / factory.CONF).read_text())
            self.assertIn("ok", run("check"))
            prompt = run("brief", "reviewer")
            self.assertIn("You are reviewer, the reviewer", prompt)
            self.assertIn("You are read-only", prompt)
            self.assertIn(str(installed / "references/notes.md"), prompt)


@unittest.skipUnless(GIT, "git is not installed")
class GateFixtureTests(unittest.TestCase):
    def test_each_build_is_fresh_and_preserves_existing_fixtures_and_caches(self):
        with tempfile.TemporaryDirectory(prefix="gate1 test ") as directory:
            parent = pathlib.Path(directory)
            env = {**os.environ, "XDG_CACHE_HOME": str(parent / "cache"), "GIT_CONFIG_GLOBAL": os.devnull,
                   "GIT_CONFIG_NOSYSTEM": "1", "PYTHONDONTWRITEBYTECODE": "1"}
            unrelated = parent / "cache/factory-skill/factory-gate1-unrelated/sessions.jsonl"
            unrelated.parent.mkdir(parents=True)
            unrelated.write_text("unrelated session")
            fixtures, caches = [], []

            def run(*args, cwd=parent):
                return subprocess.run(args, cwd=cwd, env=env, check=True, capture_output=True, text=True)

            for _ in range(2):
                before = set(parent.glob("factory-gate1.*"))
                run("bash", str(pathlib.Path(__file__).with_name("gate1-setup.sh")), str(factory.SKILL), str(parent))
                created = set(parent.glob("factory-gate1.*")) - before
                self.assertEqual(len(created), 1)
                repo = created.pop()
                fixtures.append(repo)
                with patch.dict(os.environ, env):
                    cache = factory.state_dir(factory.Config(repo).root, "core0000").parent
                self.assertNotIn(cache, caches)
                self.assertFalse(cache.exists())
                caches.append(cache)
                self.assertEqual(run(GIT, "rev-list", "--count", "HEAD", cwd=repo).stdout.strip(), "3")
                self.assertIn("slug: a one-function", (repo / "FACTORY.md").read_text())
                todo = (repo / "TODO.md").read_text()
                self.assertEqual(todo.splitlines()[:2], ["TODO", "===="])
                self.assertEqual([line for line in todo.splitlines() if line.startswith("## ")],
                                 ["## Ready", "## In progress", "## Backlog", "## Done"])
                t1 = run(GIT, "rev-parse", "--short", "HEAD~1", cwd=repo).stdout.strip()
                self.assertNotIn(" -- ", todo)
                self.assertEqual([line for line in todo.splitlines() if line.startswith("- [")], [
                    "- [ ] (3) Command line",
                    "- [ ] (2) max_length (@lead-dev)",
                    f"- [x] (1) Slugify joins words ({t1})",
                    "- [x] (4) Strip accents (0f3a9c1)",
                ])
                assert_todo_items(self, todo)
                self.assertIn("    * verdict: changes required by @reviewer", todo)
                self.assertIn("        2. Add a test where max_length cuts right after a word.", todo)
                self.assertNotEqual(subprocess.run([GIT, "cat-file", "-e", "0f3a9c1"], cwd=repo,
                                                   env=env, capture_output=True).returncode, 0)
                self.assertEqual(set(run(GIT, "status", "--short", cwd=repo).stdout.splitlines()),
                                 {" M README.md", " M slug.py", "?? test_slug_length.py"})
                tests = run(sys.executable, "-m", "unittest", cwd=repo)
                self.assertIn("Ran 3 tests", tests.stderr)
                result = run(sys.executable, "-c",
                             'from slug import slugify; print(slugify("hello world", max_length=6))', cwd=repo)
                self.assertEqual(result.stdout.strip(), "hello-")
                cache.mkdir(parents=True)
                (cache / "sessions.jsonl").write_text("previous fixture session")
                (repo / "preserve-me").write_text("previous fixture")
            self.assertEqual(unrelated.read_text(), "unrelated session")
            for repo, cache in zip(fixtures, caches):
                self.assertEqual((repo / "preserve-me").read_text(), "previous fixture")
                self.assertEqual((cache / "sessions.jsonl").read_text(), "previous fixture session")


@unittest.skipUnless(os.environ.get("FACTORY_LIVE"), "set FACTORY_LIVE=1 (outside any sandbox) to check real harness flags")
class LiveFlags(unittest.TestCase):
    """Harness flags drift between releases. Each installed harness's --help must still name what we pass."""
    FLAGS = {
        "claude": (["--help"], ["--model", "--effort", "--append-system-prompt", "--name", "--settings", "--permission-mode",
                                '"auto"', '"bypassPermissions"', "--resume", "--disallowedTools"]),
        "codex": (["--help"], ["--model", "--config", "--cd", "--approve-for-me", "--add-dir",
                               "--dangerously-bypass-approvals-and-sandbox", "resume"]),
        "pi": (["--help"], ["--model", "--thinking", "--append-system-prompt", "--name", "--session", "--list-models"]),
        "omp": (["--help"], ["--model", "--thinking", "--append-system-prompt", "--resume", "--approval-mode",
                             "--config"]),
        "opencode": (["--help"], ["--standalone", "--session", "--auto", "models"]),
        "agy": (["--help"], ["--model", "--mode", "accept-edits", "--settings", "--conversation", "models"]),
    }

    @unittest.skipUnless(shutil.which("agy"), "agy is not installed")
    def test_agy_model_listing(self):
        self.assertTrue(factory.agy_models(), "agy models returned no tab-separated model IDs")

    def test_flags_exist(self):
        for harness, (argv, flags) in self.FLAGS.items():
            if not shutil.which(harness):
                continue
            # Claude's help can truncate when piped; a regular file preserves the full output.
            with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as output:
                p = subprocess.run([harness, *argv], stdout=output, stderr=subprocess.STDOUT, timeout=60)
                output.seek(0)
                help_text = output.read()
            self.assertEqual(p.returncode, 0, f"{harness} --help failed: {help_text}")
            for f in flags:
                self.assertIn(f, help_text, f"{harness} --help no longer mentions {f}")


if __name__ == "__main__":
    unittest.main()
