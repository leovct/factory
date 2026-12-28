#!/usr/bin/env python3
"""factory: a software team of coding agents in herdr-core (hc). You are the operator (CTO); each member runs in its
own hc terminal, on its own harness, model and thinking level, and a keeper types the team's messages.

A project has two files at its root. FACTORY.md is the brief every member reads: the project and how the team
works; it is committed and shared. factory.toml is one person's formation: the operator, the members and their
harnesses and models; it is not committed (factory.toml.sample is, as the project's suggestion). hc holds the
rest: each team terminal carries labels naming its team, kind and member. Harnesses are described in
harnesses.toml. `factory.py --help` lists the commands.
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import datetime
import errno
import fcntl
import functools
import getpass
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import queue
import re
import selectors
import shlex
import secrets
import shutil
import signal
import stat
import string
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import types
import uuid

SCRIPT = pathlib.Path(__file__).resolve()


TEAM_COMMANDS = ("up", "down", "status", "inbox", "brief", "check", "waive-reply")
TEAM_ROOT = None    # the checkout this process found its team in (Config), for the commands it prints


def factory_command(*args):
    """A Factory command an agent can run as printed: python3 and this script's absolute path, shell-quoted (#173 pi
    case 8: a bare factory.py from a keeper note was not found, and with two copies installed side by side
    it can name the other). A command that acts on a team adds --cwd and the team's checkout once this process
    knows it, so it reaches that team from any directory (@reviewer on #234). Prose keeps the name factory.py."""
    line = shlex.join(["python3", str(SCRIPT), *map(str, args)])
    if not args or args[0] not in TEAM_COMMANDS:
        return line
    if TEAM_ROOT is None:     # no checkout verified yet: a placeholder, never the caller's directory (@lead-dev)
        return line + " --cwd <team checkout>"
    return line + " " + shlex.join(["--cwd", str(TEAM_ROOT)])
SKILL = SCRIPT.parent.parent
TABLE = tomllib.loads((SKILL / "harnesses.toml").read_text())  # harness -> its data
HARNESSES = tuple(TABLE)
LEVELS = ("full", "guarded")
DEVELOPER_ROLES = {"lead-dev", "frontend-dev", "dev"}
REMOVED_ROLES = {"backend-dev": "lead-dev", "qa-backend": "qa", "qa-frontend": "qa", "product": None}    # #334
PROBE_TIMEOUT = 60
BRIEF = "FACTORY.md"              # the brief: shared and committed
CONF = "factory.toml"             # one person's formation: not committed
SAMPLE = "factory.toml.sample"    # the project's suggested formation: committed, copied to factory.toml by `init`
OPERATOR = "operator"  # the operator's @name, unless `[operator] name` in factory.toml says otherwise
HC = os.environ.get("HC_BIN", "hc")
HC_MIN = (0, 1, 20)


def script_version():
    return hashlib.sha1(SCRIPT.read_bytes()).hexdigest()[:12]


VERSION = script_version()
TICK = 1.0
UNSTARTED_GRACE = 5     # seconds after an unstarted send before the member's idle turn is checked (keeper.md §5)
LATCH_AFTER = 5
EXIT_GRACE = 30   # s a member stays gone before its exit note, so up can bring it back first (#275)
BEAT_STALE = 30
KEEPER_START = 5
SAY_WAIT = 10
LAUNCH_TIMEOUT = 60
QUIET_GRACE = 120
USAGE_WINDOWS = ("5h", "7d")   # the order of agent.usage's fields
USAGE_FINISH = 600      # s after a usage stop before Factory stops members still not idle
READY_EVERY, READY_TIMEOUT = 300, 30
MAX_TEXT = 64 * 1024
CAS_TRIES = 8


class Problem(Exception):
    """A member cannot launch: what is wrong, and how the user can fix it."""

    def __init__(self, what, fix):
        super().__init__(what)
        self.what, self.fix = what, fix


def state_access_error(state, error):
    """The write-access remedy for a Factory state error, including errors wrapped by the log or team reader."""
    state = state or getattr(error, "state", None)
    access = None
    while error is not None:
        if isinstance(error, (HcDown, HcError)):
            break                    # hc permissions concern the transport, not Factory's state
        if isinstance(error, PermissionError) or isinstance(error, OSError) and error.errno == errno.EROFS:
            access = error
        error = error.__cause__
    if state is not None and access is not None:
        return f"this command needs read and write access to Factory's state directory at {state} and its files ({access})"
    return None


def state_error(state, error):
    return state_access_error(state, error) or str(error)


# ================================================================ hc transport

class HcError(Exception):
    """An error reply from hc."""

    def __init__(self, kind, message, hint=""):
        super().__init__(f"{kind}: {message}" if kind else message)
        self.kind, self.message, self.hint = kind, message, hint


class HcDown(Exception):
    """No usable answer from hc. A sent request may already have taken effect."""

    def __init__(self, sent, detail, timeout=False):
        super().__init__(detail)
        self.sent, self.detail, self.timeout = sent, detail, timeout


class Hc:
    def __init__(self, bin: str | None = None, timeout: float | None = 30, expect_core: str | None = None):
        self.bin, self.timeout, self.expect_core = bin, timeout, expect_core
        self.version: tuple[int, ...] | None = None
        self.core: str | None = None
        self.children: set[subprocess.Popen] = set()
        self._lock = threading.Lock()
        self._closed = False

    def kill_children(self) -> None:
        with self._lock:
            self._closed = True
            for process in self.children:
                process.kill()

    def call(self, method, params=None, timeout=...) -> dict:
        timeout = self.timeout if timeout is ... else timeout
        setup_timeout = self.timeout if timeout is None else timeout
        deadline = None if setup_timeout is None else time.monotonic() + setup_timeout
        process = None
        complete = sent = False
        buffer = bytearray()
        try:
            stderr = tempfile.TemporaryFile()
        except OSError as error:
            raise HcDown(False, str(error)) from error

        def wait_for(fd, writing=False):
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise TimeoutError("timed out")
            with selectors.PollSelector() as poll:
                poll.register(fd, selectors.EVENT_WRITE if writing else selectors.EVENT_READ)
                if not poll.select(remaining):
                    raise TimeoutError("timed out")

        def write_line(ident, name, fields):
            nonlocal sent
            wire = json.dumps({"jsonrpc": "2.0", "id": ident, "method": name,
                               "params": {} if fields is None else fields}).encode() + b"\n"
            fd = process.stdin.fileno()
            offset = 0
            while offset < len(wire):
                wait_for(fd, writing=True)
                try:
                    count = os.write(fd, memoryview(wire)[offset:])
                except BlockingIOError:
                    continue
                if count <= 0:
                    raise OSError("hc connect stdin made no progress")
                if ident == 1:
                    sent = True
                offset += count

        def read_reply(ident, description):
            fd = process.stdout.fileno()
            end = buffer.find(b"\n")
            while end < 0:
                wait_for(fd)
                chunk = os.read(fd, 65536)
                if not chunk:
                    raise OSError("hc connect closed its output")
                buffer.extend(chunk)
                end = buffer.find(b"\n")
            line = bytes(buffer[:end])
            del buffer[:end + 1]
            try:
                reply = json.loads(line)
            except ValueError as error:
                raise ValueError(f"unexpected {description} reply: {error}") from error
            if (not isinstance(reply, dict) or reply.get("jsonrpc") != "2.0"
                    or type(reply.get("id")) is not int or reply["id"] != ident):
                raise ValueError(f"unexpected {description} reply: invalid JSON-RPC envelope")
            return reply

        with stderr:
            try:
                with self._lock:
                    if self._closed:
                        raise HcDown(False, "hc client closed")
                    process = subprocess.Popen([HC if self.bin is None else self.bin, "connect"],
                                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, bufsize=0)
                    self.children.add(process)
                os.set_blocking(process.stdin.fileno(), False)
                write_line(0, "hello", {"generation": 1, "framed": False})
                hello = read_reply(0, "hello")
                info = hello.get("result")
                if not isinstance(info, dict) or "error" in hello:
                    raise ValueError("unexpected hello reply: missing result")
                version, core = info.get("version"), info.get("core")
                if (type(info.get("generation")) is not int or info["generation"] != 1
                        or info.get("framed") is not False
                        or not isinstance(core, dict) or not isinstance(core.get("id"), str) or not core["id"]):
                    raise ValueError("unexpected hello reply: invalid generation, framing or core")
                numeric = re.fullmatch(r"([0-9]+(?:\.[0-9]+)+)(?:[-+].+)?", version) if isinstance(version, str) else None
                if numeric is None:
                    raise ValueError(f"unrecognised hc version: {version!r}")
                parsed_version = tuple(map(int, numeric[1].split(".")))
                if parsed_version < HC_MIN:
                    raise HcDown(False, f"hc {'.'.join(map(str, HC_MIN))} or newer is required (found {version})")
                if self.expect_core is not None and core["id"] != self.expect_core:
                    raise HcDown(False, f"this is another hc core ({core['id']}) than the team's ({self.expect_core})")
                self.version, self.core = parsed_version, core["id"]
                write_line(1, method, params)
                if timeout is None:
                    deadline = None  # Draft holds apply only after the request was written.
                reply = read_reply(1, "request")
                if "error" in reply:
                    error = reply["error"]
                    data = error.get("data", {}) if isinstance(error, dict) else None
                    if ("result" in reply or not isinstance(data, dict)
                            or type(error.get("code")) is not int or not isinstance(error.get("message"), str)
                            or not isinstance(data.get("kind", ""), str)
                            or (data.get("hint") is not None and not isinstance(data["hint"], str))):
                        raise ValueError("unexpected reply: malformed error")
                    raise HcError(data.get("kind", ""), error["message"], data.get("hint") or "")
                if not isinstance(reply.get("result"), dict):
                    raise ValueError("unexpected reply: missing result object")
                complete = True
                return reply["result"]
            except (OSError, ValueError) as error:
                if process is not None:
                    process.kill()
                    process.wait()
                size = stderr.seek(0, os.SEEK_END)
                stderr.seek(max(0, size - 2000))
                tail = stderr.read().decode(errors="replace").strip()
                detail = "hc not found" if process is None and isinstance(error, FileNotFoundError) else str(error)
                if tail:
                    detail = f"{detail}: {tail}"
                raise HcDown(sent, detail, timeout=isinstance(error, TimeoutError)) from error
            finally:
                if process is not None:
                    try:
                        try:
                            process.stdin.close()
                        except OSError:
                            pass
                        if complete:
                            try:
                                process.wait(timeout=2)
                            except subprocess.TimeoutExpired:
                                process.kill()
                        else:
                            process.kill()
                        process.wait()
                    finally:
                        process.stdout.close()
                        with self._lock:
                            self.children.remove(process)

    def list(self, team: str) -> list[dict]:
        return self.call("terminal.list", {"all": True, "labels": {"factory.team": team}})["terminals"]

    def get(self, term: str) -> dict:
        return self.call("terminal.get", {"terminal": term})

    def run(self, argv: list[str], cwd: str, env: dict, labels: dict) -> dict:
        return self.call("terminal.run", {"argv": argv, "cwd": cwd, "env": env, "labels": labels,
                                          "no_parent": True, "no_notify": True})

    def send(self, term: str, text: str, cond: str | None = None) -> dict:
        """terminal.send; cond="idle" has hc type only into an idle terminal (status_mismatch, nothing typed)."""
        params = {"terminal": term, "text": text}
        if cond:
            params["if"] = cond
        return self.call("terminal.send", params, timeout=None)

    def keys(self, term: str, keys: list[str]) -> dict:
        return self.call("terminal.keys", {"terminal": term, "keys": keys})

    def read(self, term: str) -> str:
        return self.call("terminal.read", {"terminal": term, "lines": 0})["text"]

    def label(self, term: str, labels: dict) -> dict:
        return self.call("terminal.label", {"terminal": term, "labels": labels})

    def keep_off(self, term: str) -> None:
        self.call("terminal.keep", {"terminal": term, "keep": False})

    def kill(self, term: str) -> dict:
        return self.call("terminal.kill", {"terminal": term})

    def interrupt(self, term: str, timeout: float = 5) -> dict:
        """terminal.interrupt: hc presses esc (a terminal that reports status) or ctrl+c and watches up to timeout
        seconds -> {"key", "outcome"}, outcome stopped, exited, still_working or unknown; error kind finished for
        an ended terminal. hc says stopped for an idle terminal too (0.1.20), so callers check the turn themselves.
        Only the cancel command calls it: its deadline is above the watch, the keeper's 10 s is not."""
        return self.call("terminal.interrupt", {"terminal": term, "timeout": timeout})

    def rm(self, term: str) -> None:
        self.call("terminal.rm", {"terminal": term})

    def doc_get(self) -> tuple[dict | None, int]:
        result = self.call("doc.get", {"name": "herdr-app"})
        return result["value"], result["version"]

    def doc_set(self, value: dict | None, version: int) -> int:
        return self.call("doc.set", {"name": "herdr-app", "value": value, "version": version})["version"]


class View:
    """Newest team terminal per member, plus the operator and keeper."""

    def __init__(self, records: list[dict]):
        self.operator: dict | None = None
        self.operator_lost: dict | None = None
        self.keeper: dict | None = None
        self.strays: list[dict] = []
        self._live: dict[str, dict] = {}
        self._finished: dict[str, dict] = {}
        self._shells: dict[int, int] | None = None
        for record in sorted(records, key=lambda t: t["created_ms"], reverse=True):
            labels = record["labels"]
            kind, name = labels.get("factory.kind"), labels.get("factory.member")
            if record["state"] == "live":
                if kind == "operator" and self.operator is None:
                    self.operator = record
                if kind == "operator-lost" and self.operator_lost is None:
                    self.operator_lost = record
                if kind == "keeper" and self.keeper is None:
                    self.keeper = record
                if name and kind in ("member", "operator"):
                    if name in self._live:
                        self.strays.append(record)
                    else:
                        self._live[name] = record
            elif name and kind in ("member", "operator", "operator-lost") and not labels.get("factory.down"):
                self._finished.setdefault(name, record)

    def terminal(self, name: str) -> dict | None:
        return self._live.get(name)

    @property
    def operator_reachable(self) -> bool:
        return self.operator is not None and self.operator.get("status") is not None

    def member_terminals(self) -> list[dict]:
        return [record for record in self._live.values() if record["labels"].get("factory.kind") == "member"]

    def finished(self, name: str) -> dict | None:
        return None if name in self._live else self._finished.get(name)

    def state(self, name: str) -> str:
        record = self.terminal(name)
        if record is None:
            lost = self.operator_lost
            return "gone" if self.finished(name) or (lost and lost["labels"].get("factory.member") == name) else "not started"
        if record.get("status") is None:
            return "gone" if record.get("reported") else "starting"
        return "done" if ended_with_shells(record["status"]) else record["status"]["state"]

    def shells(self, name: str) -> int:
        """Shells a Claude Code or OpenCode member left running after its turn ended (background runs); 0 otherwise.
        Read between turns only: a working turn's own foreground shell looks the same. Claude Code may report such a
        member as working with a "N shells still running" message, which also marks its turn as ended."""
        record = self.terminal(name)
        status = (record or {}).get("status") or {}
        between = status.get("state") in ("idle", "done") or ended_with_shells(status)
        if not between or harness_for_app(status.get("app")) not in SHELL_HARNESSES:
            return 0
        if self._shells is None:
            pids = {harness: set() for harness in SHELL_HARNESSES}
            for live in self._live.values():
                harness = harness_for_app(((live.get("status") or {}).get("app")))
                if harness in pids:
                    pids[harness] |= _harness_pids(live)
            self._shells = snapshot_shells(pids["claude"], pids["opencode"])
        return sum(self._shells.get(pid, 0) for pid in _harness_pids(record))


PROC = pathlib.Path("/proc")
SHELLS_RUNNING = re.compile(r"\b\d+ shells? still running\b")   # Claude Code's status once a turn ends with them


def ended_with_shells(status):
    """Claude Code reports a turn that ended with background runs as working, with SHELLS_RUNNING: the member is
    free between turns: background runs alone, such as a dev server, are no task."""
    return status.get("state") == "working" and bool(SHELLS_RUNNING.search(status.get("msg") or ""))


def turn_working(status):
    """A turn in progress: working, and not a turn that ended with background runs."""
    return status.get("state") == "working" and not ended_with_shells(status)
SNAPSHOT_SHELL = "/shell-snapshots/snapshot-"   # Claude Code runs each Bash call as `zsh -c source …/snapshot-…`
OPENCODE_SHELL = b"OPENCODE=1"   # OpenCode's shell tool sets it on each command; its own processes lack it
SHELL_HARNESSES = ("claude", "opencode")


def _harness_pids(record):
    """The terminal's own pid and its foreground pid: a member runs its harness directly, an operator under a shell."""
    return {pid for pid in (record.get("pid"), (record.get("foreground") or {}).get("pid")) if isinstance(pid, int)}


def snapshot_shells(claude, opencode=frozenset()):
    """{pid: its background shells}, from /proc. A Claude Code pid's are its direct children that are Bash shells.
    An OpenCode pid runs commands under its private server (`opencode serve --stdio`, a direct child), each with
    OPENCODE=1 in its environment. Unreadable processes count as none."""
    counts = {}
    if not claude and not opencode:
        return counts
    try:
        entries = [entry for entry in PROC.iterdir() if entry.name.isdigit()]
    except OSError:
        return counts
    children = {}
    for entry in entries:
        try:
            stat_text = (entry / "stat").read_text()
            ppid = int(stat_text[stat_text.rindex(")") + 2:].split()[1])   # comm may hold spaces and parentheses
        except (OSError, ValueError, IndexError):
            continue                     # gone since the listing, or not ours to read
        children.setdefault(ppid, []).append(entry)

    def read(entry, name):
        try:
            return (entry / name).read_bytes().split(b"\0")
        except OSError:
            return []
    for pid in claude:
        for entry in children.get(pid, ()):
            argv = read(entry, "cmdline")
            if b"-c" in argv[1:2] and any(SNAPSHOT_SHELL.encode() in arg for arg in argv[2:]):
                counts[pid] = counts.get(pid, 0) + 1
    for pid in opencode:
        for server in children.get(pid, ()):
            for entry in children.get(int(server.name), ()):
                if OPENCODE_SHELL in read(entry, "environ"):
                    counts[pid] = counts.get(pid, 0) + 1
    return counts


def shells_word(count):
    return f"{count} shell" + ("" if count == 1 else "s")


BADGE = re.compile(r" [⚙↻]\d+$")   # ⚙ is the badge older keepers wrote: still stripped


def badged(text, count):
    """A pane name with its display-only shell badge: hc's own labels never carry it."""
    base = BADGE.sub("", text)
    return f"{base} ↻{count}" if count else base


def badge_layout(doc, panes, tabs):
    """Badge each pane in panes ({terminal: (name, count, owned)}) in its title, and strip any badge from the tabs
    in tabs (tab ids): only panes carry one. An untitled pane gets name; an owned pane's title is the keeper's
    alone and goes again at 0. -> whether the doc changed."""
    changed = False
    for _, tab in _layout_tabs(doc):
        if tab["id"] in tabs and isinstance(tab.get("name"), str) and BADGE.search(tab["name"]):
            tab["name"] = BADGE.sub("", tab["name"])
            changed = True
        for block in _pane_blocks(tab["root"]):
            terminal = block["content"].get("terminal")
            if terminal not in panes:
                continue
            name, count, owned = panes[terminal]
            title = block.get("title")
            if not isinstance(title, str) or not title:
                if not count:
                    continue
                title = name
            title = badged(title, count)
            if owned and title == name:
                changed |= "title" in block
                block.pop("title", None)
            elif title != block.get("title"):
                block["title"] = title
                changed = True
    return changed


def team_view(hc: Hc, team: str) -> View:
    return View(hc.list(team))


# ================================================================ files

def find_root(cwd):
    """The directory holding the team's files, searching up from cwd; else cwd itself."""
    cwd = pathlib.Path(cwd).resolve()
    for d in (cwd, *cwd.parents):
        if any((d / name).is_file() for name in (CONF, BRIEF)):
            return d
    return cwd


def refuse_dangling_links(root):
    """Stop before a write could follow a link to a missing file."""
    for name in (BRIEF, CONF, SAMPLE):
        path = root / name
        if path.is_symlink() and not path.exists():
            raise SystemExit(f"{path} is a symbolic link to a missing file; nothing was written."
                             " Repair or remove the link.")



def cache_base():
    return pathlib.Path(os.environ.get("XDG_CACHE_HOME") or pathlib.Path.home() / ".cache")


def team_key(root):
    return f"{root.name[:24]}-{hashlib.sha1(str(root).encode()).hexdigest()[:8]}"


def state_dir(root, core):
    return pathlib.Path(_absolute(cache_base() / "factory-skill" / team_key(root) / core[:8]))


def parse_role(path):
    _, head, body = path.read_text().split("---\n", 2)
    meta = {}
    for n, line in enumerate(head.splitlines(), 2):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition(":")
        if not sep:
            raise ValueError(f"{path}:{n}: expected 'key: value', got {line!r}")
        meta[key.strip()] = value.strip()
    for key in ("description", "thinking", "readonly"):
        if key not in meta:
            raise ValueError(f"{path}: missing frontmatter key {key!r}")
    return meta, body.strip()


def repo_git(root, *args, timeout=PROBE_TIMEOUT, check=False, stdin=None):
    """Run Git in the named repository without inherited Git overrides or lazy fetching."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_NO_LAZY_FETCH"] = "1"
    return subprocess.run(["git", "-C", str(root), *args], check=check, capture_output=True,
                          timeout=timeout, env=env, input=stdin)


class Config:
    def __init__(self, cwd, require=True):
        global TEAM_ROOT
        self.root = TEAM_ROOT = find_root(cwd)
        self.brief_file, self.conf_file = self.root / BRIEF, self.root / CONF
        self.roles = {p.stem: parse_role(p) for p in sorted((SKILL / "roles").glob("*.md"))}
        missing = [f.name for f in (self.brief_file, self.conf_file) if not f.is_file()]
        if missing and require:
            refuse_dangling_links(self.root)
            # #361: with neither a formation nor a sample, init would write the stock roster, which nobody agreed to
            init = (f", or `{factory_command('init')}`, which writes what is missing and copies the project's"
                    f" {SAMPLE} to {CONF} if there is one"
                    if self.conf_file.is_file() or (self.root / SAMPLE).is_file() else "")
            raise SystemExit(f"no {' or '.join(missing)} in {self.root} or above. Run `/factory setup`{init}.")
        try:
            self.team = tomllib.loads(self.conf_file.read_text()) if self.conf_file.is_file() else {}
        except tomllib.TOMLDecodeError as e:
            raise SystemExit(f"{self.conf_file}: {e}")
        self.body = self.brief_file.read_text().strip() if self.brief_file.is_file() else ""
        self.operator = {"name": OPERATOR, **self.team.get("operator", {})}
        harness = self.operator.get("harness")
        if harness is not None and (not isinstance(harness, str) or harness not in TABLE):
            raise SystemExit(f"[operator] harness {harness!r} is not one of {', '.join(TABLE)}")
        self.members = self.team.get("members", {})
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", str(self.operator["name"])) or self.operator["name"] in self.members:
            raise SystemExit(f"{self.conf_file}: [operator] name {self.operator['name']!r} must be lowercase letters,"
                             " digits, - or _ (32 at most) and not a member's name")
        if self.operator["name"] == "factory":
            raise SystemExit(f"{self.conf_file}: [operator] name 'factory' is reserved for Factory's own notes")
        try:  # whose team this is: the first part of its worktree branches, so two people's never collide
            self.user = str(self.team.get("user") or getpass.getuser())
        except (KeyError, OSError):
            self.user = ""
        if not re.fullmatch(r"[A-Za-z0-9._-]+", self.user):
            raise SystemExit(f"{self.conf_file}: set `user` to your name for branches, e.g. user = \"peter\"")
        unknown = self.team.keys() - {"user", "permissions", "worktree_dir", "operator", "members",
                                      "quiet_grace", "ready_check", "ready_check_every", "claude_config_dir",
                                      "usage_stop"}
        if unknown:
            raise SystemExit(f"{self.conf_file}: unknown top-level key(s): {sorted(unknown)};"
                             " operator fields belong under [operator].")
        self.quiet_grace = self.team.get("quiet_grace", QUIET_GRACE)
        self.ready_every = self.team.get("ready_check_every", READY_EVERY)
        for key, value, minimum in (("quiet_grace", self.quiet_grace, 30),
                                    ("ready_check_every", self.ready_every, 60)):
            if type(value) is not int or value < minimum:
                raise SystemExit(f"{self.conf_file}: {key} must be an integer of at least {minimum} seconds")
        self.ready_check = self.team.get("ready_check")
        if self.ready_check is not None and (not isinstance(self.ready_check, str) or not self.ready_check.strip()):
            raise SystemExit(f"{self.conf_file}: ready_check must be a non-blank string")
        config_dir = self.team.get("claude_config_dir")
        if config_dir is not None and (not isinstance(config_dir, str) or not config_dir.strip()):
            raise SystemExit(f"{self.conf_file}: claude_config_dir must be a non-blank path")
        self.usage_stop = self.team.get("usage_stop")
        if self.usage_stop is not None and (type(self.usage_stop) is not int or not 1 <= self.usage_stop <= 100):
            raise SystemExit(f"{self.conf_file}: usage_stop must be a whole percentage from 1 to 100")
        for name, m in self.members.items():
            role = m.get("role", name)
            if role not in self.roles:
                gone = ""
                if role in REMOVED_ROLES:            # say what took its place (#334)
                    heir = REMOVED_ROLES[role]
                    gone = f". The {role} role was removed: " + (
                        f'use {heir}, in a table named [members.{heir}], or [members.{heir}-2] with role = "{heir}"'
                        " for a second one" if heir else "the operator writes the criteria and checks acceptance")
                raise SystemExit(f"member {name!r}: no role {role!r}; roles are {sorted(self.roles)}{gone}")
            if len(name) > 32 or not re.fullmatch(re.escape(role) + r"(-[1-9]\d*)?", name):  # names never change
                raise SystemExit(f"{self.conf_file}: member {name!r} has role {role!r}. A role's first member is named"
                                 f" @{role}; more of that role are @{role}-2, @{role}-3, ... (32 characters at most)")
            if m.get("harness") not in TABLE:
                raise SystemExit(f"{self.conf_file}: member {name!r} needs `harness`, one of: {', '.join(TABLE)}")
            if type(m.get("disabled", False)) is not bool:
                raise SystemExit(f"{self.conf_file}: member {name!r}: `disabled` must be true or false")
            context = m.get("context", [])
            if not isinstance(context, list) or not all(isinstance(c, str) and c.strip() for c in context):
                raise SystemExit(f"{self.conf_file}: member {name!r}: `context` must be a list of file paths")
            if not isinstance(m.get("settings", {}), dict):
                raise SystemExit(f"{self.conf_file}: member {name!r}: `settings` must be a table")
            if m.get("settings") and m["harness"] != "claude":
                raise SystemExit(f"{self.conf_file}: member {name!r}: `settings` is for Claude Code members only")
        # A disabled member keeps its table, its name and its saved conversation, and is not on the team (#265).
        self.disabled = {name: m for name, m in self.members.items() if m.get("disabled")}
        self.members = {name: m for name, m in self.members.items() if name not in self.disabled}


    @property
    def claude_config_dir(self):
        """The Claude Code config directory, hence the account, of the team's Claude members: None keeps the one the
        hc terminal has. A relative path is from the team root, like worktree_dir."""
        config_dir = self.team.get("claude_config_dir")
        return str((self.root / pathlib.Path(config_dir).expanduser()).resolve()) if config_dir else None

    @property
    def account(self):
        """The account the team's Claude members use, as the status-line hook labels it (agent.usage_account)."""
        return usage_account(self.claude_config_dir)

    @property
    def worktree_dir(self):
        """Where members' git worktrees live: next to the repo unless factory.toml sets `worktree_dir`."""
        return (self.root / (self.team.get("worktree_dir") or f"../{self.root.name}.worktrees")).resolve()

    @property
    def main_branch(self):
        """The branch checked out in the main checkout: what members' worktree branches are merged into."""
        try:
            p = repo_git(self.root, "rev-parse", "--abbrev-ref", "HEAD")
            branch = os.fsdecode(p.stdout.removesuffix(b"\n")) if p.returncode == 0 else ""
            return branch if branch and branch != "HEAD" else "main"
        except (OSError, subprocess.SubprocessError):
            return "main"


def plan(cfg, name, state=None):
    """A member's settings from factory.toml, before availability checks. state: the team's state directory, when
    known; without it the paths are None and previews show placeholders."""
    m = cfg.members.get(name) or cfg.disabled[name]     # a disabled member's settings still reserve its worktree
    role = m.get("role", name)
    meta, _ = cfg.roles[role]
    permissions = m.get("permissions") or cfg.team.get("permissions") or "full"
    if permissions not in LEVELS:
        raise SystemExit(f"@{name}: permissions {permissions!r} must be one of {', '.join(LEVELS)}")
    worktree = m.get("worktree")
    branch = (f"{cfg.user}/{name}" if worktree is True else worktree) or None
    reusable = worktree is True and (role in DEVELOPER_ROLES or role == "architect")
    where = cfg.worktree_dir / re.sub(r"[^A-Za-z0-9._-]+", "-", branch) if branch else cfg.root
    model, thinking = m.get("model"), str(m.get("thinking") or meta["thinking"])
    if m["harness"] == "agy":
        model, thinking = agy_choice(m)
    return {"name": name, "role": role, "harness": m["harness"], "model": model, "thinking": thinking,
            "readonly": meta["readonly"] == "true", "on_start": meta.get("on_start", ""),
            "notes": m.get("notes", ""), "permissions": permissions,
            "args": [str(a) for a in m.get("args", [])], "branch": branch, "reusable": reusable, "dir": str(where),
            "context": [str(cfg.root / pathlib.Path(c).expanduser()) for c in m.get("context", [])],
            "settings": m.get("settings", {}),
            "claude_config_dir": cfg.claude_config_dir if m["harness"] == "claude" else None,
            "state_dir": state, "message_dir": pathlib.Path(state) / "messages" / name if state else None,
            "instructions": pathlib.Path(state) / f"{name}.md" if state else None}


# ================================================================ availability checks

def run_probe(argv, env=None, hide=()):
    """argv's output, with env added to this process's environment and the names in hide left out."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=PROBE_TIMEOUT,
                           env={k: v for k, v in {**os.environ, **(env or {})}.items() if k not in hide})
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Problem(f"`{' '.join(argv[:3])}` failed: {e}",
                      "Run factory.py outside any sandbox, or check that the harness starts on its own.")
    if p.returncode != 0:
        err = [l.strip() for l in (p.stderr.strip() or p.stdout.strip()).splitlines() if l.strip()]
        named = [l for l in err if re.match(r"(error|\w*Error)\b", l, re.I)]  # skip stack frames
        tail = (named or err or [f"exit {p.returncode}"])[0][:300]
        raise Problem(f"`{' '.join(argv[:3])}` failed: {tail}",
                      "If a sandbox blocks it (read-only file system), run factory.py outside the sandbox.")
    return p.stdout


def listed_models(output):
    """provider/model ids from a harness's model listing: pi prints a `provider model ...` table, omp a box
    table under a `provider (N)` heading, opencode one provider/model per line."""
    out, style, provider = [], None, None
    for line in output.splitlines():
        toks = line.split()
        if not toks:
            continue
        heading = re.fullmatch(r"(\S+) \(\d+\)", line.strip())
        if heading:
            style, provider = "omp", heading.group(1)
        elif toks[0].lower() == "provider" and len(toks) > 1 and toks[1].lower() == "model":
            style = "pi"
        elif style == "pi" and len(toks) >= 2:
            out.append(f"{toks[0]}/{toks[1]}")
        elif style == "omp":
            if toks[0] == "│" and len(toks) > 1 and toks[1] != "model":
                out.append(f"{provider}/{toks[1]}")
        elif style is None:
            out += [t.strip(",") for t in toks if "/" in t]
    return out


def resolve_listed(model, listed, harness):
    """Exact provider/model from a harness's listing; Problem if missing or ambiguous."""
    base = model.split("#")[0]
    if base in listed:
        return base
    hits = sorted({x for x in listed if x.endswith("/" + base)})
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        raise Problem(f"{harness} serves {base} from several providers: {', '.join(hits)}",
                      "Write the model as provider/model in the team brief to pick one.")
    fix = {
        "pi": "Configure a provider that serves it in pi: an OpenRouter key (`pi auth --help`), or run it"
              " locally (vLLM, Ollama, llama.cpp) and add it to ~/.pi/agent/models.json (pi docs/models.md).",
        "omp": "Configure a provider that serves it in omp: an OpenRouter key, or a local server in"
               " ~/.omp/agent/models.yml.",
        "opencode": "Connect a provider that serves it in OpenCode (`/connect` in the TUI, or providers in opencode.json).",
    }.get(harness, "")
    raise Problem(f"{harness} has no model {base} configured",
                  fix + f" `{factory_command('harnesses')}` lists what it can use.")




# ================================================================ message log (v2; spec §8.5-8.7, message_log.md)

LOG_KINDS = ("say", "brief", "note")
OUTCOMES = ("sending", "delivered", "queued", "unconfirmed", "dropped")
FINAL = ("delivered", "unconfirmed", "dropped")
QUEUE_REASONS = ("waiting", "blocked", "not ready", "gone", "busy", "held")   # busy: a between-turns recipient is
# working; held: a cancel was requested and the operator has not released it (#244)
MOVES = {"sending": ("queued",), "delivered": ("sending",), "unconfirmed": ("sending",),
         "queued": ("queued", "sending"), "dropped": ("queued", "sending")}   # new outcome: allowed from these
UTC = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
STORED_WARNING = ("stored and will be delivered, but the disk reported an error: it may not survive a power loss."
                  " Do not resend.")
UNKNOWN = "storage outcome unknown; do not resend; check inbox after repair"


def private_open(path, flags, fix_mode=True, dir_fd=None):
    """Open a regular file without following a symbolic link; writers make it 0600."""
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"not a regular file: {path}")
        if fix_mode:
            os.fchmod(fd, 0o600)
        return fd
    except BaseException:
        os.close(fd)
        raise


def utc_now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class LogDamage(Exception):
    def __init__(self, path, line, reason):
        where = f", line {line}" if line else ""
        super().__init__(f"message log needs repair: {path}{where}: {reason}. Nothing was written."
                         f" Repair or move the file, then run {factory_command('up')}.")
        self.path, self.line, self.reason = path, line, reason


class NotStored(Exception):
    """The message or outcome was not stored. partial: an incomplete line may remain, which readers report."""

    def __init__(self, partial, detail):
        super().__init__(detail)
        self.partial, self.detail = partial, detail


class _Unreadable(Exception):
    """The tail could not be read back after a failed append (internal)."""

    def __init__(self, error):
        super().__init__(str(error))
        self.error = error


def _utc(value):
    """Whether value is a real UTC time written as 2026-11-26T17:00:00Z."""
    if not (isinstance(value, str) and UTC.fullmatch(value)):
        return False
    try:
        datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return True


REVIEW_OID = re.compile(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?")


def _review_problem(branch, commit):
    if branch is None or commit is None:
        return "--review-branch and --review-commit must be given together"
    if not isinstance(branch, str) or not branch or not branch.isprintable() or branch.startswith(("-", "refs/")):
        return "--review-branch needs a short local branch name"
    if not isinstance(commit, str) or not REVIEW_OID.fullmatch(commit):
        return "--review-commit needs a full commit ID (40 or 64 hexadecimal digits)"
    return None


def _id_list(value):
    """Check types before hashing so malformed, unhashable IDs are refused."""
    return (isinstance(value, list) and bool(value)
            and all(type(ident) is int and ident > 0 for ident in value)
            and len(set(value)) == len(value))


def _distinct(numbers):
    if isinstance(numbers, (list, tuple)) and all(type(ident) is int for ident in numbers):
        return list(dict.fromkeys(numbers))
    return numbers


def _record_problem(rec):
    """Why a decoded line is not a valid record on its own, or None. Unknown extra keys are allowed."""
    if not isinstance(rec, dict):
        return "expected a JSON object"
    kind = rec.get("t")
    if kind not in ("msg", "ok", "out"):
        return "expected t of msg, ok or out"
    ident = rec.get("id")
    if type(ident) is not int or ident < 1:
        return "expected a positive integer id"
    if kind == "msg":
        to = rec.get("to")
        if not _utc(rec.get("at")):
            return "expected a UTC at"
        if not (isinstance(rec.get("from"), str) and rec["from"]):
            return "expected a sender"
        if not (isinstance(to, list) and to and all(isinstance(n, str) and n for n in to)
                and len(set(to)) == len(to) and rec["from"] not in to):
            return "expected distinct recipients other than the sender"
        if rec.get("kind") not in LOG_KINDS:
            return "expected kind say, brief or note"
        if not isinstance(rec.get("text"), str):
            return "expected text"
        if "file" in rec and not (isinstance(rec["file"], str) and os.path.isabs(rec["file"])):
            return "expected an absolute file path"
        if "meta" in rec and not isinstance(rec["meta"], dict):
            return "expected meta to be an object"
        if "replaces" in rec and not _id_list(rec["replaces"]):
            return "expected replaces to be distinct positive message ids"
        if rec.keys() & {"needs_reply", "no_wake", "reply_to"} and rec["kind"] != "say":
            return "only say messages can carry reply or update flags"
        for flag in ("needs_reply", "no_wake"):
            if flag in rec and rec[flag] is not True:
                return f"expected {flag} to be true"
        if "reply_to" in rec and not _id_list(rec["reply_to"]):
            return "expected reply_to to list distinct positive message IDs"
        if rec.get("no_wake") and rec.keys() & {"needs_reply", "reply_to", "replaces"}:
            return "a deferred update cannot request a reply, link an answer or replace a message"
        if rec.keys() & {"review_branch", "review_commit"}:
            if rec["kind"] != "say" or rec.get("no_wake"):
                return "only ordinary say messages can carry a review branch and commit"
            return _review_problem(rec.get("review_branch"), rec.get("review_commit"))
    elif kind == "out":
        o, why = rec.get("o"), rec.get("why")
        if not (isinstance(rec.get("to"), str) and rec["to"]):
            return "expected a recipient"
        if o not in OUTCOMES:
            return "expected a known outcome"
        if not _utc(rec.get("at")):
            return "expected a UTC at"
        if "why" in rec and not isinstance(why, str):
            return "expected why to be a string"
        if o == "queued" and why not in QUEUE_REASONS:
            return "expected a queue reason"
        if o in ("unconfirmed", "dropped") and not (isinstance(why, str) and why.strip()):
            return f"expected a reason for {o}"
        if "term" in rec and not (isinstance(rec["term"], str) and rec["term"]):
            return "expected term to be a terminal ID"
        if "started" in rec and rec["started"] is not None and type(rec["started"]) is not bool:
            return "expected started to be true, false or null"
        if "turn" in rec and type(rec["turn"]) is not int:
            return "expected turn to be an integer"
        if o in ("sending", "delivered") and "term" not in rec:
            return f"expected the terminal ID of {o}"
        if o == "delivered" and not ("started" in rec and "turn" in rec):
            return "expected started and turn on delivered"
        if "missed" in rec and not (o == "delivered" and _id_list(rec["missed"])):
            return "expected missed to name distinct positive message IDs on a delivered outcome"
    return None


def _parse(data, first_line):
    """Records from whole lines of bytes; LogDamage with the 1-based line number on anything else."""
    if not data:
        return []
    if not data.endswith(b"\n"):
        raise _LineDamage(first_line + data.count(b"\n"), "incomplete line")
    records = []
    for n, raw in enumerate(data[:-1].split(b"\n"), first_line):
        if not raw:
            raise _LineDamage(n, "blank line")
        try:
            rec = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
        except (UnicodeError, ValueError) as error:
            raise _LineDamage(n, f"not JSON: {error}") from error
        problem = _record_problem(rec)
        if problem:
            raise _LineDamage(n, problem)
        records.append(rec)
    return records


def _checkpoint_digest(check):
    """A digest of log.check's fields, so an accidental edit of one of them is a miss, not a wrong id."""
    fields = ":".join(str(check[k]) for k in ("ino", "size", "mtime_ns", "last", "lineage"))
    return hashlib.sha256(fields.encode()).hexdigest()


def _reject_constant(name):
    raise ValueError(f"{name} is not standard JSON")


def _absolute(path):
    """Absolute and lexically normalized, with one leading slash ("//x" is "/x" here); nothing is resolved."""
    path = os.path.abspath(os.fspath(path))
    return "/" + path.lstrip("/") if path.startswith("//") else path


class _LineDamage(Exception):
    def __init__(self, line, reason):
        super().__init__(reason)
        self.line, self.reason = line, reason


def _reply_link_problem(prior, ident, sender, recipients):
    if prior is None or prior["kind"] != "say":
        return f"message #{ident} is not a committed say"
    if sender not in prior["to"]:
        return f"message #{ident} was not addressed to you"
    if prior["from"] not in recipients:
        return f"include {prior['from']} to reply to message #{ident}"
    return None


def is_update(msg, name, operator, box):
    return name == operator and msg.get("no_wake", False) and (msg["id"], name) not in box.converted


class Box:
    """In-memory index of the committed log, replayed from Log.read."""

    def __init__(self, path):
        self.path = path
        self._reset()

    def _reset(self):
        self.offset = 0
        self.line = 0                       # lines applied so far (full boxes only)
        self.msgs: dict[int, dict] = {}     # committed messages; text dropped once every recipient is final
        self.outcomes: dict[tuple[int, str], dict] = {}
        self.converted: set[tuple[int, str]] = set()
        self.replies: dict[tuple[int, str], int] = {}  # (request ID, responder) -> latest committed linked answer
        self.answer_requests: dict[int, set[int]] = {}  # answer ID -> requests it answers, including corrections
        self.uncommitted = 0
        self.highest = 0                    # highest msg id seen, committed or not
        self._open = None                   # the msg record just read, waiting for its ok
        self._only = None                   # for_message: the one id this partial view follows
        self._lineage = None                # the checkpoint lineage this box's view was proven in, by Log.out
        self._damage = None                 # set when an apply failed: the box is unusable until rebuilt
        self.deliveries = 0                 # delivered outcomes of messages that are not notes (a full box only)
        self.replaced: dict[tuple[int, str], int] = {}   # (id, recipient) -> the newest message replacing that copy

    @classmethod
    def for_message(cls, path, ident, recipients, offset):
        """A partial, outcome-only view of one committed message, from the offset add returned."""
        box = cls(path)
        box.offset, box.line, box._only = offset, None, ident
        box.msgs[ident] = {"t": "msg", "id": ident, "to": list(recipients)}
        return box

    def _damage_at(self, index, reason):
        line = None if self.line is None else self.line + index + 1
        where = "" if line else f" (after byte {self.offset})"
        return LogDamage(self.path, line, reason + where)

    def _usable(self):
        if self._damage is not None:
            raise self._damage

    def apply(self, records):
        self._usable()
        for index, rec in enumerate(records):
            problem = self._apply(rec)
            if problem:
                self._damage = self._damage_at(index, problem)   # never leave a half-applied box usable
                raise self._damage
        if self.line is not None:
            self.line += len(records)

    def _apply(self, rec):
        kind, ident = rec["t"], rec["id"]
        if self._only is not None:
            if kind == "out" and ident == self._only:
                return self._outcome(rec)
            return None
        opened, self._open = self._open, None
        if kind == "msg":
            if ident <= self.highest:
                return f"message id {ident} is not above {self.highest}"
            self.highest = ident
            self.uncommitted += 1
            self._open = rec
            return None
        if kind == "ok":
            if opened is None or opened["id"] != ident:
                return f"commit record for {ident} does not follow its message"
            self.uncommitted -= 1
            msg = self.msgs[ident] = dict(opened)
            requests = set()
            for old in msg.get("replaces", ()):
                target = self.msgs.get(old)   # not an earlier committed message: ignored, never damage
                if target is not None and old < ident and target.get("kind") == "say":
                    for r in target["to"]:
                        if r in msg["to"]:
                            self.replaced[(old, r)] = ident
                    if target["from"] == msg["from"]:
                        requests.update(q for q in self.answer_requests.get(old, ())
                                        if self.msgs[q]["from"] in msg["to"])
            for earlier in msg.get("reply_to", ()):
                prior = self.msgs.get(earlier) if earlier < ident else None
                if prior and prior.get("needs_reply") and not _reply_link_problem(
                        prior, earlier, msg["from"], msg["to"]):
                    requests.add(earlier)
            if requests:
                self.answer_requests[ident] = requests
                for earlier in requests:
                    self.replies[earlier, msg["from"]] = ident
            return None
        if ident not in self.msgs:
            return f"outcome for unknown message {ident}"
        return self._outcome(rec)

    def _outcome(self, rec):
        ident, to = rec["id"], rec["to"]
        msg = self.msgs[ident]
        if to not in msg["to"]:
            return f"outcome for a non-recipient @{to} of message {ident}"
        current = self.outcome(ident, to)
        new = rec["o"]
        if current["o"] in FINAL:
            return f"outcome {new} after the final {current['o']} for @{to} of message {ident}"
        if new == "queued" and current["o"] == "queued" and current.get("why") == rec.get("why"):
            return None   # a redundant queued record with the same reason is harmless
        if current["o"] not in MOVES[new]:
            return f"illegal outcome {current['o']} -> {new} for @{to} of message {ident}"
        self.outcomes[(ident, to)] = dict(rec)
        self.converted.update((missed, to) for missed in rec.get("missed", ()))
        if new == "delivered" and self._only is None and msg.get("kind") != "note":
            self.deliveries += 1            # quiet's activity count (keeper.md §6): the same on every replay
        if "text" in msg and all(self.outcome(ident, r)["o"] in FINAL for r in msg["to"]):
            msg.pop("text")
        return None

    def outcome(self, ident, to):
        self._usable()
        rec = self.outcomes.get((ident, to))
        return dict(rec) if rec else {"o": "queued", "why": "waiting"}

    def pending(self, to=None):
        self._usable()
        return [(msg, r) for ident, msg in sorted(self.msgs.items()) for r in msg["to"]
                if (to is None or r == to) and self.outcome(ident, r)["o"] not in FINAL]

    def waking_pending(self, operator):
        return any(not is_update(msg, operator, operator, self) for msg, _ in self.pending(operator))

    def replaced_by(self, ident, to):
        """The newest committed message that replaces this copy, or None (#243)."""
        self._usable()
        return self.replaced.get((ident, to))

    def sending_terms(self):
        self._usable()
        return {rec["term"] for rec in self.outcomes.values() if rec["o"] == "sending"}

    # derived facts (message_log.md "Derived facts")

    def last_to(self, name, sender=None, *, waking_say=False):
        """The newest committed message delivered to name (from sender, when given)."""
        self._usable()
        for ident in sorted(self.msgs, reverse=True):
            msg = self.msgs[ident]
            if (name in msg["to"] and (sender is None or msg.get("from") == sender)
                    and (not waking_say or msg["kind"] == "say")
                    and self.outcome(ident, name)["o"] == "delivered"):
                return msg
        return None

    def last_from(self, name):
        """The newest committed message sent by name."""
        self._usable()
        for ident in sorted(self.msgs, reverse=True):
            if self.msgs[ident].get("from") == name:
                return self.msgs[ident]
        return None

    def briefed(self):
        """Terminal IDs that a brief was delivered to: a member terminal is ready when it is in this set."""
        self._usable()
        return {rec["term"] for (ident, _), rec in self.outcomes.items()
                if rec["o"] == "delivered" and "term" in rec and self.msgs[ident].get("kind") == "brief"}

    def last_note(self, term):
        """The meta of the newest committed member note about that terminal."""
        self._usable()
        for ident in sorted(self.msgs, reverse=True):
            msg = self.msgs[ident]
            meta = msg.get("meta") or {}
            if msg.get("kind") == "note" and (meta.get("term") == term or term in meta.get("terms", ())):
                return meta
        return None

    def _note(self, what):
        self._usable()
        for ident in sorted(self.msgs, reverse=True):
            msg = self.msgs[ident]
            if (msg.get("kind") == "note" and (msg.get("meta") or {}).get("what") == what
                    and all(self.outcome(ident, r)["o"] != "dropped" for r in msg["to"])):
                return msg
        return None

    def quiet_note(self):
        """The newest quiet note that was not dropped."""
        return self._note("quiet")

    def ready_note(self):
        """The newest ready-work note that was not dropped."""
        return self._note("ready")


class Log:
    """The team's append-only message log in <state>/log.jsonl.

    Every operation holds a no-follow descriptor of the state directory and opens its files relative to it,
    so no component (the directory, lock, log, checkpoint) is ever followed through a symbolic link."""

    LOG, CHECK = "log.jsonl", "log.check"

    def __init__(self, state, base=None):
        """state: the team's state directory. base: the owner's cache base above it, which may be a symbolic link;
        every component from base down to state is Factory's and is never followed through a link. Without base
        only the state directory itself is."""
        self.state = pathlib.Path(_absolute(state))   # lexical: a symbolic link in the cache base is kept
        self._base = _absolute(base) if base is not None else str(self.state.parent)
        relative = os.path.relpath(self.state, self._base)
        if relative == "." or relative.startswith("..") or os.path.isabs(relative):
            raise ValueError(f"{self.state} is not below {self._base}")
        self._parts = relative.split(os.sep)
        self.path = self.state / self.LOG
        self.check_path = self.state / self.CHECK
        self._local = threading.local()     # the open state directory and lineage belong to one operation

    @property
    def _dir(self):
        return getattr(self._local, "dir", None)

    @_dir.setter
    def _dir(self, fd):
        self._local.dir = fd

    # ---------------------------------------------------------------- locking and reading

    def _open(self, name, flags, fix_mode=True):
        return private_open(name, flags, fix_mode, dir_fd=self._dir)

    def _lexists(self, name):
        try:
            os.stat(name, dir_fd=self._dir, follow_symlinks=False)
            return True
        except FileNotFoundError:
            return False

    def open_dir(self, create):
        """A no-follow descriptor of the state directory, or None for a reader when it does not exist. The cache
        base may be the owner's symbolic link; every component below it is opened (or created) one at a time
        relative to its parent's descriptor, never through a symbolic link."""
        base, parts = self._base, self._parts
        if create:
            pathlib.Path(base).mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
        except FileNotFoundError:
            if create:
                raise
            return None
        path = base
        try:
            for part in parts:
                path = os.path.join(path, part)
                try:
                    child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                except FileNotFoundError:
                    if not create:
                        os.close(fd)
                        return None
                    try:
                        os.mkdir(part, 0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                    child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
        except OSError as error:
            os.close(fd)
            raise OSError(f"cannot open {path} (a symbolic link or not a directory?): {error}") from error
        if create and stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
            os.fchmod(fd, 0o700)
        return fd

    def _in_place(self):
        """Whether the state path still names the directory this operation holds."""
        try:
            named = os.stat(self.state, follow_symlinks=False)
        except OSError:
            return False
        held = os.fstat(self._dir)
        return (named.st_dev, named.st_ino) == (held.st_dev, held.st_ino)

    def _check_moved(self, what):
        """After an append: if the state directory was moved or replaced meanwhile, the record is in the moved one."""
        if not self._in_place():
            raise OSError(f"the state directory {self.state} was moved during the write; {what} is in the moved"
                          " directory, check before resending")

    @contextlib.contextmanager
    def locked(self, exclusive):
        """The team lock is the state directory itself, flocked through the same no-follow descriptor every operation
        uses, so no two writers can append to one log under different locks. A writer then checks that the state path
        still names that directory: one moved or replaced meanwhile is damage, with nothing written. Writers create
        the private directory; readers create nothing.

        Do only descriptor-relative file operations here. Public Log methods and the team metadata helpers
        take their own lock, so calling them inside this context would wait on the lock already held."""
        directory = self.open_dir(create=exclusive)
        if directory is None:
            yield None
            return
        self._dir = directory
        try:
            try:
                fcntl.flock(directory, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            except OSError as error:
                if not exclusive:
                    raise
                raise OSError(error.errno, f"cannot lock the state directory {self.state}: {error.strerror}."
                                           " If it is on a filesystem that cannot lock a directory (NFS, for"
                                           " one), set XDG_CACHE_HOME to a local path.") from error
            if exclusive and not self._in_place():
                raise LogDamage(self.path, None, "the state directory was moved or replaced while opening it")
            yield directory
        finally:
            self._dir = None
            os.close(directory)

    def _snapshot(self, offset):
        """(records, end, box) from offset, with the lock held. At offset 0 the records are also replayed into a
        full box, to check references and transitions before anything is returned; otherwise box is None."""
        try:
            fd = self._open(self.LOG, os.O_RDONLY, fix_mode=False)
        except FileNotFoundError:
            if offset:
                raise LogDamage(self.path, None, f"the log was removed (reader was at byte {offset})")
            if self._lexists(self.CHECK):
                raise LogDamage(self.path, None, "log.jsonl is missing but log.check remains")
            return [], 0, Box(self.path)
        with os.fdopen(fd, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            if offset > size:
                raise LogDamage(self.path, None, f"the log was truncated (reader was at byte {offset}, size {size})")
            if offset:
                f.seek(offset - 1)
                if f.read(1) != b"\n":
                    raise LogDamage(self.path, None, f"byte {offset} is not at the start of a line")
            data = f.read()
            try:
                records = _parse(data, 1)
            except _LineDamage as damage:
                line = damage.line
                if offset:
                    f.seek(0)
                    line += f.read(offset).count(b"\n")
                raise LogDamage(self.path, line, damage.reason) from None
        end = offset + len(data)
        box = None
        if offset == 0:
            box = Box(self.path)
            box.apply(records)              # references and transitions, before anything is returned
            box.offset = end
        return records, end, box

    def read_box(self):
        """(records, box): one full, validated read and the box it built. Raises LogDamage."""
        with self.locked(exclusive=False) as fd:
            if fd is None:
                return [], Box(self.path)
            records, _, box = self._snapshot(0)
            return records, box

    def read(self, offset=0):
        """(records, end) from byte offset; offset 0 validates the whole log. Raises LogDamage."""
        if type(offset) is not int or offset < 0:
            raise ValueError(f"offset must be a non-negative integer, not {offset!r}")
        with self.locked(exclusive=False) as fd:
            if fd is None:
                if offset:
                    raise LogDamage(self.path, None, f"the log was removed (reader was at byte {offset})")
                return [], 0
            return self._snapshot(offset)[:2]

    def refresh(self, box):
        """Bring a full box up to the validated log, reading just the tail when its lineage still matches."""
        if box._only is not None:
            raise ValueError("a partial box cannot validate the log")
        with self.locked(exclusive=False) as fd:
            if fd is None:
                box._reset()
            else:
                self._refresh(box)

    # ---------------------------------------------------------------- the checkpoint

    def _stat(self):
        try:
            info = os.stat(self.LOG, dir_fd=self._dir, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"not a regular file: {self.path}")
        return info

    def _checkpoint(self, info):
        """log.check when it proves this exact file was validated ({"last", "lineage"}), else None.
        An unsafe log.check raises."""
        try:
            fd = self._open(self.CHECK, os.O_RDONLY, fix_mode=False)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as f:
            raw = f.read()
        if info is None:
            raise LogDamage(self.path, None, "log.jsonl is missing but log.check remains")
        try:
            check = json.loads(raw)
        except ValueError:
            return None
        fields = ("ino", "size", "mtime_ns", "last")
        if not (isinstance(check, dict) and all(type(check.get(k)) is int and check[k] >= 0 for k in fields)
                and isinstance(check.get("lineage"), str) and re.fullmatch(r"[0-9a-f]{16}", check["lineage"])
                and isinstance(check.get("digest"), str) and check["digest"] == _checkpoint_digest(check)):
            return None       # unparsable, or edited by hand: one full validation instead
        if (check["ino"], check["size"], check["mtime_ns"]) != (info.st_ino, info.st_size, info.st_mtime_ns):
            return None
        return check

    def _write_checkpoint(self, last):
        """Publish a fresh proof of validation; a failure only costs the next writer one full read.
        lineage names an unbroken run of appends by writers since the last full validation."""
        name, created = f"{self.CHECK}.{secrets.token_hex(8)}.tmp", False
        try:
            info = self._stat()
            if info is None:
                return
            check = {"ino": info.st_ino, "size": info.st_size, "mtime_ns": info.st_mtime_ns,
                     "last": last, "lineage": self._local.lineage}
            data = json.dumps({**check, "digest": _checkpoint_digest(check)}).encode()
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self._dir)
            created = True
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(name, self.CHECK, src_dir_fd=self._dir, dst_dir_fd=self._dir)
            return
        except OSError:
            pass
        if created:
            try:
                os.unlink(name, dir_fd=self._dir)
            except OSError:
                pass

    def _full_box(self):
        return self._snapshot(0)[2]

    def _prove(self, info):
        """The checkpoint if it proves the file, else None; records the lineage the next append continues."""
        check = self._checkpoint(info)
        self._local.lineage = check["lineage"] if check else secrets.token_hex(8)
        return check

    def _prefix(self):
        """The highest message id, after proving everything already in the log is valid (lock held)."""
        info = self._stat()
        check = self._prove(info)
        if check is not None:
            return check["last"]
        if info is None:
            return 0
        return self._full_box().highest

    # ---------------------------------------------------------------- appending

    def _append(self, line):
        """Append one record: ("synced" or "visible", end offset); "visible" when it is whole but its sync failed.
        Raises NotStored, or _Unreadable when the tail cannot be read back."""
        try:
            fd = self._open(self.LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
        except OSError as error:
            raise NotStored(False, f"cannot open {self.path}: {error}") from error
        try:
            before = os.fstat(fd).st_size
            try:
                view, offset = memoryview(line), 0
                while offset < len(line):
                    count = os.write(fd, view[offset:])
                    if count <= 0:
                        raise OSError("write made no progress")
                    offset += count
                os.fsync(fd)
                self._sync_directory()
                return "synced", before + len(line)
            except OSError as error:
                failure = error
                try:
                    os.ftruncate(fd, before)
                    os.fsync(fd)
                except OSError:
                    pass
        finally:
            os.close(fd)
        try:
            rfd = self._open(self.LOG, os.O_RDONLY, fix_mode=False)
            with os.fdopen(rfd, "rb") as f:
                f.seek(before)
                tail = f.read()
        except OSError as error:
            raise _Unreadable(error) from failure
        if not tail:
            raise NotStored(False, f"the disk reported an error ({failure}); nothing was stored") from failure
        if tail == line:
            return "visible", before + len(line)
        raise NotStored(True, f"the disk reported an error ({failure}); an incomplete entry may remain") from failure

    def _sync_directory(self):
        os.fsync(self._dir)

    def _sync_ancestors(self):
        """Before the log is first created: make the state directory's entry, and each parent's up to the
        filesystem's root, durable, whoever created them (a creator may have died right after mkdir)."""
        device = os.fstat(self._dir).st_dev
        path = self.state
        while path.parent != path:
            parent = path.parent
            fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                if os.fstat(fd).st_dev != device:
                    return            # another filesystem: the entry we depend on is in the directory below
                os.fsync(fd)
            finally:
                os.close(fd)
            path = parent

    def _first_log(self):
        """Called before an append when there is no log yet: sync the directory chain, or store nothing."""
        if self._stat() is None:
            try:
                self._sync_ancestors()
            except OSError as error:
                raise NotStored(False, f"cannot make {self.state} durable: {error}") from error

    @staticmethod
    def _line(rec):
        return (json.dumps(rec, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")

    def add(self, sender, to, text, kind="say", file=None, meta=None, replaces=None, guard=None, *,
            needs_reply=False, no_wake=False, reply_to=None, review_branch=None, review_commit=None):
        """Store one message: (id, end offset, warning or None). Raises ValueError, LogDamage, NotStored, OSError.
        replaces: the message ids this one replaces, stored once each. guard: (box, check); under the lock, before
        anything is written, box is refreshed and check(box) returns a problem (ValueError, nothing stored) or None."""
        recipients = list(to) if isinstance(to, (list, tuple)) else to
        rec = {"t": "msg", "id": 1, "at": utc_now(), "from": sender, "to": recipients, "kind": kind, "text": text}
        if file is not None:
            rec["file"] = file
        if meta is not None:
            rec["meta"] = meta
        if replaces is not None:
            rec["replaces"] = _distinct(replaces)
        if needs_reply is not False:
            rec["needs_reply"] = needs_reply
        if no_wake is not False:
            rec["no_wake"] = no_wake
        if reply_to is not None:
            rec["reply_to"] = _distinct(reply_to)
        if review_branch is not None or review_commit is not None:
            rec["review_branch"] = review_branch
            rec["review_commit"] = review_commit.lower() if isinstance(review_commit, str) else review_commit
        problem = _record_problem(rec)
        if problem:
            raise ValueError(problem)
        try:
            self._line(rec)   # serializable (no NaN, no foreign objects in meta) before anything is touched
        except (TypeError, ValueError) as error:
            raise ValueError(f"message is not JSON-serializable: {error}") from error
        with self.locked(exclusive=True):
            if guard is not None:
                box, check = guard
                self._refresh(box)
                problem = check(box)
                if problem:
                    raise ValueError(problem)
            ident = self._prefix() + 1
            self._first_log()
            rec["id"] = ident
            try:
                if self._append(self._line(rec))[0] == "visible":
                    raise NotStored(False, "the disk reported an error; the entry was left uncommitted")
            except _Unreadable as unreadable:
                raise NotStored(True, f"the disk reported an error and {self.path} could not be read back;"
                                      f" message {ident} was not committed") from unreadable.error
            try:
                status, end = self._append(self._line({"t": "ok", "id": ident}))
            except _Unreadable as unreadable:
                raise OSError(f"message {ident} in {self.path}: {UNKNOWN}") from unreadable.error
            self._check_moved(f"message {ident}")
            self._write_checkpoint(ident)
            return ident, end, None if status == "synced" else STORED_WARNING

    OUT_FIELDS = {"sending": {"term"}, "delivered": {"term", "started", "turn", "missed"}, "queued": {"why"},
                  "unconfirmed": {"why", "term"}, "dropped": {"why", "term"}}

    def _refresh(self, box):
        """Bring box up to the current, validated file (lock held). Only a box whose view belongs to the
        checkpoint's lineage (nothing but writers' appends since) refreshes its tail; any other is rebuilt."""
        if box._only is not None:
            raise ValueError("a partial box cannot authorize a write")   # before anything could widen it
        info = self._stat()
        check = self._prove(info)
        if box._damage is None and check is not None and box._lineage == check["lineage"] \
                and box.offset <= info.st_size:
            records, end, _ = self._snapshot(box.offset)
            box.apply(records)
            box.offset = end
            return
        records, end, _ = self._snapshot(0)
        box._reset()
        box.apply(records)
        box.offset, box._lineage = end, self._local.lineage   # the caller's own object, rebuilt in place

    def _check_out(self, box, ident, to, o, extra):
        if box._only is not None:
            raise ValueError("a partial box cannot authorize a write")
        if o not in OUTCOMES:
            raise ValueError(f"unknown outcome {o!r}")
        unexpected = set(extra) - self.OUT_FIELDS[o]
        if unexpected:
            raise ValueError(f"unexpected fields for {o}: {sorted(unexpected)}")
        if o == "queued" and extra.get("why") not in QUEUE_REASONS:
            raise ValueError(f"queued needs one of the reasons {QUEUE_REASONS}")
        rec = {"t": "out", "id": ident, "to": to, "o": o, "at": utc_now(), **extra}
        problem = _record_problem(rec)
        if problem:
            raise ValueError(problem)
        return rec

    def _out_locked(self, box, rec):
        ident, to, o = rec["id"], rec["to"], rec["o"]
        msg = box.msgs.get(ident)
        if msg is None or to not in msg["to"]:
            raise ValueError(f"@{to} is not a recipient of committed message {ident}")
        current = box.outcome(ident, to)
        if current["o"] in FINAL or current["o"] not in MOVES[o]:
            return False
        if o == "sending" and box.replaced_by(ident, to) is not None:
            return False   # a replaced copy is never claimed (#243)
        if o == "queued" and current["o"] == "queued" and current.get("why") == rec["why"]:
            return False
        try:
            status, end = self._append(self._line(rec))
        except _Unreadable as unreadable:
            raise OSError(f"outcome {o} for @{to} of message {ident} in {self.path}: {UNKNOWN}") from unreadable.error
        if status == "visible" and o == "sending":
            raise NotStored(False, "the sending record is not durable: do not send")
        self._check_moved(f"the {o} record for @{to} of message {ident}")
        box.apply([rec])
        box.offset, box._lineage = end, self._local.lineage
        self._write_checkpoint(box.highest)
        return True

    def out(self, box, ident, to, o, **extra):
        """Record one outcome if the pair's current outcome allows it; returns whether it wrote."""
        rec = self._check_out(box, ident, to, o, extra)
        with self.locked(exclusive=True):
            self._refresh(box)
            return self._out_locked(box, rec)

    @staticmethod
    def _queued_message(box, selected, recipient):
        current = box.msgs.get(selected["id"])
        if (current == selected and recipient in current["to"]
                and box.outcome(current["id"], recipient)["o"] == "queued"):
            return current
        return None

    def claim_many(self, box, recipient, messages, term, *, still_eligible=None, request_waivers=None):
        """Claim a whole selection. Return the delivery copies in order, with any waived reply flag removed."""
        ids = [msg["id"] for msg in messages]
        if ids != sorted(set(ids)):
            raise ValueError("claim IDs must be distinct and ordered")
        with self.locked(exclusive=True) as directory:
            self._refresh(box)
            current = tuple(self._queued_message(box, msg, recipient) for msg in messages)
            if any(msg is None or box.replaced_by(msg["id"], recipient) is not None for msg in current):
                return ()   # changed, claimed or replaced (#243) since the selection: select again next tick
            try:
                team = _require_team_file(self.state, directory)
            except Problem:
                return ()                              # team.json unreadable: claim nothing; the keeper reports it
            if recipient in (team.get("held") or {}) and not all(passes_hold(msg) for msg in current):
                return ()                              # held since the selection's view (#244)
            waived = set(team.get("reply_waived", {}).get(recipient, ()))
            changed_waivers = waived ^ request_waivers if request_waivers is not None else ()
            if any(msg.get("needs_reply") and msg["id"] in changed_waivers for msg in current):
                return ()                              # choose and size the same reply leads on the next tick
            if still_eligible is not None and not all(still_eligible(msg) for msg in current):
                return ()
            for ident in ids:
                rec = self._check_out(box, ident, recipient, "sending", {"term": term})
                if not self._out_locked(box, rec):
                    raise NotStored(False, f"claim of message {ident} for {recipient} did not write")
            if not waived:
                return current
            return tuple({k: v for k, v in msg.items() if k != "needs_reply"} if msg["id"] in waived else msg
                         for msg in current)

    def drop_selected(self, box, message, recipient, reason):
        """Drop a queued copy only if it is still the message the keeper selected."""
        with self.locked(exclusive=True):
            self._refresh(box)
            if self._queued_message(box, message, recipient) is None:
                return False
            rec = self._check_out(box, message["id"], recipient, "dropped", {"why": reason})
            return self._out_locked(box, rec)

    def drop_queued(self, box, names, why="stopped by down", ids=None, guard=None, keep_held=False):
        """Drop every pair still queued to one of names, in one locked section (down's batch; with ids, only copies
        of those messages, as drop does). guard: as in add. keep_held: skip the names team.json holds, read under
        this lock, so a stale view cannot destroy a queue a cancel just held (#244). -> the (id, recipient) pairs
        dropped."""
        names = set(names)
        if not (isinstance(why, str) and why.strip()):
            raise ValueError("dropped needs a reason")
        with self.locked(exclusive=True) as directory:
            self._refresh(box)
            if guard is not None:
                problem = guard[1](box)
                if problem:
                    raise ValueError(problem)
            if keep_held:
                try:
                    names -= _held_in(self, directory)
                except Problem:
                    return []                          # holds unknown: drop nothing rather than a held queue
            dropped = []
            for msg, to in box.pending():
                if (to in names and (ids is None or msg["id"] in ids)
                        and box.outcome(msg["id"], to)["o"] == "queued"):
                    rec = self._check_out(box, msg["id"], to, "dropped", {"why": why})
                    if self._out_locked(box, rec):
                        dropped.append((msg["id"], to))
            return dropped

    # ---------------------------------------------------------------- message files (§8.7)

    def _sender_dir(self, sender):
        """A no-follow descriptor of messages/<sender> inside the state directory (lock held), or None."""
        try:
            messages = os.open("messages", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self._dir)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as error:
            raise OSError(f"not a directory (or a symbolic link): {self.state / 'messages'}") from error
        try:
            return os.open(sender, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=messages)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as error:
            raise OSError(f"not a directory (or a symbolic link): {self.state / 'messages' / sender}") from error
        finally:
            os.close(messages)

    def _unlink_in(self, sender_fd, name, path):
        """Remove one regular file by name relative to its sender directory: None, or a warning."""
        try:
            if not stat.S_ISREG(os.stat(name, dir_fd=sender_fd, follow_symlinks=False).st_mode):
                return None
            os.unlink(name, dir_fd=sender_fd)
        except FileNotFoundError:
            return None
        except OSError as error:
            return f"could not remove {path}: {error}"
        return None

    @staticmethod
    def _newest_use(box, sender, path):
        """The newest committed message from sender naming this file, by the lexical identity of the path."""
        key = lexical_path(path)
        for ident in sorted(box.msgs, reverse=True):
            msg = box.msgs[ident]
            if key and msg.get("from") == sender and "file" in msg and lexical_path(msg["file"]) == key:
                return msg
        return None

    def remove_delivered_file(self, box, ident):
        """After a delivered receipt: unlink the message's managed file once every recipient has it.
        Returns a warning naming the path when the unlink failed, else None."""
        with self.locked(exclusive=True):
            self._refresh(box)
            msg = box.msgs.get(ident)
            if msg is None or "file" not in msg or self._newest_use(box, msg["from"], msg["file"]) is not msg:
                return None
            path = lexical_path(msg["file"])
            if not all(box.outcome(ident, r)["o"] == "delivered" for r in msg["to"]):
                return None
            if not managed_file(self.state, msg["from"], path):
                return None
            sender_fd = self._sender_dir(msg["from"])
            if sender_fd is None:
                return None
            try:
                return self._unlink_in(sender_fd, os.path.basename(path), path)
            finally:
                os.close(sender_fd)

    def leftovers(self, now=None):
        """Message files left in messages/<sender>/: (rows still to check, warnings). Files whose newest message has
        a final outcome for every recipient, delivered or dropped, are removed silently (#276): its text stays in the
        log. Symbolic links and non-regular entries are ignored."""
        now = time.time() if now is None else now
        rows, warnings = [], []
        with self.locked(exclusive=True):
            box = self._full_box()
            try:
                messages = os.open("messages", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self._dir)
            except (FileNotFoundError, NotADirectoryError):
                return rows, warnings
            try:
                with os.scandir(messages) as entries:
                    senders = sorted(e.name for e in entries if e.is_dir(follow_symlinks=False))
            finally:
                os.close(messages)
            for sender in senders:
                sender_fd = self._sender_dir(sender)
                if sender_fd is None:
                    continue
                try:
                    with os.scandir(sender_fd) as listing:
                        entries = sorted(listing, key=lambda e: e.name)
                    for entry in entries:
                        path = str(self.state / "messages" / sender / entry.name)
                        try:
                            if not entry.is_file(follow_symlinks=False):
                                continue
                            mtime = entry.stat(follow_symlinks=False).st_mtime
                        except FileNotFoundError:
                            continue          # gone since the listing: nothing left to check
                        except OSError as error:
                            warnings.append(f"could not inspect {path}: {error}")
                            continue
                        msg = self._newest_use(box, sender, path)
                        outcomes = {r: box.outcome(msg["id"], r) for r in msg["to"]} if msg else {}
                        if (msg and MESSAGE_FILE.fullmatch(entry.name)
                                and all(o["o"] in ("delivered", "dropped") for o in outcomes.values())):
                            warning = self._unlink_in(sender_fd, entry.name, path)
                            if warning:
                                warnings.append(warning)
                            continue
                        rows.append({"sender": sender, "path": path, "age_s": max(0.0, now - mtime),
                                     "id": msg["id"] if msg else None,
                                     "outcomes": {r: outcome_word(o) for r, o in outcomes.items()}})
                finally:
                    os.close(sender_fd)
        return rows, warnings


def inbox_ids(value):
    intervals = []
    for part in value.split(","):
        if re.fullmatch(r"[0-9]+(?:-[0-9]+)?", part):
            first, _, last = part.partition("-")
            try:
                start, end = int(first), int(last or first)
            except ValueError:
                pass
            else:
                if 0 < start <= end:
                    intervals.append((start, end))
                    continue
        raise argparse.ArgumentTypeError("use positive message IDs or ascending ranges, separated by commas")
    return intervals


def inbox_rows(log, name, count=10, *, ids=None, waived=(), operator=None, deferred=None):
    """Return committed copies by count or ID range, oldest first, with their outcomes from one validated read."""
    if ids is None and (type(count) is not int or count < 1):
        raise ValueError(f"count must be a positive integer, not {count!r}")
    if not (isinstance(name, str) and name):
        raise ValueError("a recipient name is needed")
    records, box = log.read_box()
    if deferred is not None and name == operator:
        if line := deferred_line(box, operator, time.time()):
            deferred.append(line)
    originals = {r["id"]: r for r in records if r["t"] == "msg"}   # the box drops text once final; these keep it
    chosen = [ident for ident in sorted(box.msgs) if name in box.msgs[ident]["to"]]
    if ids is None:
        chosen = chosen[-count:]
    else:
        chosen = [ident for ident in chosen if any(start <= ident <= end for start, end in ids)]
    rows = []
    for ident in chosen:
        outcome = box.outcome(ident, name)
        newer = box.replaced_by(ident, name)
        if newer is not None:
            outcome["replaced_by"] = newer
        replaced = replaced_for(originals[ident], name, box)
        if replaced:
            outcome["replaces"] = replaced
        if outcome["o"] == "queued" and is_update(originals[ident], name, operator, box):
            outcome["update"] = True
        if originals[ident].get("needs_reply") and waived is not None:
            outcome["reply"] = reply_status(box, originals[ident], name, waived, include_closed=True)
            outcome["reply_requested"] = ((ident, name) not in box.replies
                                          and not reply_closed(box, ident, name, waived))
        rows.append((originals[ident], outcome))
    return rows


MESSAGE_FILE = re.compile(r"[A-Za-z0-9-]+\.[A-Za-z0-9]+")


def outcome_word(outcome):
    if outcome["o"] == "queued" and outcome.get("update"):
        return "queued (update: typed with the next ordinary message)"
    return f"queued ({outcome['why']})" if outcome["o"] == "queued" else outcome["o"]


def reply_closed(box, ident, recipient, waived):
    return (ident in waived or box.replaced_by(ident, recipient) is not None
            or box.outcome(ident, recipient)["o"] == "dropped")


def reply_status(box, msg, recipient, waived, *, include_closed=False):
    ident, sender = msg["id"], msg["from"]
    if reply_closed(box, ident, recipient, waived):
        return f"Reply no longer requested from {recipient} for #{ident}." if include_closed else None
    if answer := box.replies.get((ident, recipient)):
        outcome = box.outcome(answer, sender)
        if not include_closed and outcome["o"] == "delivered":
            return None
        command = factory_command("inbox", "--for", sender, "--id", answer)
        return (f"{recipient} answered #{ident} in #{answer}. To {sender}: {inbox_outcome(outcome)}. "
                f"Read with {command}.")
    request = box.outcome(ident, recipient)
    if request["o"] == "delivered":
        return f"{recipient} has not sent a linked reply to #{ident} (from {sender})."
    return f"Reply request #{ident} from {sender} to {recipient}: {inbox_outcome(request)}."


def reply_requests(box):
    for ident in sorted(box.msgs):
        msg = box.msgs[ident]
        if msg.get("needs_reply"):
            for recipient in sorted(msg["to"]):
                yield msg, recipient


def inbox_outcome(outcome):
    """inbox's outcome line, with what replaced the copy or what it replaces (#243)."""
    if outcome["o"] == "queued" and outcome.get("replaced_by"):
        word = f"replaced by message {outcome['replaced_by']}, not delivered"
    elif outcome["o"] == "dropped":
        word = f"dropped ({outcome['why']})"
    else:
        word = outcome_word(outcome)
    if outcome.get("replaces"):
        word += "; replaces " + ", ".join(map(str, outcome["replaces"]))
    return word


def lexical_path(path):
    """A path's lexical identity: absolute, with "." and repeated slashes removed; None for a relative path or one
    with a ".." component. Nothing is resolved."""
    path = os.fspath(path)
    if not os.path.isabs(path) or ".." in path.split("/"):
        return None
    return _absolute(path)


def managed_file(state, sender, path):
    """Whether path is a message file Factory may remove: a regular file named like a-b-1.md directly in
    <state>/messages/<sender>/, with no symbolic link from the state directory down. Lexical: nothing is resolved."""
    path, state = lexical_path(path), _absolute(state)
    if path is None or not MESSAGE_FILE.fullmatch(os.path.basename(path)):
        return False
    if os.path.dirname(path) != os.path.join(state, "messages", sender) or not sender or "/" in sender:
        return False
    try:
        for component in (state, os.path.join(state, "messages"), os.path.dirname(path)):
            if not stat.S_ISDIR(os.lstat(component).st_mode):
                return False
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def format_leftovers(rows):
    """up's cold-start lines for leftover message files, with the reminder once."""
    lines = []
    for row in rows:
        where = (f"message {row['id']}: " + ", ".join(f"@{r} {o}" for r, o in row["outcomes"].items())
                 if row["id"] is not None else "never stored")
        lines.append(f"leftover message file for @{row['sender']} ({int(row['age_s'] // 60)} min old): "
                     f"{row['path']}: {where}")
    if lines:
        lines.append("Check before resending or discarding.")
    return lines


# ================================================================ v2 team state

def open_log(state):
    raw = os.fspath(state)
    path = pathlib.Path(raw)
    if lexical_path(raw) != raw or len(path.parents) < 3 or path.parent.parent.name != "factory-skill":
        raise Problem(f"{state} is not a Factory state directory", f"run {factory_command('up')}")
    return Log(path, base=path.parents[2])


def _validate_team(team):
    if not isinstance(team, dict) or type(team.get("v")) is not int or team["v"] != 1:
        raise ValueError("expected a version 1 object")
    for key in ("root", "team", "core"):
        if not isinstance(team.get(key), str) or not team[key]:
            raise ValueError(f"expected a non-empty {key}")
    if "up" in team and type(team["up"]) is not bool:
        raise ValueError("expected up to be true or false")
    if "stopped" in team and (not isinstance(team["stopped"], list)
                              or not all(isinstance(term, str) and term for term in team["stopped"])):
        raise ValueError("expected stopped to list terminal IDs")
    if "held" in team and (not isinstance(team["held"], dict)
                           or not all(isinstance(name, str) and name and _utc(since)
                                      for name, since in team["held"].items())):
        raise ValueError("expected held to map member names to UTC times")
    _validate_waivers(team.get("reply_waived", {}))


def _validate_waivers(waived):
    if not isinstance(waived, dict) or any(
            not isinstance(name, str) or not name or not isinstance(ids, list)
            or any(type(n) is not int or n < 1 for n in ids) for name, ids in waived.items()):
        raise ValueError("expected reply_waived to map recipients to positive message IDs")


class TeamUnreadable(Problem):
    """A team metadata read failed. Nothing may rebuild it on that evidence."""

    def __init__(self, state, error):
        super().__init__(f"{state}/team.json cannot be read: {error}", f"run {factory_command('up')}")
        self.state = state


class TeamMalformed(Problem):
    """team.json was read successfully but is invalid. Keep the parsed data when available."""

    def __init__(self, what, fix, data):
        super().__init__(what, fix)
        self.data = data


def _read_team_file(state, directory):
    if directory is None:
        return {}
    try:
        try:
            fd = private_open("team.json", os.O_RDONLY, fix_mode=False, dir_fd=directory)
        except FileNotFoundError:
            return {}
        with os.fdopen(fd, "rb") as stream:
            raw = stream.read()
    except OSError as error:
        raise TeamUnreadable(state, error) from error
    team = None
    try:
        team = json.loads(raw)
        _validate_team(team)
        return team
    except ValueError as error:
        raise TeamMalformed(f"{state}/team.json cannot be read: {error}",
                            f"run {factory_command('up')}", team) from error


def read_team(state):
    log = open_log(state)
    try:
        with log.locked(exclusive=False) as directory:
            return _read_team_file(log.state, directory)
    except OSError as error:
        raise TeamUnreadable(log.state, error) from error
    except LogDamage as error:
        raise Problem(f"{log.state}/team.json cannot be read: {error}", f"run {factory_command('up')}") from error


def require_team(state):
    team = read_team(state)
    if not team:
        raise Problem(f"no team.json in {state}", f"run {factory_command('up')}")
    return team


def _write_team_file(directory, team):
    _validate_team(team)
    data = json.dumps(team, allow_nan=False).encode() + b"\n"
    temp = f"team.json.{secrets.token_hex(8)}.tmp"
    fd = private_open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, "team.json", src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(temp, dir_fd=directory)
        raise


def update_team(state, reset=False, lost=None, **changes):
    """reset: rebuild an unreadable team.json. It is read once more under this write lock and rebuilt only when it is
    missing or its content is not a valid team.json; a read error on a file that exists proves no damage, so it is
    raised (TeamUnreadable) and nothing is written (plan B §5.4, a transient failure never drops a hold). lost: when
    given, gets "missing" or "malformed" for what this locked decision found."""
    log = open_log(state)
    with log.locked(exclusive=True) as directory:
        try:
            current = _read_team_file(log.state, directory)
        except TeamMalformed as error:
            if not reset:
                raise
            if lost is not None:
                lost.append("malformed")
            current = {}
            if log._stat() is not None and isinstance(error.data, dict) and "reply_waived" in error.data:
                with contextlib.suppress(ValueError):
                    saved = error.data["reply_waived"]
                    _validate_waivers(saved)
                    current["reply_waived"] = {name: list(dict.fromkeys(ids)) for name, ids in saved.items()}
        else:
            if lost is not None and not current:
                lost.append("missing")
        team = {"v": 1, **current, **changes}
        _write_team_file(directory, team)
        return team


def mark_stopped(state, terms, box):
    """Remember explicit stops before removing those terminals, so delayed refusals do not requeue."""
    log = open_log(state)
    with log.locked(exclusive=True) as directory:
        team = _require_team_file(log.state, directory)
        log._refresh(box)
        claimed = box.sending_terms()
        keep = [term for term in team.get("stopped", []) if term in claimed]
        team["stopped"] = list(dict.fromkeys([*keep, *terms]))
        _write_team_file(directory, team)


def set_held(state, names, on, guard=None, *, closed=None):
    """Hold members after a cancel, or release them (#244): team.json's held maps each name to when its hold began; a
    name already held keeps its time. guard: (box, check), as in Log.add: under the same lock box is refreshed and a
    problem from check(box) leaves team.json unchanged and raises ValueError. Report newly waived
    (request ID, recipient) pairs in closed if supplied. Return the new held mapping."""
    log = open_log(state)
    names = tuple(names)
    with log.locked(exclusive=True) as directory:
        team = _require_team_file(log.state, directory)
        if guard is not None:
            box, check = guard
            log._refresh(box)
            problem = check(box)
            if problem:
                raise ValueError(problem)
        held = dict(team.get("held") or {})
        newly_held = set(names) - held.keys() if on else set()
        waived_here = []
        if newly_held:
            if guard is None:
                box = Box(log.path)
                log._refresh(box)
            waived = team.get("reply_waived", {})
            for msg, name in reply_requests(box):
                ident = msg["id"]
                if (name in newly_held and ident not in waived.get(name, ()) and (ident, name) not in box.replies
                        and box.replaced_by(ident, name) is None
                        and box.outcome(ident, name)["o"] in ("sending", "delivered", "unconfirmed")):
                    waived.setdefault(name, []).append(ident)
                    waived_here.append((ident, name))
            if waived_here:
                team["reply_waived"] = waived
        for name in names:
            if on:
                held.setdefault(name, utc_now())
            else:
                held.pop(name, None)
        if held:
            team["held"] = held
        else:
            team.pop("held", None)
        _write_team_file(directory, team)
        if closed is not None:
            closed.extend(waived_here)
        return held


def hold_for_cancel(state, names, guard=None):
    closed = []
    try:
        set_held(state, names, True, guard=guard, closed=closed)
    except (LogDamage, OSError) as error:
        raise Problem(f"the hold and reply waivers could not be confirmed ({error})",
                      f"check {factory_command('status')} before repeating") from error
    for ident, name in closed:
        print(f"Reply no longer requested from {name} for #{ident}.")


def passes_hold(msg):
    """What a held member still gets: briefs and the cancel notice (qa1_b_replace_cancel.md §5.1)."""
    return msg["kind"] == "brief" or (msg["kind"] == "say" and msg.get("meta") == {"what": "cancel"})


def held_waiting(box, name):
    """The ordinary copies waiting for a held member, by ID."""
    return [msg["id"] for msg, _ in box.pending(name)
            if not passes_hold(msg) and box.outcome(msg["id"], name)["o"] == "queued"]


def _held_in(log, directory):
    """team.json's held names, read through the directory descriptor of a lock the caller holds. A missing or
    unreadable file is Problem, never "nobody held": the callers then claim and drop nothing (architect-2)."""
    return set(_require_team_file(log.state, directory).get("held") or {})


def _require_team_file(state, directory):
    team = _read_team_file(state, directory)
    if not team:
        raise Problem(f"no team.json in {state}", f"run {factory_command('up')}")
    return team


def _unsettled_refusal(error, term):
    """hc's refusal to type into a fresh terminal whose output has not settled yet. hc settles before it types
    (0.1.20 input.rs) and says "nothing was typed", so the message is still unsent. Any other unavailable reply
    may follow a partial write and stays unconfirmed."""
    return error.kind == "unavailable" and error.message == f"{term} is still starting: its output has not settled"


def settle_refusal(log, box, ident, to, term, why):
    """Settle a member's definite pre-typing refusal against stop evidence under the same lock."""
    with log.locked(exclusive=True) as directory:
        team = _require_team_file(log.state, directory)
        log._refresh(box)
        current = box.outcome(ident, to)
        if current["o"] != "sending" or current["term"] != term:
            return None
        stopped = term in team.get("stopped", [])
        if stopped and to in (team.get("held") or {}):
            stopped, why = False, "held"               # a hold keeps the queue (#244)
        outcome = "dropped" if stopped else "queued"
        rec = log._check_out(box, ident, to, outcome, {"why": "stopped by down" if stopped else why})
        return outcome if log._out_locked(box, rec) else None


def _offline_state(cfg):
    """Find the checkout's newest log, or its newest metadata-only state."""
    base = pathlib.Path(_absolute(cache_base()))
    parent = base / "factory-skill" / team_key(cfg.root)
    candidates = []
    try:
        directory = Log(parent, base=base).open_dir(create=False)
        if directory is None:
            return None
        try:
            with os.scandir(directory) as entries:
                names = [entry.name for entry in entries if entry.is_dir(follow_symlinks=False)]
            for name in names:
                state = parent / name
                try:
                    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                except (FileNotFoundError, NotADirectoryError):
                    continue
                try:
                    for priority, filename in enumerate((Log.LOG, "team.json")):
                        try:
                            info = os.stat(filename, dir_fd=child, follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        if not stat.S_ISREG(info.st_mode):
                            raise Problem(f"not a regular file: {state / filename}", f"run {factory_command('up')}")
                        candidates.append((priority, -info.st_mtime_ns, state))
                        break
                finally:
                    os.close(child)
        finally:
            os.close(directory)
    except OSError as error:
        raise Problem(f"cannot inspect {parent}: {error}", f"run {factory_command('up')}") from error
    if not candidates:
        return None
    state = min(candidates)[2]
    if len(candidates) > 1:
        print(f"using {state}", file=sys.stderr)
    return state


def state_for(cfg, hc):
    if hc is None:
        return _offline_state(cfg)
    key = team_key(cfg.root)
    records = hc.list(key)
    view = View(records)
    for record in (view.operator, view.keeper, *records):
        label = record and record.get("labels", {}).get("factory.dir")
        if label:
            state = open_log(label).state
            if state.parent.name != key or state.name != hc.core[:8]:
                raise Problem(f"{state} does not match this checkout and hc core", f"run {factory_command('up')}")
            return state
    return state_dir(cfg.root, hc.core)


def resolve_team(args, hc):
    """Return the formation, its state path and the caller's terminal when known."""
    caller = None
    terminal = os.environ.get("HC_TERMINAL_ID")
    if hc is not None and terminal:
        try:
            caller = hc.get(terminal)
        except HcError as error:
            if error.kind != "not_found":
                raise
        labels = caller.get("labels", {}) if caller else {}
        key, label = labels.get("factory.team"), labels.get("factory.dir")
        if key and label:
            if not isinstance(key, str) or not isinstance(label, str):
                raise Problem("this pane has invalid Factory labels", f"run {factory_command('up')}")
            state = open_log(label).state
            team = require_team(state)
            if (team["team"] != key or state.parent.name != key or state.name != team["core"][:8]
                    or not os.path.isabs(team["root"])):
                raise Problem(f"this pane's labels do not match {state}/team.json", f"run {factory_command('up')}")
            if team["core"] != hc.core:
                raise Problem("this pane's hc is another core than the team's", f"run {factory_command('up')}")
            hc.expect_core = team["core"]
            try:
                cfg = Config(team["root"])
            except SystemExit as error:
                raise Problem(str(error), f"run {factory_command('up')}") from error
            if team_key(cfg.root) != key:
                raise Problem(f"this pane's checkout does not match {state}/team.json", f"run {factory_command('up')}")
            return cfg, state, caller
    cfg = Config(getattr(args, "cwd", None) or os.getcwd())
    return cfg, state_for(cfg, hc), caller


def find_team(args):
    hc = Hc() if os.environ.get("HC_TERMINAL_ID") else None
    try:
        return resolve_team(args, hc)
    except HcDown:
        return resolve_team(args, None)


def _id_span(first, last):
    return (f"#{first}" if first == last else f"#{first} to #{last}",
            str(first) if first == last else f"{first}-{last}")


def _ids(ids):
    return ", ".join(f"#{i}" for i in ids)


def deferred_line(box, operator, now, *, quiet=False):
    updates = [msg for msg, _ in box.pending(operator)
               if is_update(msg, operator, operator, box) and box.outcome(msg["id"], operator)["o"] == "queued"]
    if not updates:
        return None
    first, last = updates[0], updates[-1]
    age = _age(now - datetime.datetime.fromisoformat(first["at"]).timestamp())
    span, lookup = _id_span(first["id"], last["id"])
    command = factory_command("inbox", "--for", operator, "--id", lookup)
    subject = f"{len(updates)} {'update' if len(updates) == 1 else 'updates'}"
    waiting = f"{subject} for you" if quiet else f"{subject} waiting for {operator}"
    return f"{waiting} ({span}, oldest {age}). Read them with {command}."


def pending_lines(state, operator, now=None):
    if state is None:
        return ["pending: none"]
    try:
        _, box = open_log(state).read_box()
    except LogDamage as error:
        return [str(error)]
    except (Problem, OSError) as error:
        return [f"message log unavailable: {error}"]
    pairs = collections.defaultdict(list)
    for msg, name in box.pending():
        pairs[name].append(msg)
    now = time.time() if now is None else now
    parts = []
    for name, messages in pairs.items():
        oldest = messages[0]
        age = _age(now - datetime.datetime.fromisoformat(oldest["at"]).timestamp())
        outcome = box.outcome(oldest["id"], name)
        reason = outcome["why"] if outcome["o"] == "queued" else outcome["o"]
        parts.append(f"@{name} {len(messages)} (oldest {age}, {reason})")
    lines = ["pending: " + ("; ".join(parts) if parts else "none")]
    if operator in pairs:
        lines.append(f"read them with: {factory_command('inbox', '--for', operator)}")
    if line := deferred_line(box, operator, now):
        lines.append(line)
    if box.uncommitted:
        noun = "entry" if box.uncommitted == 1 else "entries"
        lines.append(f"log: {box.uncommitted} uncommitted {noun} (never delivered)")
    return lines



# ================================================================ keeper delivery

def message_header(msg, recipient):
    """The same message identity in the recipient's pane and inbox."""
    note = msg["kind"] == "note"
    prefix = "[factory note] " if note else ""
    sender = "" if note else f" | from {msg['from']}"
    return f"{prefix}[message {msg['id']}{sender} | to {recipient} | sent {msg['at']}]"


def reply_lead(msg, recipient, state, waived=(), *, request_open=True):
    lines = []
    if numbers := msg.get("reply_to"):
        subject = "message" if len(numbers) == 1 else "messages"
        lines.append(f"Reply to {subject} {', '.join(map(str, numbers))}.")
    if request_open and msg.get("needs_reply") and msg["id"] not in waived:
        sender, ident = msg["from"], msg["id"]
        draft = f"reply-{ident}.md"
        if state is not None:
            draft = pathlib.Path(state) / "messages" / recipient / draft
        command = factory_command("say", sender, "--reply-to", ident, "--file", draft)
        lines.append(f"Reply requested by {sender}. Save your answer in a new draft and run {command}. "
                     "Use your draft's path if that example file already exists.")
    return lines


def pane_message(msg, recipient, lead=()):
    """Render one envelope without changing the stored body."""
    wire = "\n".join((message_header(msg, recipient), *lead, msg["text"]))
    return wire if wire.endswith("\n") else wire + "\n"


def _review_head(root, branch, timeout):
    """Read the exact local head in the team repo, without a lazy fetch."""
    if timeout <= 0:
        return None
    try:
        result = repo_git(root, "show-ref", "--verify", "--hash", f"refs/heads/{branch}", timeout=timeout, check=True)
        head = result.stdout.removesuffix(b"\n").decode("ascii")
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    return head.lower() if REVIEW_OID.fullmatch(head) else None


def eligible_messages(name, box, ready, held=False):
    """Ordered queued copies, plus the copies to drop with their reasons: replaced copies (#243) and superseded
    startup briefs. A held member's candidates are only what passes a hold (#244)."""
    pending, drops = [], []
    for msg, _ in box.pending(name):
        if box.outcome(msg["id"], name)["o"] != "queued":
            continue
        newer = box.replaced_by(msg["id"], name)
        if newer is not None:
            drops.append((msg, f"replaced by message {newer}"))
        elif not held or passes_hold(msg):
            pending.append(msg)
    if not ready:
        briefs = [msg for msg in pending if msg["kind"] == "brief"]
        if briefs:
            return briefs[-1:], drops + [(msg, "superseded") for msg in briefs[:-1]]
    return pending, drops


def replaced_for(msg, to, box):
    """The earlier messages msg replaces that went to `to`, ascending (#243)."""
    return sorted(n for n in msg.get("replaces", ()) if n < msg["id"] and n in box.msgs
                  and box.msgs[n].get("kind") == "say" and to in box.msgs[n]["to"])


def never_arrived(msg, to, box):
    """Follow the recipient's replacement chain through copies already dropped as replaced."""
    pending = replaced_for(msg, to, box)
    visited, dropped = set(), []
    while pending:
        ident = pending.pop()
        if ident in visited:
            continue
        visited.add(ident)
        outcome = box.outcome(ident, to)
        if outcome["o"] == "dropped" and outcome["why"].startswith("replaced by message "):
            dropped.append(ident)
        pending.extend(replaced_for(box.msgs[ident], to, box))
    return sorted(dropped)


def replace_lead(msg, to, box):
    """Name copies that reached the recipient or may have, then ancestors dropped before delivery."""
    lines = []
    numbers = [n for n in replaced_for(msg, to, box) if box.outcome(n, to)["o"] in ("delivered", "unconfirmed")]
    if len(numbers) == 1:
        lines.append(f"This replaces message {numbers[0]}.")
    elif numbers:
        listed = ", ".join(map(str, numbers[:-1])) + f" and {numbers[-1]}"
        lines.append(f"This replaces messages {listed}.")
    if dropped := never_arrived(msg, to, box):
        shown = dropped[-10:]
        suffix = f" and {len(dropped) - len(shown)} earlier" if len(dropped) > len(shown) else ""
        listed = _ids(shown)
        command = factory_command("inbox", "--for", to, "--id", ",".join(map(str, shown)))
        lines.append(f"Replaced before reaching you: {listed}{suffix}. Read them with {command}.")
    return lines


BATCH_BYTES = 8192


def overflow_notice(recipient, *waiting):
    queues = [messages for messages in waiting if messages]
    if not queues:
        return ""
    total = sum(map(len, queues))
    span, lookup = _id_span(min(q[0]["id"] for q in queues), max(q[-1]["id"] for q in queues))
    subject = "1 more message" if total == 1 else f"{total} more messages"
    command = factory_command("inbox", "--for", recipient, "--id", lookup)
    return (f"{subject} ({span}) {'was' if total == 1 else 'were'} waiting at this send. "
            f"Before starting work, read them with {command}. Use message IDs to avoid acting twice.\n")


def batch_prefix(messages, recipient, lead=lambda msg: (), *, updates=(), limit=None):
    """Choose ordinary envelopes first, then whole updates. Return the selection, notice and missed updates."""
    ordinary_sizes, size = [], 0
    for n, message in enumerate(messages[:limit], 1):
        size += len(pane_message(message, recipient, lead(message)).encode("utf-8")) + (n > 1)
        if n > 1 and size > BATCH_BYTES:
            break
        ordinary_sizes.append(size)
    for count in range(len(ordinary_sizes), 0, -1):
        selected, waiting = messages[:count], messages[count:]
        riders = updates if any(msg["kind"] == "say" for msg in selected) else ()
        candidates = [msg for msg in riders if not waiting or msg["id"] < waiting[0]["id"]]
        overflow = waiting if limit is None else ()  # steering sends one ordinary message per tick
        size = ordinary_sizes[count - 1]
        notice = overflow_notice(recipient, overflow, riders)
        fits, ridden = size + bool(notice) + len(notice.encode("utf-8")) <= BATCH_BYTES, 0
        for n, update in enumerate(candidates, 1):
            size += 1 + len(pane_message(update, recipient, lead(update)).encode("utf-8"))
            if size > BATCH_BYTES:
                break
            footer = overflow_notice(recipient, overflow, riders[n:])
            if size + bool(footer) + len(footer.encode("utf-8")) <= BATCH_BYTES:
                fits, ridden, notice = True, n, footer
        # Keep the first ordinary envelope intact even when it and its notice exceed the grouping budget.
        if fits or count == 1:
            return sorted([*selected, *candidates[:ridden]], key=lambda msg: msg["id"]), notice, candidates[ridden:]
    return [], "", []


def _quiet_or_ready_note(msg):
    return msg["kind"] == "note" and (msg.get("meta") or {}).get("what") in ("quiet", "ready")


def harness_for_app(app):
    """The harness a live status.app names: its table key, or the key whose status_app it is (agy reports
    "antigravity", Claude Code "claude-code"); None for an app no harness claims."""
    if not app:
        return None
    if app in TABLE:
        return app
    return next((key for key, t in TABLE.items() if t.get("status_app") == app), None)


def status_harness(status, formed):
    return harness_for_app(status["app"]) if status.get("app") else formed


def decide(name, msg, view, box, cfg, now, op_null_since, still_true=True, held=False):
    """Choose the first matching delivery action from keeper.md's decision table."""
    if name == cfg.operator["name"]:
        if _quiet_or_ready_note(msg) and not still_true:
            return "drop", "no longer true"
        terminal = view.operator
        if terminal is None:
            return "queue", "gone"
        status = terminal.get("status")
        if status is None:
            if op_null_since is not None and now - op_null_since >= LATCH_AFTER:
                return "latch",
            return "hold",
        if status["state"] == "blocked":
            return "queue", "blocked"
        return between_turns(status, cfg.operator.get("harness"), terminal["address"])

    if held and not passes_hold(msg):             # M0, before M1: a held member keeps its queue (#244)
        return "queue", "held"
    state = view.state(name)
    if state == "not started":
        return "drop", "stopped by down"
    if state == "gone":
        return "queue", "gone"
    if state == "starting":
        return "hold",
    terminal = view.terminal(name)
    if msg["kind"] != "brief" and terminal["address"] not in box.briefed():
        return "queue", "not ready"
    if state == "blocked":
        return "queue", "blocked"
    return between_turns(terminal.get("status") or {}, (getattr(cfg, "members", {}).get(name) or {}).get("harness"),
                         terminal["address"])


def between_turns(status, formed, address):
    """keeper.md §9, in either role: a harness that may ignore text typed into a working turn (Codex, #173, as
    operator and as member) gets Factory's messages between turns. The live app names the harness, the formation's
    only when none is reported. -> the send or busy action."""
    if delivers_between_turns(status, formed):
        if status.get("state") == "working":
            return "queue", "busy"
        if status.get("state") == "idle":
            return "send", address, "idle"         # hc refuses, typing nothing, if it starts working
    return "send", address


def delivers_between_turns(status, formed):
    harness = status_harness(status, formed)
    return TABLE.get(harness or "", {}).get("deliver") == "idle"


def _age(seconds):
    seconds = max(0, int(seconds))
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes}m" if hours else f"{minutes}m" if minutes else f"{seconds}s"


def _member_terminals(view, cfg):
    """{address: record} of the live terminals of configured members."""
    return {t["address"]: t for t in (view.terminal(n) for n in cfg.members) if t is not None}


def quiet_now(view, box, cfg, wall_now, monotonic_now, inflight, op_null_since, held=()):
    """keeper.md §6: whether the team is quiet now. Quiet and ready notes are left out of the heads they could hide."""
    if not view.operator_reachable or turn_working(view.operator["status"]) or inflight:
        return False
    for name in cfg.members:
        t = view.terminal(name)
        if t is not None and turn_working(t.get("status") or {}):
            return False
        if view.state(name) == "starting" and wall_now - t["created_ms"] / 1000 < LAUNCH_TIMEOUT:
            return False
    if any(rec["o"] == "sending" for rec in box.outcomes.values()):
        return False
    briefed = box.briefed()
    for name in dict.fromkeys(name for _, name in box.pending()):
        terminal = view.terminal(name)
        ready = name == cfg.operator["name"] or (terminal is not None and terminal["address"] in briefed)
        messages, _ = eligible_messages(name, box, ready, held=name in held)
        head = next((msg for msg in messages if not is_update(msg, name, cfg.operator["name"], box)
                     and not _quiet_or_ready_note(msg)), None)
        if head is not None and decide(name, head, view, box, cfg, monotonic_now, op_null_since,
                                       held=name in held)[0] == "send":
            return False
    return True


def rearmed(q, view, box, cfg):
    """Whether real activity happened after quiet note q: a member working, a new or advanced member terminal, or a
    delivered message that is not a note."""
    turns = q["meta"].get("turns") or {}
    for address, t in _member_terminals(view, cfg).items():
        if (turn_working(t.get("status") or {}) or address not in turns
                or t.get("turn", 0) > turns[address]):
            return True
    return box.deliveries > q["meta"].get("deliveries", 0)


def quiet_text(view, box, cfg, wall_now, quiet_for, held=(), *, waived=None):
    """keeper.md §6's note, from metadata only."""
    updates = deferred_line(box, cfg.operator["name"], wall_now, quiet=True)
    suffix = f" except {updates}" if updates else "."
    lines = [f"team quiet for {_age(quiet_for)}: nobody is working and nothing is waiting to be delivered{suffix}"]
    tentative = False
    for name in cfg.members:
        record = view.terminal(name) or view.finished(name)
        if record is None:
            continue
        state = view.state(name)
        since = record.get("status_ms") if state not in ("gone",) else None
        line = f"{name} {state}" + (f" {_age(wall_now - since / 1000)}" if since else "") + "."
        got, sent = box.last_to(name), box.last_from(name)
        last_say = box.last_to(name, waking_say=True)
        if (last_say and not last_say.get("needs_reply")
                and (sent is None or last_say["id"] > sent["id"])):
            tentative = True
        line += f" Last received #{got['id']} from {got['from']}." if got else " Last received none."
        line += (f" Last sent #{sent['id']} to {', '.join(sent['to'])}." if sent
                 else " Last sent none.")
        lines.append(line)
    for name in held:
        waiting = len(held_waiting(box, name))
        lines.append(f"{name} is held after a cancel with {waiting} messages waiting: release or drop them.")
    if tentative:
        lines.append("A member whose last received message is newer than anything it sent may owe a reply.")
    waived = waived or {}
    missing = [reply_status(box, msg, name, waived.get(name, ())) for msg, name in reply_requests(box)
               if box.outcome(msg["id"], name)["o"] == "delivered" and (msg["id"], name) not in box.replies]
    missing = [line for line in missing if line is not None]
    if missing:
        stamp = datetime.datetime.fromtimestamp(wall_now, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        lines.append(f"As of {stamp}, waiting for replies:")
        lines.extend(missing[:10])
        if len(missing) > 10:
            lines.append(f"{len(missing)} requests are waiting; status shows the full list.")
        lines.append(f"Before chasing anyone, check {factory_command('status')}.")
    return "\n".join(lines)


SCHEDULER_PING = "[scheduler] ping"
SCHEDULER_DIR = "watch"   # the engine's default checks folder, relative to the factory root


@functools.cache
def scheduler_engine():
    """skill/scripts/scheduler.py as a module, for its cron parser: the keeper and the engine share one parser."""
    spec = importlib.util.spec_from_file_location("factory_scheduler_engine", SKILL / "scripts" / "scheduler.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module          # dataclasses resolve the module's annotations through sys.modules
    spec.loader.exec_module(module)
    return module


class Keeper:
    """One delivery loop. Only the main thread changes the log and per-recipient claims."""

    def __init__(self, state, hc, clock=time, emit=print, spawn=None):
        self.log = open_log(state)
        self.state = self.log.state
        self.hc, self.clock, self.emit = hc, clock, emit
        self.spawn = self._spawn if spawn is None else spawn
        self.box = Box(self.log.path)
        self.cfg = None
        self._cfg_stamp = None
        self.team = {}
        self.held_seen = {}                 # (member, hold start) -> when this keeper first saw it idle with work
        self.results = queue.Queue()
        self.unsettled = []
        self.inflight = {}
        self.missed_rides: dict[tuple[str, int], list[int]] = {}
        self.held = set()
        self.unstarted_seen = {}     # (member, id) -> when this keeper first saw it typed with no turn started
        self.gone_seen = {}          # member -> when this keeper first saw it gone (EXIT_GRACE, #275)
        self.op_null_since = None
        self._null_terminal = None
        self.damaged = None
        self.quiet_since = None              # monotonic start of the current quiet interval
        self.ready_next = None               # monotonic time of the next ready check, while told
        self.ready_job = None                # the running check's key, or None
        self._ready_done = None              # its result, applied after the box is refreshed
        self._cfg_failed = False             # the current factory.toml does not load: no ready check
        self.draining = None                 # the newer build on disk this keeper drains for, then execs
        self._version_at = 0                 # monotonic time of the next look at the installed build
        self._title = None
        self._badged = None                  # the (panes, tabs) the last tick badged, for the exit cleanup
        self._told = False                   # the operator has a quiet note for this interval
        self._quiet_epoch = 0                # bumped by every tick that does not see the team quiet and eligible
        self._eligible = False
        self.title_out = sys.stdout          # OSC 2 goes straight to the pane, not through emit
        self._execv = os.execv
        self._quiet_sample = None            # member turns and the delivery count at the previous quiet tick
        self._retry_log_at = 0
        self._reported_errors = {}
        self._beat_fd = None
        self._usage_idle_since = None        # monotonic start of the members' idle spell after a usage stop
        self._usage_done = None              # the usage stop this keeper already tried to finish
        self._ping_minute = None             # the wall-clock minute the scheduler pings last looked at
        self._ping_stamp = None              # the watch folder's files and mtimes the schedules were read from
        self._ping_crons = []                # the scheduler's schedules, parsed by its engine
        self.stop = None

    @staticmethod
    def _spawn(job):
        threading.Thread(target=job, daemon=True).start()

    def _report(self, key, message):
        now = self.clock.monotonic()
        prior = self._reported_errors.get(key)
        if prior is None or now - prior >= 60:
            self.emit(message)
            self._reported_errors[key] = now

    def _stop_on_signal(self, *_):
        self.stop = "signal"

    def run(self):
        try:
            with contextlib.ExitStack() as resources:
                directory = self.log.open_dir(create=False)
                if directory is None:
                    self.emit(f"no state directory: {self.state}")
                    return 0
                resources.callback(os.close, directory)
                lock = private_open("keeper.lock", os.O_CREAT | os.O_RDWR, dir_fd=directory)
                resources.callback(os.close, lock)
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    self.emit("keeper already running")
                    return 0
                resources.callback(self.hc.kill_children)
                resources.callback(self._clear_badges)   # runs first: the client is still open
                if threading.current_thread() is threading.main_thread():
                    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                        previous = signal.signal(sig, self._stop_on_signal)
                        resources.callback(signal.signal, sig, previous)
                if not self._read_team():
                    return 0
                if self._load():
                    self._recover("keeper restarted during the send")
                terminal = os.environ["HC_TERMINAL_ID"]
                beat = private_open("keeper.beat", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, dir_fd=directory)
                resources.callback(os.close, beat)
                self._beat_fd = beat
                with os.fdopen(os.dup(beat), "w") as stream:
                    stream.write(f"{os.getpid()} {VERSION} {terminal}\n")
                try:
                    self.hc.label(terminal, {"factory.version": VERSION})
                except (HcError, HcDown) as error:
                    self._report("label", str(error))
                self.emit(f"keeper {VERSION} started")
                while not self.stop:
                    self.tick()
                    if self.draining and not self.stop and self._drained():
                        self._reexec()
                    if not self.stop:
                        try:
                            result = self.results.get(timeout=TICK)
                        except queue.Empty:
                            continue
                        self.results.put(result)
        except Exception as error:
            self.stop = str(error)
        finally:
            self._beat_fd = None
        if self.stop:
            self.emit(f"keeper stopping: {self.stop}")
        return 0

    def _read_team(self):
        try:
            team = require_team(self.state)
            if team["team"] != self.state.parent.name or team["core"][:8] != self.state.name:
                raise Problem(f"{self.state}/team.json does not match its directory", f"run {factory_command('up')}")
        except Problem as error:
            self._report("team", f"team.json: {error}")
            return False
        self.team = team
        return True

    def _read_config(self):
        root = self.team["root"]
        try:
            stamp = root, (pathlib.Path(root) / CONF).stat().st_mtime_ns
            if self._cfg_stamp != stamp:
                self.cfg = Config(root)
                self._cfg_stamp = stamp
            self._cfg_failed = False
        except (SystemExit, OSError) as error:
            self._cfg_failed = True          # the old Config still delivers; it does not run the check
            self._report("config", f"factory.toml: {error}")

    def _log_failed(self, error):
        if self.damaged is None:
            self._retry_log_at = self.clock.monotonic() + 60
        self.damaged = str(error)
        self._report("log", self.damaged)

    def _load(self):
        try:
            _, self.box = self.log.read_box()
        except (LogDamage, OSError) as error:
            self._log_failed(error)
            return False
        self.damaged = None
        return True

    def _recover(self, why):
        try:
            for msg, recipient in self.box.pending():
                ident = msg["id"]
                if ident not in self.inflight.get(recipient, ()) and self.box.outcome(ident, recipient)["o"] == "sending":
                    self._record(msg, recipient, "unconfirmed", why=why)
        except (LogDamage, NotStored, OSError) as error:
            self._log_failed(error)

    def _check_version(self, now):
        """Every 30 s: a newer build on disk starts the drain (phase_6.md §5). A read failure changes nothing."""
        if now < self._version_at or self.draining:
            return
        self._version_at = now + 30
        try:
            installed = script_version()
        except OSError:
            return
        if installed != VERSION:
            self.draining = installed
            self.emit(f"keeper {installed} installed: finishing what is in flight, then restarting")

    def _drained(self):
        """Nothing in flight, no ready check running and no withheld result: safe to exec."""
        return not self.inflight and self.ready_job is None and not self.unsettled

    def _reexec(self):
        argv = keeper_argv(self.state)
        self.emit("keeper restarting: new Factory version")
        try:
            self._execv(sys.executable, argv)   # the lock fd is close-on-exec: the new image takes it again
        except OSError as error:
            self.emit(f"keeper could not restart itself ({error}); it goes on serving")
            self.draining = None
            self._version_at = self.clock.monotonic() + 30

    def _show_title(self):
        """OSC 2, only when it changes: pending pairs, else a reported quiet interval, else keeper."""
        try:
            pending = len(self.box.pending())
        except LogDamage:
            pending = 0
        if pending:
            title = f"keeper · {pending} pending"
        elif self._told and self.quiet_since is not None:
            title = f"keeper · quiet {int((self.clock.monotonic() - self.quiet_since) // 60)}m"
        else:
            title = "keeper"
        if title != self._title:
            self._title = title
            self.title_out.write(f"\x1b]2;{title}\x07")
            self.title_out.flush()

    def tick(self):
        self._eligible = False
        try:
            self._tick()
        finally:
            if not self._eligible:           # any interruption ends the interval a ready check belongs to
                self._quiet_epoch += 1

    def _tick(self):
        if self._beat_fd is not None:
            os.utime(self._beat_fd)
        self._check_version(self.clock.monotonic())
        previous = self.inflight.copy()
        self._drain_results()
        if not self._read_team():
            return
        self._read_config()
        try:
            view = team_view(self.hc, self.team["team"])
        except (HcDown, HcError) as error:
            self._report("hc", f"hc unreachable: {error}")
            return
        now = self.clock.monotonic()
        if self.damaged is not None:
            self._report("log", self.damaged)
            if now >= self._retry_log_at:
                self._retry_log_at = now + 60
                if self._load():
                    self.emit("message log readable again")
                    self._recover("keeper could not record the send")
        else:
            try:
                self.log.refresh(self.box)
            except (LogDamage, OSError) as error:
                self._log_failed(error)
        null_terminal = (view.operator["address"] if view.operator and view.operator.get("status") is None else None)
        if null_terminal != self._null_terminal:
            self._null_terminal = null_terminal
            self.op_null_since = now if null_terminal is not None else None
        for recipient, ids in self.inflight.items():
            if previous.get(recipient) != ids:
                continue
            for ident in ids:
                pair = recipient, ident
                msg = self.box.msgs.get(ident)
                if pair not in self.held and msg is not None and self.box.outcome(ident, recipient)["o"] == "sending":
                    self.held.add(pair)
                    self._emit_outcome(msg, recipient, "sending (held)")
        if self.cfg is None or self.stop:
            return
        try:
            if self.damaged is None and self.team.get("up") is True and not self.draining:
                self._usage(view)
                self._member_notes(view)
                self._held_notes(view)
                self._unstarted_notes(view)
                self._scheduler_pings()
                self._quiet(view, now)
            if self.damaged is None and not self.draining:   # draining: no new claims, only settlements
                self._deliver(view, now)
            self._show_badges(view)
            operator = self.cfg.operator["name"]
            if (self.team.get("up") is not True and not self.inflight
                    and (not view.operator_reachable or not self.box.waking_pending(operator))):
                self.stop = "team is down"
        except (LogDamage, NotStored, OSError) as error:
            self._log_failed(error)
        self._show_title()

    def _show_badges(self, view):
        """Each member's and the operator's background-shell count in the hc UI, on its own pane's title only
        ("@lead-dev ↻1"); the team and operator tabs lose any badge an older keeper left. The doc is read every
        tick, so a badge another writer dropped comes back; it is written only when a name differs."""
        layout = self.team.get("layout") or {}
        operator = self.cfg.operator["name"]
        panes = {t["address"]: (f"@{name}", view.shells(name), name == operator)
                 for name in (*self.cfg.members, operator) if (t := view.terminal(name))}
        tabs = {layout["tab"]} if isinstance(layout.get("tab"), str) else set()
        own = layout.get("operator_tab")
        if isinstance(own, dict) and isinstance(own.get("id"), str):
            tabs.add(own["id"])
        self._badged = panes, tabs
        reason = edit_layout(self.hc, lambda doc: badge_layout(doc, panes, tabs))
        if reason is not None:
            self._report("badges", f"shell badges not shown: {reason}")

    def _clear_badges(self):
        """Strip the badges this keeper wrote, so none outlives it on a stopped team's panes."""
        if self._badged is None:
            return
        badged, tabs = self._badged
        panes = {term: (name, 0, owned) for term, (name, _, owned) in badged.items()}
        reason = edit_layout(self.hc, lambda doc: badge_layout(doc, panes, tabs))
        if reason is not None:
            self.emit(f"shell badges not cleared: {reason}")

    def _store_note(self, text, meta):
        ident = self.log.add("factory", [self.cfg.operator["name"]], text, kind="note", meta=meta)[0]
        self.log.refresh(self.box)
        return ident

    def _stamp(self, wall=None):
        return time.strftime("%H:%M:%S", time.localtime(self.clock.time() if wall is None else wall))

    def _usage(self, view):
        """Stop the team at usage_stop percent of its account's limit: hold and tell the members, then stop them once
        idle for the quiet grace or after USAGE_FINISH. The record in team.json makes it fire once per window."""
        if self.cfg.usage_stop is None or self._cfg_failed:
            return
        account, wall = self.cfg.account, self.clock.time()
        record = usage_stopped(self.team.get("usage_stop"), account, wall)
        if record is None or record.get("forced"):     # up --force: another window, or a later reset, still stops
            terminals = [t for t in (view.operator, *(view.terminal(n) for n in self.cfg.members)) if t]
            windows, backstop = usage_reading(terminals, account)
            if record is not None:                       # the forced window, until its reset, is covered
                windows = {w: v for w, v in windows.items()
                           if w != record.get("window") or v[0] > (record.get("resets_at") or 0)}
            crossing = usage_crossing(windows, backstop, self.cfg.usage_stop, self.team.get("up_at"), wall)
            if crossing is not None:
                record = self._usage_fire(view, account, *crossing)
            if record is None:
                return
        if record.get("forced") or self._usage_done == record:
            return
        busy = [n for n in self.cfg.members if view.state(n) in ("working", "starting", "blocked")]
        now = self.clock.monotonic()
        if busy:
            self._usage_idle_since = None
        elif self._usage_idle_since is None:
            self._usage_idle_since = now
        idle = self._usage_idle_since is not None and now - self._usage_idle_since >= self.cfg.quiet_grace
        if idle or wall - record.get("since", wall) >= USAGE_FINISH:
            self._usage_finish(record)

    def _usage_fire(self, view, account, window, pct, resets):
        record = {"account": account, "window": window, "pct": pct, "resets_at": resets, "since": int(self.clock.time())}
        try:
            self.team = update_team(self.state, usage_stop=record)
        except (Problem, ValueError, OSError, LogDamage) as error:
            self._report("usage", f"usage stop not recorded, so not started: {state_error(self.state, error)}")
            return None
        operator, lines = self.cfg.operator["name"], []
        names = [n for n in self.cfg.members if view.terminal(n) is not None]
        if names:
            out = io.StringIO()
            try:
                with contextlib.redirect_stdout(out):
                    hold_for_cancel(self.state, names)
            except Problem as error:
                lines.append(f"the hold could not be confirmed ({error.what}): messages may still reach members")
            lines.extend(out.getvalue().splitlines())
            self._read_team()
            for name in names:
                if view.state(name) == "working":
                    try:
                        outcome = self.hc.interrupt(view.terminal(name)["address"], 3).get("outcome")
                    except (HcError, HcDown) as error:
                        outcome = str(error)
                    lines.append(f"@{name}: stop pressed ({outcome})")
            try:
                ident = self.log.add("factory", names, usage_stop_text(operator, record), kind="say",
                                     meta={"what": "cancel"})[0]
                self.log.refresh(self.box)
            except (ValueError, NotStored, LogDamage, OSError) as error:
                lines.append(f"the stop notice was not sent ({state_error(self.state, error)}): tell the members")
            else:
                lines.append(f"stop notice: message {ident} to {', '.join('@' + n for n in names)}")
        text = (f"Usage stop: {account} reached {usage_words(record)}. The members are held and told to commit, post"
                f" progress and report to you. Factory stops them once idle for {self.cfg.quiet_grace} s, or after"
                f" {USAGE_FINISH // 60} minutes. Tell the user, and post on the tracker if the brief asks.")
        try:
            ident = self._store_note("\n".join([text, *lines]), {"what": "usage_stop", "window": window})
        except (ValueError, NotStored, LogDamage, OSError) as error:
            self._log_failed(error)
        else:
            self.emit(f"{self._stamp()} #{ident} note: usage stop ({window})")
        self._usage_idle_since = None
        return record

    def _usage_finish(self, record):
        """down for every member, in this process: under the lifecycle lock (another holder: retry next tick), its
        output and any refusal reported to the operator rather than printed or exited on."""
        try:
            lock = try_lifecycle_lock(self.state)
        except (Problem, OSError, LogDamage) as error:
            self._report("usage", f"usage stop: the lifecycle lock could not be taken ({state_error(self.state, error)})")
            return
        if lock is None:
            self._report("usage", "usage stop: waiting for another up, down or brief to finish")
            return
        self._usage_done = record
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                try:
                    code = _down(self.cfg, self.hc, self.team["team"], self.state, list(self.cfg.members),
                                 by_keeper=True)
                except SystemExit as exit:
                    if isinstance(exit.code, str):
                        print(exit.code)
                    code = exit.code if isinstance(exit.code, int) else 1
                except (Problem, HcDown, HcError, OSError, LogDamage, NotStored, ValueError) as error:
                    print(f"down failed: {state_error(self.state, error)}")
                    code = 1
        finally:
            os.close(lock)
        head = ("Usage stop: the members are stopped." if code == 0 else
                f"Usage stop: down did not finish; run {factory_command('down')} from your pane.")
        tail = (f"Close the keeper's pane. After {usage_until(record.get('resets_at'))}, run {factory_command('up')},"
                f" then {factory_command('release', *self.cfg.members)} (they stay held, their queues kept); before that, up"
                " refuses without --force.")
        try:
            ident = self._store_note("\n".join([head, *out.getvalue().splitlines(), tail]), {"what": "usage_down"})
        except (ValueError, NotStored, LogDamage, OSError) as error:
            self._log_failed(error)
            return
        self.emit(f"{self._stamp()} #{ident} note: usage stop, members stopped (exit {code})")

    def _member_notes(self, view):
        """keeper.md §5: housekeeping on briefed member terminals, then one note per new episode for the operator.
        Exits wait EXIT_GRACE, so `up` can bring a member back first, and share one note (#275)."""
        reachable = view.operator_reachable
        briefed = self.box.briefed()
        now, exits = self.clock.monotonic(), []
        for name in self.cfg.members:
            if view.state(name) == "gone":
                self.gone_seen.setdefault(name, now)
            else:
                self.gone_seen.pop(name, None)
            live = view.terminal(name)
            record = live or view.finished(name)
            if record is None or record["labels"].get("factory.down") or record["address"] not in briefed:
                continue
            address, status = record["address"], (live or {}).get("status")
            try:
                if live and live.get("keep"):
                    self.hc.keep_off(address)
                if status and status["state"] != record["labels"].get("factory.last"):
                    self.hc.label(address, {"factory.last": status["state"]})
            except (HcError, HcDown) as error:
                self._report(f"member {address}", f"@{name} ({address}): {error}")
            if not reachable:
                continue
            note = self._episode(name, record, status, view)
            if note is None:
                continue
            meta, text = note
            last = self.box.last_note(address)
            if last is not None and last.get("what") == meta["what"] and last.get("since") == meta.get("since"):
                continue                     # the same episode: noted already, maybe before a restart
            if meta["what"] == "exit":
                if now - self.gone_seen[name] >= EXIT_GRACE:
                    exits.append((name, address, text))
                continue
            ident = self._store_note(text, meta)
            stamp = self._stamp()
            self.emit(f"{stamp} #{ident} note: @{name} {meta['what']}")
        if exits:
            names = [name for name, _, _ in exits]
            text = " ".join(text for _, _, text in exits) + f" Run: {factory_command('up', *names)}"
            ident = self._store_note(text, {"what": "exit", "about": names, "terms": [a for _, a, _ in exits]})
            self.emit(f"{self._stamp()} #{ident} note: {', '.join('@' + n for n in names)} exit")

    def _quiet(self, view, now):
        """keeper.md §6 steps 1-3: count a quiet interval, and add one quiet note when its grace has passed."""
        wall = self.clock.time()
        q = self.box.quiet_note()
        told = q is not None and not rearmed(q, view, self.box, self.cfg)
        self._told = told
        if self._cfg_failed or not quiet_now(view, self.box, self.cfg, wall, now, self.inflight, self.op_null_since,
                                             held=self.team.get("held") or {}):
            self.quiet_since = self._quiet_sample = self.ready_next = self._ready_done = None
            self._told = False
            return
        sample = ({a: t.get("turn", 0) for a, t in _member_terminals(view, self.cfg).items()}, self.box.deliveries)
        if self.quiet_since is None or sample != self._quiet_sample:
            self.quiet_since = now           # activity between two quiet samples starts the grace again
        self._quiet_sample = sample
        if view.operator["status"]["state"] == "blocked":
            return
        self._eligible = True                # quiet, reachable and unblocked: the interval goes on
        if told:
            self._ready(q, now)
            return
        self.ready_next = None
        if now - self.quiet_since < self.cfg.quiet_grace:
            return
        meta = {"what": "quiet", "turns": sample[0], "deliveries": sample[1]}
        text = quiet_text(view, self.box, self.cfg, wall, now - self.quiet_since,
                          self.team.get("held") or {}, waived=self.team.get("reply_waived"))
        ident = self._store_note(text, meta)
        stamp = self._stamp(wall)
        self.emit(f"{stamp} #{ident} note: team quiet for {_age(now - self.quiet_since)}")

    def _ready_key(self, q):
        """A check belongs to its quiet note, the config and command it ran with, and the eligibility interval."""
        return q["id"], self._cfg_stamp, self.cfg.ready_check, self._quiet_epoch

    def _ready(self, q, now):
        """keeper.md §6 step 4 and phase_6.md §4: the owner's ready check, once a period while told."""
        done, self._ready_done = self._ready_done, None
        if done is not None and done[1] == self._ready_key(q) and not self._cfg_failed:
            self._ready_result(q, *done[2])     # stale results (another interval, command or config) are dropped
        if (not self.cfg.ready_check or self._cfg_failed or self.ready_job is not None
                or self.box.outcome(q["id"], self.cfg.operator["name"])["o"] not in ("delivered", "unconfirmed")):
            return
        if self.ready_next is None:
            self.ready_next = now + self.cfg.ready_every   # the first check waits a full period
            return
        if now < self.ready_next:
            return
        self.ready_next = now + self.cfg.ready_every
        key, command, root = self._ready_key(q), self.cfg.ready_check, self.team["root"]
        self.ready_job = key

        def job():
            try:
                done = subprocess.run(["sh", "-c", command], cwd=root, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                      timeout=READY_TIMEOUT, check=False)
                result = done.returncode, done.stdout
            except subprocess.TimeoutExpired:
                result = "timed out", ""
            except (OSError, UnicodeDecodeError, ValueError) as error:
                result = f"failed ({type(error).__name__})", ""
            self.results.put(("ready", key, result))
        try:
            self.spawn(job)
        except RuntimeError:
            self.ready_job = None

    def _ready_result(self, q, code, output):
        """Apply a current check's result (keeper.md §6's table)."""
        work = output.strip() if isinstance(output, str) else ""
        if code not in (0, 1):
            self.emit(f"ready check: {'exit ' + str(code) if isinstance(code, int) else code}")
            return
        report = self.box.ready_note()
        clear = self.team.get("ready_clear", 0)
        last = report["meta"].get("digest") if report and report["id"] > clear else None
        if code == 1 or not work:
            if last is not None:                 # only when a report stands: no redundant writes
                self.team = update_team(self.state, ready_clear=self.box.highest)
            return
        digest = hashlib.sha1(work.encode()).hexdigest()
        if digest == last:
            return
        text = "ready work:\n" + "\n".join(work.splitlines()[:20])
        meta = {"what": "ready", "digest": digest, "quiet_id": q["id"]}
        ident = self._store_note(text[:2000], meta)
        stamp = self._stamp()
        self.emit(f"{stamp} #{ident} note: ready work")

    def _fresh_candidates(self, name, messages, view, now):
        """Recheck conditional notes wherever they occur in the proposed input."""
        def route(current):
            return decide(name, messages[0], current, self.box, self.cfg, now, self.op_null_since)

        selected_route = route(view)
        try:
            team = read_team(self.state)
            fresh = team_view(self.hc, self.team["team"])
            self.log.refresh(self.box)
        except (Problem, HcDown, HcError, LogDamage, OSError):
            return [], view, None
        if route(fresh) != selected_route or self._batch_mode(name, fresh) != self._batch_mode(name, view):
            return [], fresh, None

        def still_eligible(msg):
            return not _quiet_or_ready_note(msg) or self._true_in(msg, fresh, team, now)

        kept = []
        for msg in messages:
            if still_eligible(msg):
                kept.append(msg)
            elif not self._drop_selected(msg, name, "no longer true"):
                return [], fresh, None
        return kept, fresh, still_eligible

    def _true_in(self, msg, view, team, now):
        if (not team or team.get("up") is not True or not view.operator_reachable
                or view.operator["status"]["state"] == "blocked"):
            return False
        if not quiet_now(view, self.box, self.cfg, self.clock.time(), now, self.inflight, self.op_null_since,
                         held=team.get("held") or {}):
            return False
        q = self.box.quiet_note()
        if q is None or rearmed(q, view, self.box, self.cfg):
            return False
        what = msg["meta"]["what"]
        return msg["id"] == q["id"] if what == "quiet" else msg["meta"].get("quiet_id") == q["id"]

    def _episode(self, name, record, status, view):
        """(meta, text) of the note the member's current state calls for, or None."""
        address = record["address"]
        if view.state(name) == "gone":
            cause, word = end_cause(record)
            text = f"{name} {cause} " + (f"while {word}." if word else "(state unknown).")
            last = self.box.last_to(name, sender=self.cfg.operator["name"])
            if last:
                text += f" Its last message from you was #{last['id']}."
            return {"what": "exit"}, text
        if status is None or status["state"] not in ("blocked", "error"):
            return None
        detail = f": {status['msg']}" if status.get("msg") else ""
        meta = {"about": name, "term": address, "since": record.get("status_ms")}
        if status["state"] == "blocked":
            kind = status.get("kind") or ""
            text = f"{name} is blocked" + (f" ({kind})" if kind else "") + detail + ". It needs an answer in its pane."
            return {"what": "blocked:" + kind, **meta}, text
        return {"what": "error", **meta}, f"{name} hit an error{detail}."

    def _emit_outcome(self, msg, recipient, outcome, why=None):
        stamp = self._stamp()
        sender = "factory" if msg["kind"] == "note" else f"@{msg['from']}"
        suffix = f": {why[:80]}" if why else ""
        self.emit(f"{stamp} #{msg['id']} {sender} -> @{recipient} {outcome}{suffix}")

    def _record(self, msg, name, outcome, **extra):
        if not self.log.out(self.box, msg["id"], name, outcome, **extra):
            return False
        if outcome != "sending":
            self._emit_outcome(msg, name, outcome, extra.get("why"))
        return True

    def _drop_selected(self, msg, name, reason):
        if not self.log.drop_selected(self.box, msg, name, reason):
            return False
        self._emit_outcome(msg, name, "dropped", reason)
        if _quiet_or_ready_note(msg) and msg["meta"]["what"] == "quiet":
            self.quiet_since = None
        return True

    def _batch_mode(self, name, view):
        terminal = view.terminal(name) or {}
        formed = self.cfg.operator if name == self.cfg.operator["name"] else self.cfg.members.get(name, {})
        return delivers_between_turns(terminal.get("status") or {}, formed.get("harness"))

    def _deliver(self, view, now):
        operator = self.cfg.operator["name"]
        held = self.team.get("held") or {}
        recipients = dict.fromkeys(name for _, name in self.box.pending())
        for name in recipients:
            if self.stop:
                return
            if name in self.inflight:
                continue
            terminal = view.terminal(name)
            ready = name == operator or (terminal and terminal["address"] in self.box.briefed())
            is_held = name != operator and name in held
            messages, drops = eligible_messages(name, self.box, ready, held=is_held)
            for old, reason in drops:
                self._drop_selected(old, name, reason)
            if is_held:
                self._mark_held(name)
            updates = []
            if name == operator:
                updates = [msg for msg in messages if is_update(msg, name, operator, self.box)]
                messages = [msg for msg in messages if not is_update(msg, name, operator, self.box)]
            route, still_eligible = view, None
            batching = self._batch_mode(name, view)
            if any(_quiet_or_ready_note(msg) for msg in (messages if batching else messages[:1])):
                messages, route, still_eligible = self._fresh_candidates(name, messages, view, now)
            if not batching and not updates:
                messages = messages[:1]
            if not messages:
                continue
            msg = messages[0]
            action, *detail = decide(name, msg, route, self.box, self.cfg, now, self.op_null_since, held=is_held)
            if action == "hold":
                continue
            if action == "latch":
                try:
                    self.hc.label(view.operator["address"], {"factory.kind": "operator-lost"})
                except (HcError, HcDown) as error:
                    self._report("latch", f"could not mark operator lost: {error}")
                    continue
                action, detail = "queue", ["gone"]
            if action == "send":
                self._claim(messages, name, *detail, still_eligible=still_eligible, updates=updates,
                            limit=None if batching else 1)
                continue
            why = detail[0]
            outcome = "queued" if action == "queue" else "dropped"
            if why == "stopped by down" and is_held:
                self._record(msg, name, outcome, why=why)    # a cancel notice to a stopped member: up's brief says it
            elif why == "stopped by down":
                for ident, _ in self.log.drop_queued(self.box, [name], why=why, keep_held=True):
                    self._emit_outcome(self.box.msgs[ident], name, outcome, why)
            elif why in ("gone", "not ready"):
                for pending, _ in self.box.pending(name):
                    if is_held and not passes_hold(pending):
                        continue                         # its reason stays held (architect at 5acf7b5)
                    if self.box.outcome(pending["id"], name)["o"] == "queued":
                        if _quiet_or_ready_note(pending):   # never queued behind another head
                            self._drop_selected(pending, name, "no longer true")
                        else:
                            self._record(pending, name, outcome, why=why)
            else:
                self._record(msg, name, outcome, why=why)

    def _mark_held(self, name):
        """Record each waiting ordinary copy for a held member as queued (held), once; a copy already sending keeps
        its outcome (#244)."""
        for msg, _ in self.box.pending(name):
            current = self.box.outcome(msg["id"], name)
            if current["o"] == "queued" and current.get("why") != "held" and not passes_hold(msg):
                self._record(msg, name, "queued", why="held")

    def _scheduler_pings(self):
        """ADR 0011 of the agents hub: a scheduler whose harness has no scheduling tool (anything but Claude Code,
        which keeps its session crons) gets a `[scheduler] ping` note on every minute that matches one of its
        schedules, from `scheduler.py crons`. One per minute, none while an earlier ping is undelivered, so a long
        or held turn gets one; `due` decides what runs, and the catch-up at `up` covers a missed minute."""
        names = [name for name, m in self.cfg.members.items()
                 if m.get("role", name) == "scheduler" and m.get("harness") != "claude"]
        minute = int(self.clock.time() // 60)
        if not names or minute == self._ping_minute:
            return
        self._ping_minute = minute
        wall = datetime.datetime.fromtimestamp(minute * 60)
        fired = [cron.text for cron in self._scheduler_crons() if cron.matches(wall)]
        if not fired:
            return
        for name in names:
            if any(m.get("kind") == "note" and (m.get("meta") or {}).get("what") == "ping"
                   for m, _ in self.box.pending(name)):
                continue
            meta = {"what": "ping", "about": name, "minute": minute}
            if any(m.get("kind") == "note" and m.get("meta") == meta for m in self.box.msgs.values()):
                continue                     # this minute's ping, sent before a keeper restart
            try:
                ident = self.log.add("factory", [name], SCHEDULER_PING, kind="note", meta=meta)[0]
                self.log.refresh(self.box)
            except (ValueError, NotStored, LogDamage, OSError) as error:
                self._log_failed(error)
                return
            self.emit(f"{self._stamp()} #{ident} ping: @{name} ({', '.join(fired)})")

    def _scheduler_crons(self):
        """The scheduler's schedules, read again when a file of the root's watch/ folder changes (a resync after a
        checks change needs no keeper restart). A failed read is retried at the next minute."""
        folder = pathlib.Path(self.team["root"]) / SCHEDULER_DIR
        try:
            stamp = tuple(sorted((p.name, p.stat().st_mtime_ns) for p in folder.iterdir() if p.is_file()))
        except OSError:
            stamp = ()
        if stamp == self._ping_stamp:
            return self._ping_crons
        crons = []
        if stamp:
            try:
                done = subprocess.run([sys.executable, str(SKILL / "scripts" / "scheduler.py"), "--dir", SCHEDULER_DIR,
                                       "crons"], cwd=self.team["root"], capture_output=True, text=True, timeout=10)
                if done.returncode != 0:
                    raise ValueError((done.stderr or done.stdout).strip().splitlines()[-1:] or "failed")
                crons = [scheduler_engine().parse_cron(line) for line in done.stdout.splitlines() if line.strip()]
            except Exception as error:      # the engine's own Error included: a bad check file stops no delivery
                self._report("scheduler-crons", f"scheduler pings: could not read the schedules: {error}")
                return self._ping_crons
        self._ping_stamp, self._ping_crons = stamp, crons
        return crons

    def _held_notes(self, view):
        """One note to the operator per hold whose member has sat idle with ordinary messages waiting for the quiet
        grace, whether or not the rest of the team is quiet (#244, the operator's condition)."""
        now = self.clock.monotonic()
        held = self.team.get("held") or {}
        for key in [k for k in self.held_seen if held.get(k[0]) != k[1]]:
            self.held_seen.pop(key)
        for name, since in held.items():
            record = view.terminal(name) if name in self.cfg.members else None
            waiting = held_waiting(self.box, name)
            meta = {"what": "held", "about": name, "since": since}
            if (record is None or view.state(name) not in ("idle", "done")
                    or not waiting
                    or any(m.get("kind") == "note" and m.get("meta") == meta for m in self.box.msgs.values())):
                self.held_seen.pop((name, since), None)
                continue
            first = self.held_seen.setdefault((name, since), now)
            if now - first < self.cfg.quiet_grace:
                continue
            ids = _ids(waiting)
            text = (f"{name} is held after a cancel and idle, with {len(waiting)} messages waiting ({ids}). Read its"
                    f" report, then discard the ones you do not want with {factory_command('drop', 'N...')} and run"
                    f" {factory_command('release', name)}.")
            ident = self._store_note(text, meta)
            self.held_seen.pop((name, since), None)
            stamp = self._stamp()
            self.emit(f"{stamp} #{ident} note: @{name} held with {len(waiting)} waiting")

    def _claim(self, messages, name, term, cond=None, *, still_eligible=None, updates=(), limit=None):
        state = None if name == self.cfg.operator["name"] else self.state
        waived = set(self.team.get("reply_waived", {}).get(name, ()))
        leads, review_heads, review_deadline = {}, {}, None

        def lead(msg):
            nonlocal review_deadline
            if msg["id"] in leads:
                return leads[msg["id"]]
            lines = replace_lead(msg, name, self.box) + reply_lead(msg, name, state, waived)
            leads[msg["id"]] = lines
            if (branch := msg.get("review_branch")) is None:
                return lines
            if branch not in review_heads:
                now = self.clock.monotonic()
                if review_deadline is None:
                    review_deadline = now + 1
                review_heads[branch] = _review_head(self.cfg.root, branch, review_deadline - now)
            expected, actual = msg["review_commit"].lower(), review_heads[branch]
            if actual is None:
                lines.append(f"Review warning: couldn't check local branch {branch} against {expected}.")
            elif actual != expected:
                lines.append(f"Review warning: local branch {branch} now points to {actual} (requested {expected}).")
            return lines

        selected, notice, missed = batch_prefix(messages, name, lead, updates=updates, limit=limit)
        if self.stop:
            return
        claimed = self.log.claim_many(self.box, name, selected, term, still_eligible=still_eligible,
                                      request_waivers=waived)
        if not claimed or self.stop:
            return
        wire = "\n".join(pane_message(msg, name, lead(msg)) for msg in claimed)
        if notice:
            wire += "\n" + notice
        ids = tuple(msg["id"] for msg in claimed)
        if missed:
            anchor = next(msg["id"] for msg in messages if msg["kind"] == "say")
            self.missed_rides[name, anchor] = [msg["id"] for msg in missed]
        self.inflight[name] = ids
        try:
            self.spawn(functools.partial(self._send, name, ids, term, wire, cond))
        except RuntimeError as error:
            self.results.put((name, ids, term, HcDown(False, str(error))))

    def _send(self, name, ids, term, wire, cond=None):
        try:
            if self.stop:
                raise HcDown(False, "keeper stopped before sending")
            result = self.hc.send(term, wire, cond)
        except Exception as error:
            result = error
        self.results.put((name, ids, term, result))

    def _drain_results(self):
        pending, self.unsettled = self.unsettled, []
        while True:
            try:
                pending.append(self.results.get_nowait())
            except queue.Empty:
                break
        for item in pending:
            if len(item) == 3 and item[0] == "ready":   # (tag, job key, result): never a four-field send
                self.ready_job, self._ready_done = None, item
                continue
            name, ids, term, result = item
            if self.inflight.get(name) != ids:
                continue
            try:
                for ident in ids:
                    self._settle_result(name, ident, term, result)
            except Problem as error:
                self.unsettled.append(item)
                self._report("team", f"team.json: {error}")
                continue
            except (LogDamage, NotStored, OSError) as error:
                self.unsettled.append(item)
                self._log_failed(error)
                continue
            self.inflight.pop(name)
            for ident in ids:
                self.missed_rides.pop((name, ident), None)
            self.held.difference_update((name, ident) for ident in ids)

    def _unstarted_notes(self, view):
        """keeper.md §5 (#175): a member's newest delivery that hc typed without a turn starting, on a harness that
        can hold a typed message unsent (omp with a large one), gets one note to the operator naming the message
        and the pane, once the member is seen still idle at that turn: a person checks the input before pressing
        Enter (@operator). Derived from the log on every pass, so a failed write is retried and a restart or drain
        loses nothing; a stored note for that message and terminal ends it (@architect-2)."""
        now = self.clock.monotonic()
        operator = self.cfg.operator["name"]
        cases = []           # every unnoted receipt, not only a member's newest (@architect-2: #6 and #7 at one turn)
        for (ident, to), rec in sorted(self.box.outcomes.items()):
            msg = self.box.msgs.get(ident)
            if to != operator and rec.get("o") == "delivered" and msg and msg["kind"] != "note":
                cases.append((to, ident, rec))
        noted = {(m["meta"].get("id"), m["meta"].get("term")) for m in self.box.msgs.values()
                 if m["kind"] == "note" and (m.get("meta") or {}).get("what") == "unstarted"}
        live = set()
        for name, ident, rec in cases:
            term, turn = rec.get("term"), rec.get("turn")
            if rec.get("started") is not False or (ident, term) in noted:
                continue
            live.add((name, ident))
            since = self.unstarted_seen.setdefault((name, ident), now)
            if now - since < UNSTARTED_GRACE:
                continue
            record = view.terminal(name)
            status = (record or {}).get("status") or {}
            if not record or record["address"] != term or status.get("state") not in ("idle", "done") \
                    or record.get("turn") != turn:
                continue                     # it started after all, or the pane changed
            harness = status_harness(status, (self.cfg.members.get(name) or {}).get("harness"))
            if TABLE.get(harness or "", {}).get("unstarted") != "note":
                continue
            label = TABLE[harness].get("label", harness)
            text = (f"{name} did not start a turn: message #{ident} was typed into {term}, and {label} can hold a"
                    f" large message unsent in its input. Find #{ident} with"
                    f" {factory_command('inbox', '--for', name, '--id', ident)}, and"
                    f" give its sender and exact text to a person, who compares them with the input in {term} and"
                    f" presses Enter there only if that message is still waiting.")
            meta = {"what": "unstarted", "about": name, "term": term, "id": ident}
            note = self._store_note(text, meta)
            live.discard((name, ident))
            stamp = self._stamp()
            self.emit(f"{stamp} #{note} note: @{name} unstarted #{ident}")
        for key in set(self.unstarted_seen) - live:
            del self.unstarted_seen[key]

    def _settle_result(self, name, ident, term, result):
        msg = self.box.msgs.get(ident)
        current = self.box.outcome(ident, name)
        if msg is None or current["o"] != "sending" or current.get("term") != term:
            return
        if isinstance(result, dict):
            started = result.get("started")
            if type(result.get("turn")) is int and (started is None or type(started) is bool):
                missed = self.missed_rides.get((name, ident), [])
                extra = {"missed": missed} if missed else {}
                if self._record(msg, name, "delivered", term=term, started=started, turn=result["turn"], **extra):
                    for number in missed:
                        self.emit(f"#{number} missed its ride with #{ident}: now ordinary")
                    warning = self.log.remove_delivered_file(self.box, ident)
                    if warning:
                        self.emit(warning)

            else:
                self._record(msg, name, "unconfirmed", why="hc returned an unexpected result", term=term)
            return
        why = None
        if isinstance(result, HcDown) and not result.sent:
            why = "waiting"
        elif isinstance(result, HcError):
            why = {"blocked": "blocked", "not_found": "gone", "finished": "gone",
                   "status_mismatch": "busy"}.get(result.kind)   # the idle guard refused: nothing was typed
            if why is None and _unsettled_refusal(result, term):
                why = "waiting"                      # nothing was typed: send it again once the output settles
        if why is None:
            detail = " ".join(str(result).split())[:200] or type(result).__name__
            self._record(msg, name, "unconfirmed", why=detail, term=term)
        elif _quiet_or_ready_note(msg):
            self._record(msg, name, "dropped", why="operator could not take it", term=term)
            if msg["meta"]["what"] == "quiet":
                self.quiet_since = None              # no retry loop on a refusal: a full grace again
        elif name == self.cfg.operator["name"]:
            self._record(msg, name, "queued", why=why)
        else:
            outcome = settle_refusal(self.log, self.box, ident, name, term, why)
            if outcome:
                self._emit_outcome(msg, name, outcome, self.box.outcome(ident, name)["why"])


def cmd_keeper(args):
    if not os.environ.get("HC_TERMINAL_ID"):
        print("the keeper runs only in an hc terminal")
        return
    try:
        team = read_team(args.state)
    except Problem as error:
        print(error)
        return
    if not team:
        print(f"no team.json in {args.state}")
        return
    Keeper(args.state, Hc(timeout=10, expect_core=team["core"]), emit=functools.partial(print, flush=True)).run()


def read_beat(state):
    """Return the keeper PID, version, terminal ID and age, or None without a valid beat."""
    directory = open_log(state).open_dir(create=False)
    if directory is None:
        return None
    try:
        try:
            fd = private_open("keeper.beat", os.O_RDONLY, fix_mode=False, dir_fd=directory)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            try:
                pid, version, terminal = stream.read(1024).split()
                return int(pid), version, terminal, time.time() - os.fstat(stream.fileno()).st_mtime
            except ValueError:
                return None
    finally:
        os.close(directory)


def _take_keeper_start(lock):
    deadline = time.monotonic() + 15
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise Problem("another command is starting the keeper", f"run {factory_command('status')}") from None
            time.sleep(0.1)


def _wait_for_beat(state, hc, terminal):
    begin = time.monotonic()
    next_poll = begin
    while True:
        beat = read_beat(state)
        if beat and beat[2] == terminal:
            return terminal
        now = time.monotonic()
        if now >= next_poll:
            try:
                finished = hc.get(terminal)["state"] == "finished"
            except HcError as error:
                if error.kind != "not_found":
                    raise
                raise Problem("the keeper did not start: terminal disappeared",
                              f"run {factory_command('status')}") from error
            if finished:
                lines = [line.strip() for line in hc.read(terminal).splitlines() if line.strip()]
                hc.rm(terminal)
                raise Problem(f"the keeper did not start: {lines[-1] if lines else 'terminal exited'}",
                              f"run {factory_command('status')}")
            next_poll = now + 1
        if now - begin >= KEEPER_START:
            return terminal
        time.sleep(0.1)


def keeper_argv(state):
    return [sys.executable, str(SCRIPT), "keeper", "--state", str(state)]


def ensure_keeper(cfg, state, hc, view, force=False):
    """Return this team's keeper terminal, starting it headless if it is missing or stale."""
    team = require_team(state)
    log = open_log(state)
    if not force and team.get("up") is not True and not log.read_box()[1].waking_pending(cfg.operator["name"]):
        return None
    directory = log.open_dir(create=False)
    if directory is None:
        raise Problem(f"no state directory: {state}", f"run {factory_command('up')}")
    with contextlib.ExitStack() as resources:
        resources.callback(os.close, directory)
        lock = private_open("keeper.start", os.O_CREAT | os.O_RDWR, dir_fd=directory)
        resources.callback(os.close, lock)
        _take_keeper_start(lock)
        records = hc.list(team["team"])
        view = View(records)  # the caller's view preceded acquisition of the start lock
        if view.keeper is not None:
            term = view.keeper["address"]
            beat = read_beat(state)
            if (beat and beat[2] == term and beat[3] <= BEAT_STALE
                    or time.time() - view.keeper["created_ms"] / 1000 < BEAT_STALE):
                return term
            try:
                records.append(hc.kill(term))
            except HcError as error:
                if error.kind == "finished":
                    records.append({**view.keeper, "state": "finished"})
                elif error.kind != "not_found":
                    raise
        for record in records:
            if record["labels"].get("factory.kind") == "keeper" and record["state"] == "finished":
                try:
                    hc.rm(record["address"])
                except HcError as error:
                    if error.kind != "not_found":
                        raise
        argv = keeper_argv(log.state)
        env = {"PATH": os.environ.get("PATH", "")}
        if "HC_BIN" in os.environ:
            env["HC_BIN"] = os.environ["HC_BIN"]
        labels = {"factory.team": team["team"], "factory.kind": "keeper", "factory.dir": str(log.state),
                  "factory.version": VERSION, "name": "keeper"}
        terminal = hc.run(argv, cwd=team["root"], env=env, labels=labels)["address"]
        return _wait_for_beat(log.state, hc, terminal)


def require_current_keeper(cfg, state, hc, view):
    """qa1_b_replace_cancel.md §3.6: a replacement (or a hold) is stored only once the keeper that serves the team
    runs this script's version. ensure_keeper returns any healthy keeper, and an older one serves for up to 30 s
    after an update. On a stopped team, check for an image still serving its last tick without starting a keeper.
    Raises Problem (nothing stored) otherwise."""
    check_status = f"run {factory_command('status')}"
    try:
        term = ensure_keeper(cfg, state, hc, view)
        if term is None:
            current = team_view(hc, team_key(cfg.root)).keeper
            term = current["address"] if current is not None else None
        if term is None:
            return
        beat = read_beat(state)
        keeper = hc.get(term) if beat is None or beat[2] != term else None
    except (Problem, HcDown, HcError, OSError, LogDamage) as error:
        if access := state_access_error(state, error):
            raise Problem("the keeper could not be checked", access) from error
        fix = error.fix if isinstance(error, Problem) else check_status
        raise Problem(f"the keeper could not be checked ({error})", fix) from error
    if keeper is not None:
        if keeper["state"] == "live" and time.time() - keeper["created_ms"] / 1000 < BEAT_STALE:
            raise Problem("the keeper is starting", "wait up to 30 s, then run this command again")
        raise Problem("the keeper's version could not be verified", check_status)
    if beat[1] != VERSION:
        raise Problem(f"the keeper still runs Factory {beat[1]}",
                      "it replaces itself within about 30 s; run this command again then")


# ================================================================ layout (launch_layout.md §5)

def new_id(prefix):
    return prefix + uuid.uuid4().hex


def _layout_tabs(doc):
    spaces = doc["spaces"]
    if not isinstance(spaces, list):
        raise TypeError("layout spaces must be a list")
    for space in spaces:
        if not isinstance(space["id"], str) or not isinstance(space["tabs"], list):
            raise TypeError("invalid layout space")
        for tab in space["tabs"]:
            if not isinstance(tab["id"], str) or tab["root"]["type"] == "block":
                raise TypeError("invalid layout tab")
            yield space, tab


def _pane_blocks(node):
    if not isinstance(node["id"], str) or not isinstance(node["type"], str):
        raise TypeError("invalid layout node")
    if node["type"] == "block":
        content = node["content"]
        if not isinstance(content, dict) or ("terminal" in content and not isinstance(content["terminal"], str)):
            raise TypeError("invalid pane content")
        yield node
        return
    children = node["children"]
    if not isinstance(children, list):
        raise TypeError("layout children must be a list")
    for child in children:
        yield from _pane_blocks(child)


def blocks(doc):
    """Map terminal IDs to their blocks anywhere in the layout."""
    return {terminal: block for _, tab in _layout_tabs(doc) for block in _pane_blocks(tab["root"])
            if (terminal := block["content"].get("terminal"))}


def where(doc, terminal):
    """The actual space and tab containing terminal, or None."""
    if terminal is None:
        return None
    for space, tab in _layout_tabs(doc):
        if any(block["content"].get("terminal") == terminal for block in _pane_blocks(tab["root"])):
            return space["id"], tab["id"]
    return None


def _tab_terminals(tab):
    return {term for block in _pane_blocks(tab["root"]) if (term := block["content"].get("terminal"))}


def resolve_tab(doc, layout, view, me):
    """Find the existing team tab before proposing a new one in the operator's space."""
    me_labels = me["labels"]
    operator_tab = me_labels.get("herdr.tab")
    members = view.member_terminals()
    if view.keeper:
        members.append(view.keeper)
    chosen, most = None, 0
    for space, tab in _layout_tabs(doc):
        ident = tab["id"]
        if ident == layout.get("tab"):
            chosen = space, tab
            break
        present = _tab_terminals(tab)
        if ident == operator_tab or me["address"] in present:
            continue
        count = sum(record["address"] in present or record["labels"].get("herdr.tab") == ident for record in members)
        if count > most:
            chosen, most = (space, tab), count
    if chosen:
        space, tab = chosen
        made = space["id"] == layout.get("space") and layout.get("made_space", False)
        return space["id"], tab["id"], made
    spaces = {space["id"]: space for space in doc["spaces"]}
    for ident in (me_labels.get("herdr.space"), layout.get("space")):
        if ident in spaces:
            return ident, new_id("tb"), ident == layout.get("space") and layout.get("made_space", False)
    return new_id("sp"), new_id("tb"), True


def add_panes(doc, space, tab, panes, keeper=None, *, folder=None):
    have = blocks(doc)
    area = next((area for area in doc["spaces"] if area["id"] == space), None)
    target = next((node for node in area["tabs"] if node["id"] == tab), None) if area else None
    for terminal, title in panes:
        if terminal in have:
            continue
        block = {"id": new_id("p"), "type": "block", "title": title, "content": {"terminal": terminal}}
        if target is None:
            if area is None:
                if folder is None:
                    raise KeyError(f"no layout space {space}")
                area = {"id": space, "name": "", "folder": str(folder), "tabs": []}
                doc["spaces"].append(area)
            target = {"id": tab, "name": "team", "root": {"id": new_id("s"), "type": "row", "children": []}}
            area["tabs"].append(target)
        root = target["root"]
        if root["type"] != "row":
            root = target["root"] = {"id": new_id("s"), "type": "row", "children": [root]}
        children = root["children"]
        columns = [i for i, child in enumerate(children)
                   if keeper is None or child["type"] != "block" or child["content"].get("terminal") != keeper]
        if terminal == keeper:
            block["size"] = {"weight": 0.4}
            children.append(block)
        elif len(columns) < 3:
            children.insert(columns[-1] + 1 if columns else 0, block)
        else:
            index = min(columns, key=lambda i: sum(1 for _ in _pane_blocks(children[i])))
            child = children[index]
            if child["type"] == "column":
                child["children"].append(block)
            else:
                children[index] = {"id": new_id("s"), "type": "column", "children": [child, block]}
        have[terminal] = block


def _remove_blocks(node, terminals, *, root=False):
    """Return the remaining node and whether a block was removed below it."""
    if node["type"] == "block":
        return (None, True) if node["content"].get("terminal") in terminals else (node, False)
    children, changed = [], False
    for child in node["children"]:
        kept, removed = _remove_blocks(child, terminals)
        if kept is not None:
            children.append(kept)
        changed |= removed
    if changed:
        if not root and len(children) < 2:
            return (children[0] if children else None), True
        node["children"] = children
    return node, changed


def remove_panes(doc, layout, terminals):
    terminals = {term for term in terminals if term is not None}
    for space, tab in list(_layout_tabs(doc)):
        root, _ = _remove_blocks(tab["root"], terminals, root=True)
        if tab["id"] != layout.get("tab") or any(_pane_blocks(root)):
            continue
        space["tabs"].remove(tab)
        if space["id"] == layout.get("space") and layout.get("made_space") and not space["tabs"]:
            doc["spaces"].remove(space)


def swap_terminal(doc, old, new):
    have = blocks(doc)
    if old not in have or new in have:
        return False
    have[old]["content"]["terminal"] = new
    return True


def name_operator_tab(doc, terminal, name, team_tab, previous):
    """Name the operator's own unnamed tab and restore the previous Factory name on handoff."""
    tabs = {tab["id"]: tab for _, tab in _layout_tabs(doc)}
    location = where(doc, terminal)
    target = tabs[location[1]] if location and location[1] != team_tab else None
    if target is not None and [block["content"].get("terminal") for block in _pane_blocks(target["root"])] != [terminal]:
        target = None
    changed = False
    if isinstance(previous, dict):
        old = tabs.get(previous.get("id")) if isinstance(previous.get("id"), str) else None
        old_name = previous.get("name")
        if old is not None and old_name and BADGE.sub("", old.get("name") or "") == old_name and old["id"] != team_tab:
            if location is None or location[1] == old["id"]:
                if target is None:
                    return previous, False
                changed = old_name != name
                old["name"] = name
                return {"id": old["id"], "name": name}, changed
            old["name"] = ""
            changed = True
    if target is not None and target.get("name", "") == "":
        target["name"] = name
        return {"id": target["id"], "name": name}, True
    return None, changed


def edit_layout(hc, change):
    """Apply a layout edit by compare-and-set, recomputing it after each conflict."""
    for attempt in range(1, CAS_TRIES + 1):
        try:
            value, version = hc.doc_get()
            doc = {"spaces": []} if value is None else value
            blocks(doc)  # validate the document before the callback can edit it
            if not change(doc):
                return None
        except (KeyError, TypeError, AttributeError):
            return "the herdr-app doc has an unexpected shape"
        except (HcDown, HcError) as error:
            return str(error)
        try:
            hc.doc_set(doc, version)
            return None
        except HcDown as error:
            return str(error)
        except HcError as error:
            if error.kind != "conflict":
                return str(error)
        if attempt < CAS_TRIES:
            time.sleep(0.05 * attempt)
    return "another client kept changing it"


def _place_team(cfg, state, hc, team, me, keeper, replacements):
    """Place headless team terminals and reuse blocks for replacements, after a successful CAS."""
    try:
        view = team_view(hc, team)
        layout = read_team(state).get("layout", {})
    except (Problem, HcDown, HcError) as error:
        print(f"layout not updated ({state_error(state, error)}): run {factory_command('up')} again to place the team",
              file=sys.stderr)
        return
    panes = {record["address"]: f"@{name}" for name in cfg.members if (record := view.terminal(name))}
    if keeper:
        panes[keeper] = "keeper"
    if not isinstance(layout, dict):
        layout = {}
    saved_layout, placed = None, {}

    def change(doc):
        nonlocal saved_layout, placed
        saved_layout, placed = None, {}
        swaps = dict(replacements)
        if layout.get("keeper") and keeper:
            swaps[layout["keeper"]] = keeper
        changed = [new for old, new in swaps.items() if new in panes and swap_terminal(doc, old, new)]
        space, tab, made = resolve_tab(doc, layout, view, me)
        have = blocks(doc)
        adds = [(terminal, title) for terminal, title in panes.items() if terminal not in have]
        if adds:
            add_panes(doc, space, tab, adds, keeper, folder=cfg.root)
            changed.extend(terminal for terminal, _ in adds)
        if any(area["id"] == space and target["id"] == tab for area, target in _layout_tabs(doc)):
            saved_layout = {"space": space, "tab": tab, "made_space": made}
            if keeper and where(doc, keeper):
                saved_layout["keeper"] = keeper
        named, renamed = name_operator_tab(doc, me["address"], cfg.operator["name"], tab, layout.get("operator_tab"))
        if named is not None or "operator_tab" in layout:
            if saved_layout is None:
                saved_layout = dict(layout)
            saved_layout.pop("operator_tab", None)
            if named is not None:
                saved_layout["operator_tab"] = named
        placed = {terminal: where(doc, terminal) for terminal in changed}
        return bool(changed) or renamed

    reason = edit_layout(hc, change)
    if reason is not None:
        print(f"layout not updated ({reason}): run {factory_command('up')} again to place the team", file=sys.stderr)
        return
    if saved_layout is not None and saved_layout != layout:
        try:
            update_team(state, layout=saved_layout)
        except (Problem, OSError, LogDamage, ValueError) as error:
            print(f"layout placed, but team.json was not updated: {state_error(state, error)}", file=sys.stderr)
    for terminal, (space, tab) in placed.items():
        try:
            hc.label(terminal, {"herdr.space": space, "herdr.tab": tab})
        except (HcDown, HcError) as error:
            print(f"warning: could not label the placed terminal {terminal}: {error}", file=sys.stderr)


def _unplace_team(state, hc, recorded, last, keeper):
    names = ", ".join(f"@{name}" for name in dict(recorded))
    close = f"close the panes of {names} in your client" if names else "close the keeper pane in your client"
    try:
        layout = read_team(state).get("layout", {})
    except (Problem, LogDamage, OSError) as error:
        print(f"layout not updated ({state_error(state, error)}): {close}", file=sys.stderr)
        return
    if not isinstance(layout, dict):
        layout = {}
    terminals = {term for _, term in recorded}
    if last:
        terminals.update((keeper, layout.get("keeper")))
    saved_layout = layout

    def change(doc):
        nonlocal saved_layout
        before = blocks(doc)
        tabs = list(_layout_tabs(doc))
        remove_panes(doc, layout, terminals)
        saved_layout = dict(layout)
        if saved_layout.get("keeper") not in blocks(doc):
            saved_layout.pop("keeper", None)
        after = list(_layout_tabs(doc))
        if not any(tab["id"] == layout.get("tab") for _, tab in after):
            saved_layout.pop("tab", None)
        if not any(space["id"] == layout.get("space") for space in doc["spaces"]):
            if "space" in saved_layout:
                saved_layout.pop("space")
                saved_layout["made_space"] = False
        return bool(terminals.intersection(before) or len(after) != len(tabs))

    reason = edit_layout(hc, change)
    if reason is not None:
        print(f"layout not updated ({reason}): {close}", file=sys.stderr)
    elif saved_layout != layout:
        try:
            update_team(state, layout=saved_layout)
        except (Problem, OSError, LogDamage, ValueError) as error:
            print(f"layout updated, but team.json was not updated: {state_error(state, error)}", file=sys.stderr)


def wait_outcomes(log, ident, recipients, offset, timeout=SAY_WAIT):
    """Follow only this message from its commit, without rereading the log prefix."""
    box = Box.for_message(log.path, ident, recipients, offset)
    deadline = time.monotonic() + timeout
    while True:
        records, offset = log.read(offset)
        box.apply(records)
        outcomes = {name: box.outcome(ident, name) for name in recipients}
        if all(record["o"] in FINAL or (record["o"] == "queued" and record["why"] != "waiting")
               for record in outcomes.values()):
            return outcomes
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return outcomes
        time.sleep(min(0.2, remaining))


def outcome_lines(outcomes, operator, sender):
    lines, missing = [], []
    for name, record in outcomes.items():
        outcome = record["o"]
        line = f"@{name}: {outcome_word(record)}"
        if outcome in ("unconfirmed", "dropped"):
            line += f" ({record['why']})"
            missing.append(f"@{name}")
        if name == operator and outcome == "queued" and record["why"] == "gone":
            line += ": operator not running; message queued"
        if outcome == "queued" and record["why"] == "held":
            line += (f": a cancel was requested for @{name}, which may still be finishing its turn; its messages"
                     f" wait until @{operator} releases it ({factory_command('release', name)})")
        if outcome == "queued" and record["why"] == "busy":
            line += (": Factory will deliver it when the operator's turn ends." if name == operator
                     else f": Factory will deliver it when @{name}'s turn ends.")
        lines.append(line)
    if missing:
        instruction = "Do not resend unless asked"
        if sender != operator:
            instruction += f"; tell @{operator}"
        lines.append(f"{', '.join(missing)} may not have it. {instruction}.")
    return lines, int(bool(missing))


def _target_problem(box, n, caller, operator, verb):
    """Why caller may not have message n replaced or dropped (qa1_b_replace_cancel.md §§3.4, 4), or None."""
    old = box.msgs.get(n)
    if old is None:
        return f"message {n} does not exist"
    if old.get("kind") != "say":
        what = "a brief" if old.get("kind") == "brief" else "a Factory note"
        return f"message {n} is {what}; only a message sent with say can be {verb}"
    if caller not in (old["from"], operator):
        action = {"replaced": "replace", "dropped": "drop"}[verb]
        return f"message {n} was sent by @{old['from']}; only @{old['from']} or @{operator} can {action} it"
    return None


def replace_problem(box, numbers, sender, operator, recipients):
    """Why sender may not replace these messages for these recipients (§3.4), or None."""
    for n in numbers:
        problem = _target_problem(box, n, sender, operator, "replaced")
        if problem:
            return problem
        if not set(box.msgs[n]["to"]) & set(recipients):
            return f"message {n} did not go to {', '.join('@' + r for r in recipients)}"
    return None


def drop_problem(box, numbers, caller, operator, target=None):
    """Why caller may not drop these messages (for target, when given) (§4), or None."""
    for n in numbers:
        problem = _target_problem(box, n, caller, operator, "dropped")
        if problem:
            return problem
        if target is not None and target not in box.msgs[n]["to"]:
            return f"message {n} did not go to @{target}"
    return None


def drop_lines(box, numbers, dropped, target=None):
    """drop's report, one line per named copy, from the refreshed box; and whether every one is now dropped."""
    lines, done = [], True
    for n in numbers:
        for r in [target] if target else box.msgs[n]["to"]:
            o = box.outcome(n, r)
            if (n, r) in dropped:
                state = "dropped"
            elif o["o"] == "dropped":
                state = f"already dropped ({o.get('why')})"
            elif o["o"] == "delivered":
                state = "already delivered"
            elif o["o"] == "sending":
                state = "being delivered: not stopped"
            elif o["o"] == "unconfirmed":
                state = "delivery unconfirmed"
            else:
                state = f"not dropped ({outcome_word(o)})"
            done = done and o["o"] == "dropped"
            lines.append(f"message {n} for @{r}: {state}")
    return lines, done


def _pane_team(args, refuse):
    if not os.environ.get("HC_TERMINAL_ID"):
        refuse("run up first")
    hc = Hc()
    try:
        cfg, state, me = resolve_team(args, hc)
    except Problem as error:
        refuse(state_access_error(None, error) or f"{error.what}; {error.fix}")
    except (HcDown, HcError) as error:
        refuse(str(error))
    except SystemExit:
        refuse("run up first")
    labels = me["labels"] if me else {}
    return hc, cfg, state, me, labels


def cmd_drop(args):
    """Drop the copies of chosen messages that are still waiting; nothing else changes (#244, §4)."""
    def refuse(reason):
        print(f"nothing dropped: {reason}", file=sys.stderr)
        sys.exit(2)

    hc, cfg, state, _, labels = _pane_team(args, refuse)
    caller = labels.get("factory.member")
    if (not labels.get("factory.team") or not labels.get("factory.dir")
            or labels.get("factory.kind") not in ("member", "operator") or not isinstance(caller, str) or not caller):
        refuse("run drop from the operator's pane or the sender's")
    operator, numbers = cfg.operator["name"], list(dict.fromkeys(args.ids))
    target = None if args.for_name is None else args.for_name.lstrip("@")
    if target == "":
        refuse("give a recipient name with --for")
    log = open_log(state)
    try:
        box = log.read_box()[1]
    except (LogDamage, OSError) as error:
        refuse(state_error(state, error))

    def check(fresh):
        return drop_problem(fresh, numbers, caller, operator, target)

    problem = check(box)
    if problem:
        refuse(problem)
    names = [target] if target else sorted({r for n in numbers for r in box.msgs[n]["to"]})
    try:
        dropped = log.drop_queued(box, names, why=f"dropped by @{caller}", ids=set(numbers), guard=(box, check))
    except (LogDamage, ValueError) as error:            # ValueError: judged again on the log under the lock
        refuse(str(error))
    except (NotStored, OSError) as error:
        print(f"the drop may be incomplete: {state_error(state, error)}. Check each copy before dropping again:",
              file=sys.stderr)
        with contextlib.suppress(LogDamage, OSError):
            box = log.read_box()[1]                  # else the box as drop_queued left it, its writes applied
        mine = f"dropped by @{caller}"
        lines, _ = drop_lines(box, numbers, {(n, r) for n in numbers for r in names
                                             if box.outcome(n, r).get("why") == mine}, target)
        print("\n".join(lines))
        for r in names:
            ids = ",".join(str(n) for n in numbers if r in box.msgs[n]["to"])
            print(f"@{r}: {factory_command('inbox', '--for', r, '--id', ids)}")
        sys.exit(1)
    lines, done = drop_lines(box, numbers, set(dropped), target)
    print("\n".join(lines))
    sys.exit(0 if done else 1)


def cmd_waive_reply(args):
    ident = args.id
    names = []
    target = None if args.for_name is None else args.for_name.lstrip("@")
    if target == "":
        stop_with("give a recipient name with --for")
    if not os.environ.get("HC_TERMINAL_ID"):
        stop_with("run waive-reply from the operator's pane or the requester's")
    try:
        cfg, state, me = resolve_team(args, Hc())
        labels = me["labels"] if me else {}
        caller = labels.get("factory.member")
        if (not labels.get("factory.team") or not labels.get("factory.dir") or not caller
                or labels.get("factory.kind") not in ("member", "operator")):
            stop_with("run waive-reply from the operator's pane or the requester's")
        log = open_log(state)
        with log.locked(exclusive=True) as directory:
            box = Box(log.path)
            log._refresh(box)
            msg = box.msgs.get(ident)
            if msg is None or not msg.get("needs_reply"):
                stop_with(f"message #{ident} is not a committed reply request")
            if caller not in (msg["from"], cfg.operator["name"]):
                stop_with(f"only {msg['from']} or the operator can waive replies to #{ident}")
            if target is not None and target not in msg["to"]:
                stop_with(f"message #{ident} was not addressed to {target}")
            names = [target] if target is not None else msg["to"]
            team = _read_team_file(log.state, directory)
            if not team:
                stop_with("team metadata is missing; run " + factory_command("up"))
            waived = team.setdefault("reply_waived", {})
            if any(ident not in waived.get(name, ()) for name in names):
                for name in names:
                    waived[name] = list(dict.fromkeys([*waived.get(name, ()), ident]))
                _write_team_file(directory, team)
    except Problem as error:
        stop_with(f"{error.what}; {error.fix}")
    except (HcDown, HcError, LogDamage) as error:
        stop_with(str(error))
    except OSError as error:
        print(f"Waiver of #{ident} could not be confirmed: {error}. Check before repeating.", file=sys.stderr)
        for name in names:
            print(factory_command("inbox", "--for", name, "--id", ident))
        sys.exit(1)
    for name in names:
        print(f"Reply no longer requested from {name} for #{ident}.")


def replaced_lines(box, ident, numbers, recipients):
    """say's report of each replaced message, per recipient, from the log as it is now (§3.4)."""
    lines = []
    for n in numbers:
        for r in box.msgs[n]["to"]:
            o = box.outcome(n, r)
            if r not in recipients:
                state = f"unchanged ({outcome_word(o)}); @{r} does not get message {ident}"
            elif o["o"] == "queued" or (o["o"] == "dropped" and o.get("why") == f"replaced by message {ident}"):
                state = "was still waiting; it will not be delivered"
            elif o["o"] == "sending":
                state = f"is being delivered and was not stopped; if it arrives, message {ident} says it replaces it"
            elif o["o"] == "delivered":
                state = f"already delivered; message {ident} tells @{r} it replaces it"
            elif o["o"] == "unconfirmed":
                state = f"delivery unconfirmed, it may have arrived; message {ident} tells @{r} it replaces it"
            else:
                state = f"was already dropped ({o.get('why')})"
            lines.append(f"message {n} for @{r}: {state}")
    return lines


def _say_payload(args, state, sender, is_member):
    if args.file is None:
        if args.message is None:
            raise ValueError("give a message or --file")
        if is_member:
            raise ValueError("members send with --file")
        text, recorded = args.message, None
    else:
        path = args.file
        recorded = path if os.path.isabs(path) else os.path.join(os.getcwd(), path)
        lexical = lexical_path(recorded)
        if (lexical is not None and pathlib.Path(lexical).parent == state / "messages" / sender
                and not MESSAGE_FILE.fullmatch(os.path.basename(lexical))):
            raise ValueError("use letters, digits and dashes in the draft name, plus a plain extension such as .md")
        try:
            text = pathlib.Path(path).read_bytes().decode("utf-8")
        except (OSError, ValueError) as error:
            raise ValueError(f"cannot read message file {path}: {error}") from error
    if not text.strip():
        raise ValueError("give a non-empty message")
    size = len(text.encode("utf-8"))
    if size > MAX_TEXT:
        raise ValueError(f"message is {size} bytes; the limit is {MAX_TEXT}. Write it to a file and send the path")
    return text, recorded


def cmd_say(args):
    def refuse(reason):
        print(f"nothing sent: {reason}", file=sys.stderr)
        sys.exit(2)

    hc, cfg, state, me, labels = _pane_team(args, refuse)
    if not labels.get("factory.team") or not labels.get("factory.dir"):
        refuse("run up first")
    kind = labels.get("factory.kind")
    if kind == "keeper":
        refuse("the keeper cannot send")
    sender = labels.get("factory.member")
    if kind not in ("member", "operator") or not isinstance(sender, str) or not sender:
        refuse("run up first")
    operator = cfg.operator["name"]
    if kind == "member":   # before anything else can refuse: a refused say still saves the session (§3)
        disabled = sender in cfg.disabled
        if sender not in cfg.members and not disabled:
            refuse(f"@{sender} is no longer in factory.toml")
        warning = record_session(cfg, state, sender, me["address"], model=labels.get("factory.model"),
                                 config_dir=labels.get("factory.claude_config_dir"))
        if warning:
            print(warning, file=sys.stderr)
        if disabled:
            refuse(disabled_note(sender))
    names = list(dict.fromkeys(name.lstrip("@") for name in re.findall(r"[^,\s]+", " ".join(args.to))))
    try:
        view = team_view(hc, labels["factory.team"])
    except (HcDown, HcError) as error:
        refuse(str(error))
    if names == ["all"]:
        names = [name for name in cfg.members if name != sender and view.terminal(name)]
        if not names:
            refuse("no other member is running")
    if not names:
        refuse("give a recipient")
    for name in names:
        if name in cfg.disabled:
            refuse(disabled_note(name))
        if name != operator and name not in cfg.members:
            refuse(f"@{name} is not on the team (members: {', '.join(cfg.members)})")
        if name == sender:
            refuse("choose another teammate as the recipient")
        if name != operator and view.state(name) == "not started":
            refuse(f"@{name} is not running" + (f"; ask @{operator} to start it" if kind == "member" else ""))
    try:
        text, recorded = _say_payload(args, state, sender, kind == "member")
    except ValueError as error:
        refuse(str(error))
    log = open_log(state)
    numbers, guard = list(dict.fromkeys(args.replaces or ())), None
    links = list(dict.fromkeys(args.reply_to or ()))
    if args.no_wake and (args.needs_reply or links or numbers):
        refuse("--no-wake cannot be combined with --needs-reply, --reply-to or --replaces")
    review = args.review_branch is not None or args.review_commit is not None
    if review:
        if problem := _review_problem(args.review_branch, args.review_commit):
            refuse(problem)
        if args.no_wake:
            refuse("--no-wake cannot be combined with --review-branch and --review-commit")
    if invalid := [ident for ident in (*numbers, *links) if ident < 1]:
        refuse(f"message {min(invalid)} does not exist")
    if numbers or links or args.needs_reply or args.no_wake or review:
        try:
            require_current_keeper(cfg, state, hc, view)
        except Problem as error:
            refuse(f"{error.what}; {error.fix}")
    if numbers or links:
        def check(box):
            if numbers and (problem := replace_problem(box, numbers, sender, operator, names)):
                return problem
            for ident in links:
                if problem := _reply_link_problem(box.msgs.get(ident), ident, sender, names):
                    return problem
            return None

        try:
            guard = (log.read_box()[1], check)
        except (LogDamage, OSError) as error:
            refuse(state_error(state, error))
    too_large = args.no_wake and len(text.encode("utf-8")) > BATCH_BYTES
    defer = args.no_wake and not too_large and operator in names
    waking = [name for name in names if not defer or name != operator]
    try:
        ident, offset, warning = log.add(sender, names, text, kind="say", file=recorded,
                                         replaces=numbers or None, guard=guard, needs_reply=args.needs_reply,
                                         no_wake=defer, reply_to=links or None,
                                         review_branch=args.review_branch, review_commit=args.review_commit)
    except (LogDamage, ValueError) as error:   # ValueError: a reference was judged on the log under the lock
        refuse(str(error))
    except NotStored as error:
        access = state_access_error(state, error)
        if error.partial:
            print(f"not stored, and the log may now need repair: {access or error.detail}."
                  " Do not resend; tell the operator.",
                  file=sys.stderr)
        else:
            retry = "" if access else " Check the disk, then send again."
            print(f"not stored: {access or error.detail}. Nothing will be delivered.{retry}", file=sys.stderr)
        sys.exit(2)
    except OSError as error:
        print(f"not confirmed stored: {state_error(state, error)}. Do not resend; check {factory_command('inbox')}.",
              file=sys.stderr)
        sys.exit(1)

    print(f"message {ident}", flush=True)
    if warning:
        print(f"warning: {warning}", file=sys.stderr)
    if too_large:
        print(f"--no-wake only defers a text of at most {BATCH_BYTES} bytes: message {ident} is sent as an ordinary message")
    elif args.no_wake:
        members = ", ".join(f"@{name}" for name in waking)
        if members:
            verb = "gets" if len(waking) == 1 else "get"
            print(f"--no-wake only defers the operator's copy: {members} {verb} message {ident} as an ordinary message")
    if defer:
        print(f"@{operator}: stored as an update; it is typed with the next ordinary message if it fits")
    if not waking:
        return
    timeout = SAY_WAIT
    try:
        if ensure_keeper(cfg, state, hc, view) is None:
            print(f"warning: the team is stopped. Message {ident} is stored and waits for {factory_command('up')}.",
                  file=sys.stderr)
            timeout = 0
    except (Problem, HcDown, HcError, LogDamage, OSError) as error:
        print(f"warning: the keeper could not be checked ({state_error(state, error)}). Message {ident} is stored."
              f" Run {factory_command('status')} to check delivery.", file=sys.stderr)
        timeout = 0
    try:
        outcomes = wait_outcomes(log, ident, waking, offset, timeout)
    except (LogDamage, OSError) as error:
        print(f"message {ident} is stored; its outcome could not be read: {state_error(state, error)}. Do not resend;"
              f" run {factory_command('inbox')}.",
              file=sys.stderr)
        sys.exit(1)
    lines, code = outcome_lines(outcomes, operator, sender)
    print("\n".join(lines))
    if numbers:
        try:
            print("\n".join(replaced_lines(log.read_box()[1], ident, numbers, names)))
        except (LogDamage, OSError) as error:
            print(f"message {ident} is stored; what it replaced could not be read: {state_error(state, error)}")
    sys.exit(code)


def cmd_inbox(args):
    """Print committed messages addressed to the selected recipient."""
    if args.ids is None and args.count < 1:
        print("give a positive number of messages", file=sys.stderr)
        sys.exit(2)
    try:
        cfg, state, caller = find_team(args)
        if state is None:
            raise Problem(f"no team state for {cfg.root}", f"run {factory_command('up')}")
        labels = caller.get("labels", {}) if caller else {}
        if args.for_name is not None:
            name = args.for_name.lstrip("@")
        else:
            member = labels.get("factory.member") if labels.get("factory.team") and labels.get("factory.dir") else None
            name = member or cfg.operator["name"]
        try:
            waived = read_team(state).get("reply_waived", {}).get(name, ())
        except Problem as error:
            waived = None
            print(f"reply status unavailable: {error.what}", file=sys.stderr)
        deferred = []
        rows = inbox_rows(open_log(state), name, args.count, ids=args.ids, waived=waived,
                          operator=cfg.operator["name"], deferred=deferred)
    except Problem as error:
        print(f"{error.what}. {error.fix}", file=sys.stderr)
        sys.exit(2)
    except (LogDamage, HcError, OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(2)
    found = {msg["id"] for msg, _ in rows}
    missing = {start for start, end in args.ids or () if start == end} - found
    if not rows and not missing:
        print(f"no messages for @{name}")
    for ident in sorted(missing):
        print(f"message {ident}: none for @{name}")
    for msg, outcome in rows:
        print(message_header(msg, name))
        for line in reply_lead(msg, name, None if name == cfg.operator["name"] else state,
                               request_open=outcome.get("reply_requested", False)):
            print(line)
        print(f"Outcome: {inbox_outcome(outcome)}")
        if line := outcome.get("reply"):
            print(line)
        for line in msg["text"].splitlines():
            print(f"    {line}")
    for line in deferred:
        print(line)



class Checker:
    """Answers 'can this member launch?' and caches what each harness reports."""

    def __init__(self, cfg):
        self.cfg, self.cache = cfg, {}

    def probe(self, key, fn):
        if key not in self.cache:
            try:
                self.cache[key] = fn()
            except Problem as p:
                self.cache[key] = p
        if isinstance(self.cache[key], Problem):
            raise self.cache[key]
        return self.cache[key]

    @staticmethod
    def git_read(root, *args, codes=(0,)):
        fix = "Check the repository and its worktree registrations before retrying."
        try:
            result = repo_git(root, *args)
        except (OSError, subprocess.SubprocessError) as error:
            raise Problem(f"could not inspect Git in {root}: {error}", fix) from error
        if result.returncode not in codes:
            detail = os.fsdecode(result.stderr).strip() or f"exit {result.returncode}"
            raise Problem(f"could not run git {args[0]} in {root}: {detail}", fix)
        return result

    def check_git_head(self):
        root = self.cfg.root
        result = self.git_read(root, "rev-parse", "--verify", "--quiet", "HEAD", codes=(0, 1, 128))
        if result.returncode:
            detail = os.fsdecode(result.stderr).strip()
            raise Problem(f"a worktree needs a git repository with a commit in {root}" + (f": {detail}" if detail else ""),
                          "Run `git init` and make a first commit, or remove `worktree` from this member.")

    @staticmethod
    def canonical_worktree(path):
        try:
            return pathlib.Path(path).resolve()
        except (OSError, RuntimeError) as error:
            raise Problem(f"could not resolve worktree path {path}: {error}",
                          "Inspect the path and its registration before retrying.") from error

    def worktrees(self):
        """Canonical path to (local branch, prunable), with the primary checkout first."""
        raw = self.git_read(self.cfg.root, "worktree", "list", "--porcelain", "-z").stdout
        out = {}
        for entry in raw.removesuffix(b"\0\0").split(b"\0\0"):
            header, *fields = entry.split(b"\0")
            path = pathlib.Path(os.fsdecode(header.removeprefix(b"worktree ")))
            if not header.startswith(b"worktree ") or not path.is_absolute():
                raise Problem(f"could not read Git's worktree registrations in {self.cfg.root}",
                              "Run `git worktree list` in the team checkout and inspect its output.")
            path = self.canonical_worktree(path)
            if path in out:
                raise Problem(f"ambiguous worktree registration for {path}",
                              "Inspect the worktree registrations and resolve the duplicate before retrying.")
            prefix = b"branch refs/heads/"
            branch = next((os.fsdecode(field[len(prefix):]) for field in fields if field.startswith(prefix)), None)
            prunable = any(field.split(b" ", 1)[0] == b"prunable" for field in fields)
            out[path] = branch, prunable
        return out

    def git_path(self, root, option):
        raw = self.git_read(root, "rev-parse", "--path-format=absolute", option).stdout
        path = pathlib.Path(os.fsdecode(raw.removesuffix(b"\n")))
        if not path.is_absolute():
            raise Problem(f"Git returned an invalid path for {option} in {root}",
                          "Inspect the repository and its worktree registrations before retrying.")
        return self.canonical_worktree(path)

    def check_worktree(self, p):
        """Validate a planned member checkout and return whether it already exists."""
        branch, configured = p["branch"], pathlib.Path(p["dir"])
        root = self.cfg.root
        self.probe("git", self.check_git_head)
        ref = self.git_read(root, "check-ref-format", "--branch", branch, codes=(0, 1, 128))
        if ref.returncode or ref.stdout.removesuffix(b"\n") != os.fsencode(branch):
            raise Problem(f"{branch!r} is not a branch name git accepts",
                          f"Change `user`, or this member's `worktree`, in {CONF}.")
        path = self.canonical_worktree(configured)
        trees = self.probe("worktrees", self.worktrees)
        if path == root or path == next(iter(trees)):
            raise Problem(f"the worktree path {configured} aliases the main checkout",
                          f"Choose a separate worktree path in {CONF}.")
        if path != configured:
            raise Problem(f"the worktree path {configured} is an alias for {path}",
                          f"Use the registered checkout path or change `worktree_dir` in {CONF}.")

        try:
            info = path.stat()
        except FileNotFoundError:
            info = None
        except OSError as error:
            raise Problem(f"could not inspect worktree path {path}: {error}",
                          "Inspect the path and its Git registration before retrying.") from error

        existing, current = path in trees, branch
        if existing:
            current, prunable = trees[path]
            if prunable or info is None or not stat.S_ISDIR(info.st_mode):
                raise Problem(f"stale worktree registration for {path}",
                              "Inspect the missing or stale checkout and its registration before retrying.")
            if current is None:
                raise Problem(f"the worktree {path} has a detached HEAD",
                              "Inspect its work and switch to an appropriate local branch before retrying.")
            if not p["reusable"] and current != branch:
                switch = shlex.join(["git", "-C", str(path), "switch", branch])
                raise Problem(f"the worktree {path} is on branch {current}, not {branch}",
                              f"Run `{switch}`, or change this member's `worktree` in {CONF}.")
            head = self.git_read(path, "symbolic-ref", "HEAD").stdout.removesuffix(b"\n")
            common = self.probe("git-common-dir", lambda: self.git_path(root, "--git-common-dir"))
            if (head != os.fsencode(f"refs/heads/{current}") or self.git_path(path, "--show-toplevel") != path
                    or self.git_path(path, "--git-common-dir") != common):
                raise Problem(f"the worktree {path} does not match its registration in {root}",
                              "Inspect the checkout and its Git registration before retrying.")
            if self.git_read(path, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", codes=(0, 1)).returncode:
                raise Problem(f"the worktree {path} has no checked-out commit on {current}",
                              "Inspect its work and switch to a local branch with a commit before retrying.")
        elif info is not None:
            raise Problem(f"the worktree path {path} exists but is not a checkout of this repository",
                          f"Inspect it with the owner, or set `worktree_dir` in {CONF}.")

        pin = self.cfg.members[p["name"]].get("worktree")
        for name, settings in (*self.cfg.members.items(), *self.cfg.disabled.items()):   # disabled: still reserved
            if name == p["name"] or not settings.get("worktree"):
                continue
            if isinstance(pin, str) and settings["worktree"] == pin:
                continue                         # two members explicitly share the same pinned checkout
            other = plan(self.cfg, name)
            if self.canonical_worktree(other["dir"]) == path or other["branch"] == current:
                raise Problem(f"worktree {path} on branch {current} conflicts with @{name}'s reserved"
                              f" worktree {other['dir']} for branch {other['branch']}",
                              f"Change `worktree` for one of them in {CONF}.")
        for other_path, (other_branch, _) in trees.items():
            if other_path != path and other_branch == current:
                raise Problem(f"the worktree branch {current} is already checked out in {other_path}",
                              f"Choose a separate branch for this member in {CONF}.")
        return existing

    def check(self, p):
        """-> member dict with a launch-ready model, or raises Problem."""
        harness, model, thinking = p["harness"], p["model"], p["thinking"]
        if not shutil.which(harness):
            raise Problem(f"{harness} is not installed (not on PATH)", TABLE[harness]["install"])
        if not model:
            raise Problem("no model set", f"Set `model` for this member in {CONF};"
                                          f" `{factory_command('harnesses')}` lists"
                                          " what this machine can use.")
        never = TABLE[harness].get("never", [])
        if thinking in never:
            raise Problem(f"thinking {thinking!r} is not allowed for {harness} (`never` in harnesses.toml)",
                          "Use a lower level such as high or xhigh.")
        if p.get("claude_config_dir") and not os.path.isdir(p["claude_config_dir"]):
            raise Problem(f"no Claude config directory at {p['claude_config_dir']}",
                          f"Log in once with `CLAUDE_CONFIG_DIR={p['claude_config_dir']} claude`, or fix"
                          f" claude_config_dir in {CONF}.")
        if p.get("branch"):
            self.check_worktree(p)
        p = dict(p)
        p["model"], levels = CODE[harness].model(self, model, harness)
        if levels is not None and thinking not in levels:
            ok = [lv for lv in levels if lv not in never]
            raise Problem(f"{harness} {p['model']} has no thinking level {thinking!r}", f"Use one of: {', '.join(ok)}.")
        return p


def check_all(cfg, plans):
    """-> (ready members, [(member, Problem)])."""
    generic = {"root", "ubuntu", "runner", "user", "admin", "ec2-user", "vscode", "codespace", "node"}
    if "user" not in cfg.team and cfg.user in generic and any(p["branch"] == f"{cfg.user}/{p['name']}" for p in plans):
        print(f"note: worktree branches will start with {cfg.user!r}, this machine's user name, which other people's"
              f" machines may share. Set `user` in {CONF}, e.g. user = \"peter\".", file=sys.stderr)
    checker, ready, problems = Checker(cfg), [], []
    for p in plans:
        try:
            ready.append(checker.check(p))
        except Problem as e:
            problems.append((p, e))
    return ready, problems


def checked(cfg, plans):
    """The plans, launch-ready. Exits 2, having started nothing, if any member fails the check."""
    ready, problems = check_all(cfg, plans)
    if problems:
        print_plan(plans)
        report_problems(problems)
        sys.exit(2)
    return ready


def report_problems(problems):
    print(f"\nCannot launch: {len(problems)} member(s) failed the check. Nothing was started.\n")
    for p, e in problems:
        print(f"- @{p['name']} ({p['role']}, {p['harness']} {p['model'] or '?'}, thinking {p['thinking']}):")
        print(f"    problem: {e.what}")
        print(f"    fix:     {e.fix}")
    print(f"\nFix these, or change the member in {CONF}, then run again.")


# ================================================================ harness code: one block per harness
# model(checker, model, harness) -> (launch-ready model id, its thinking levels or None); raises Problem
# argv(m, prompt_file, sess)     -> (native arguments, environment); sess is session_plan's dict or None



# ---- claude

def model_claude(checker, model, harness):
    bare, t = model.removeprefix("anthropic/"), TABLE["claude"]
    if not bare.startswith("claude-") and bare not in t["aliases"]:
        raise Problem(f"{model} is not a Claude model; Claude Code runs Claude models only",
                      "Use a Claude model, or set this member's harness to the one that serves this model.")
    if bare not in t["models"] and bare not in t["aliases"]:  # Claude Code has no listing; it rejects a bad id itself
        print(f"note: {bare} is not among the Claude models in harnesses.toml. Claude Code will say at launch if it"
              " does not exist.", file=sys.stderr)
    return bare, t["thinking"]


def argv_claude(m, prompt_file, sess):
    argv = ["--model", m["model"], "--effort", m["thinking"], "--append-system-prompt-file", str(prompt_file),
            "--name", m["name"], "--settings", str(prompt_file.with_suffix(".settings.json"))]
    env = {"CLAUDE_CONFIG_DIR": m["claude_config_dir"]} if m.get("claude_config_dir") else {}
    return argv + (sess["args"] if sess else []), env


# ---- codex
CODEX_SYSTEM_DIR = pathlib.Path("/etc/codex")


def codex_home():
    return pathlib.Path(os.environ.get("CODEX_HOME") or pathlib.Path.home() / ".codex").expanduser().absolute()


def codex_models():
    path = codex_home() / "models_cache.json"
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        raise Problem(f"no readable Codex model list at {path}", "Run `codex` once while logged in so it caches its models.")
    return {m["slug"]: [lv["effort"] for lv in m.get("supported_reasoning_levels", [])]
            for m in data.get("models", []) if m.get("slug") and m.get("visibility", "list") == "list"}


def model_codex(checker, model, harness):
    bare, models = model.removeprefix("openai/"), checker.probe("codex", codex_models)
    if bare not in models:
        raise Problem(f"Codex does not offer {bare}",
                      f"Codex lists: {', '.join(sorted(models))}. Pick one, or run `codex` to refresh its list.")
    return bare, models[bare]


def _codex_owner_launch_args(args):
    for i, arg in enumerate(args):
        flag, _, value = arg.partition("=")
        if flag in ("--profile", "--cd", "--worktree", "--remote") or flag.startswith(("-p", "-C")):
            return True
        if flag in ("-c", "--config"):
            override = value if "=" in arg else (args[i + 1] if i + 1 < len(args) else "")
        elif arg.startswith("-c"):
            override = arg[2:]
        else:
            continue
        key = override.partition("=")[0].partition(".")[0].strip().strip("\"'")
        if key in ("projects", "profile", "project_root_markers"):
            return True
    return False


def _codex_file_absent(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def _codex_config(path):
    try:
        with path.open("rb") as stream:
            return tomllib.load(stream)
    except FileNotFoundError:
        if _codex_file_absent(path):
            return {}
        raise       # a broken symlink also opens with ENOENT


def _codex_checkout_paths(directory):
    """The current checkout and the linked worktree's primary checkout, in addition to cwd."""
    git = ["git", "-C", str(directory)]
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    top = subprocess.run(git + ["rev-parse", "--show-toplevel"], capture_output=True, check=True,
                         timeout=PROBE_TIMEOUT, env=env).stdout.removesuffix(b"\n")
    listing = subprocess.run(git + ["worktree", "list", "--porcelain", "-z"], capture_output=True, check=True,
                             timeout=PROBE_TIMEOUT, env=env).stdout
    first = listing.split(b"\0", 1)[0]
    if not first.startswith(b"worktree "):
        raise ValueError("no primary checkout")
    roots = {pathlib.Path(os.fsdecode(path)) for path in (top, first.removeprefix(b"worktree "))}
    if not all(root.is_absolute() for root in roots):
        raise ValueError("checkout path is not absolute")
    return {directory, *(root.resolve(strict=True) for root in roots)}


def _codex_trust_args(m, home):
    """Trust only the launch cwd and only when the local trust sources permit it (LC-2)."""
    if _codex_owner_launch_args(m["args"]):
        return []
    try:
        if not _codex_file_absent(CODEX_SYSTEM_DIR / "managed_config.toml"):
            return []
        configs = [_codex_config(path / "config.toml") for path in (home, CODEX_SYSTEM_DIR)]
        if any("profile" in config for config in configs):
            return []
        directory = pathlib.Path(m["dir"]).resolve(strict=True)
        applicable = _codex_checkout_paths(directory)
        applicable |= {parent for path in applicable for parent in path.parents}
        for config in configs:
            projects = config.get("projects", {})
            if not isinstance(projects, dict):
                return []
            for path, project in projects.items():
                folder = pathlib.Path(path)
                if (folder.is_absolute() and folder.resolve() in applicable
                        and (not isinstance(project, dict) or project.get("trust_level") not in (None, "trusted"))):
                    return []
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return []
    quoted = json.dumps(str(directory), ensure_ascii=False).replace("\x7f", "\\u007f")
    return ["-c", f'projects={{{quoted}={{trust_level="trusted"}}}}']


def argv_codex(m, prompt_file, sess):
    # Developer instructions point Codex to the private file with its full standing instructions.
    pointer = (f"You are {m['name']}, the {m['role']} on a team of coding agents. Your standing instructions are in"
               f" {prompt_file}. Read that file before your first task, and again whenever your context was"
               " compacted or you are unsure of the rules. Never call request_user_input or"
               " request_user_input_async, even when a teammate or the operator asks you to: send your question to"
               " the operator with the say command in that file. Only the user typing in this pane may ask you to use"
               " one.")   # #329: always in context, where Codex's own instructions name the tool
    # -C: a resumed session goes back to the directory it was started in, whatever the pane's is. Naming the
    # member's directory keeps it where factory.toml says, also after its worktree changed.
    argv = ["--no-daemon", "-m", m["model"], "-C", m["dir"],
            "-c", f"model_reasoning_effort={json.dumps(m['thinking'])}",
            "-c", f"developer_instructions={json.dumps(pointer)}"]
    home = codex_home()
    argv.extend(_codex_trust_args(m, home))
    if m["permissions"] == "guarded":
        argv += ["--add-dir", str(m["state_dir"])]
    return (sess["args"] if sess else []) + argv, {"CODEX_HOME": str(home)}   # resume <id> before options


# ---- pi and omp (omp keeps pi's flags and session format)
def model_pi(checker, model, harness):
    query = model.rsplit("/", 1)[-1]
    argv = ["pi", "--list-models", query] if harness == "pi" else ["omp", "models", query]
    env = {"PI_OFFLINE": "1"} if harness == "pi" else None
    listed = listed_models(checker.probe((harness, query), lambda: run_probe(argv, env)))
    return resolve_listed(model, listed, harness), TABLE[harness]["thinking"]


OMP_CONFIG = SKILL / "omp-member.yml"   # paste.largeMenuThreshold: 0 (#316)


def argv_pi(m, prompt_file, sess):
    argv = ["--model", m["model"], "--thinking", m["thinking"], "--append-system-prompt", str(prompt_file)]
    argv += ["--name", m["name"]] if m["harness"] == "pi" else ["--config", str(OMP_CONFIG)]
    return argv + (sess["args"] if sess else []), {}


# ---- opencode (v2+)
def model_opencode(checker, model, harness):
    listed = listed_models(checker.probe("opencode-models", lambda: run_probe(["opencode", "models", "--standalone"])))
    return resolve_listed(model, listed, harness), None  # thinking is a per-model variant; OpenCode reports a bad one at start


def argv_opencode(m, prompt_file, sess):
    # Read model configuration from the terminal's environment. The shared server ignores a client's config.
    model = m["model"] + (f"#{m['thinking']}" if m["thinking"] != "default" else "")
    # An agent's own model beats the top-level one, so a user's default_agent with a model would win; the member
    # runs its own agent instead, which takes the thinking as `variant` (a `#level` suffix there is ignored).
    agent = {"mode": "primary", "model": m["model"]} | ({"variant": m["thinking"]} if m["thinking"] != "default" else {})
    config = {"model": model, "default_agent": "factory", "agent": {"factory": agent}}
    argv = ["--standalone"] + (sess["args"] if sess else [])
    return argv, {"OPENCODE_CONFIG_CONTENT": json.dumps(config)}


# ---- agy (Antigravity CLI)
def agy_effort(model):
    suffix = model.rsplit("-", 1)[-1]
    return suffix if suffix in TABLE["agy"]["thinking"] else None


def agy_choice(member):
    table = TABLE["agy"]
    model = member.get("model", table["default_model"])
    default = table["default_thinking"] if model in table["models"] else "default"
    return model, str(member.get("thinking") or agy_effort(model) or default)


# agy 1.5.18 answers "Please sign in" while any of these is set (an SSH login), even when it is signed in
# (@lead-dev's bisect on the real HOME, db85120). Its model list is read without them. A launch needs nothing:
# hc 0.1.20 already leaves these three out of every terminal it starts.
AGY_HIDDEN_ENV = ("SSH_CLIENT", "SSH_CONNECTION", "SSH_TTY")


def agy_models():
    return {line.partition("\t")[0] for line in run_probe(["agy", "models"], hide=AGY_HIDDEN_ENV).splitlines()
            if "\t" in line}


def model_agy(checker, model, harness):
    listed = checker.probe("agy-models", agy_models)
    levels = [lv for lv in TABLE["agy"]["thinking"] if f"{model}-{lv}" in listed]
    if model in listed:
        levels.append(agy_effort(model) or "default")
    if not levels:
        raise Problem(f"agy does not offer {model}", "Choose a model listed by `agy models`.")
    return model, levels


def argv_agy(m, prompt_file, sess):
    model = m["model"]
    if m["thinking"] != "default" and not agy_effort(model):
        model += "-" + m["thinking"]
    return ["--model", model] + (sess["args"] if sess else []), {}


Harness = collections.namedtuple("Harness", "model argv")
CODE = {
    "claude": Harness(model_claude, argv_claude),
    "codex": Harness(model_codex, argv_codex),
    "pi": Harness(model_pi, argv_pi),
    "omp": Harness(model_pi, argv_pi),
    "opencode": Harness(model_opencode, argv_opencode),
    "agy": Harness(model_agy, argv_agy),
}


def launch_argv(m, prompt_file, sess=None):
    """-> (native argv, env): the harness's own arguments with the session plan's, then what only a member's launch
    gets (#329), the member's permission level and any extra `args` from factory.toml."""
    table = TABLE[m["harness"]]
    argv, env = CODE[m["harness"]].argv(m, prompt_file, sess)
    permissions = list(table["permissions"][m["permissions"]])
    if m["harness"] == "agy":
        permissions = agy_trusted(permissions, m["dir"])
    member_only, args = member_args(table.get("member_args", []), m["args"])
    return argv + member_only + permissions + args, env


def member_args(extra, args):
    """-> (what a member's launch adds before its permission flags, the member's own args). extra is the harness's
    `member_args`, a flag and its values. When the member's args already pass that flag, in either spelling, the
    values join it there, so the harness gets the flag once (#329)."""
    spellings = {extra[0], re.sub(r"(?<=[a-z])(?=[A-Z])", "-", extra[0]).lower()} if extra else set()
    for at, arg in enumerate(args):         # exactly --disallowedTools or --disallowed-tools, as an option
        if arg == "--":
            break
        flag, equals, values = arg.partition("=")
        if flag in spellings:
            end = next((i for i in range(at + 1, len(args)) if args[i].startswith("-")), len(args))
            own = re.split(r"[,\s]+", values if equals else " ".join(args[at + 1:end]))
            missing = [value for value in extra[1:] if value not in own]
            if equals:          # --flag=a,b
                return [], args[:at] + [flag + "=" + ",".join(filter(None, [values, *missing]))] + args[at + 1:]
            return [], args[:at + 1] + missing + args[at + 1:]
    return list(extra), list(args)


def agy_trusted(args, folder):
    """agy trusts the member's own folder for this launch only, through the session-only --settings it already
    takes: LC-7 showed its trust dialog then does not appear and no trust list is written (spec §6.3: a launch
    argument that avoids the dialog, never accepting it into the global list). The dialog entry stays as the
    fallback."""
    out = list(args)
    at = out.index("--settings") if "--settings" in out else None
    settings = json.loads(out[at + 1]) if at is not None else {}
    settings["trustedWorkspaces"] = [str(folder)]
    value = json.dumps(settings, separators=(",", ":"))
    if at is None:
        out += ["--settings", value]
    else:
        out[at + 1] = value
    return out


# ================================================================ sessions (launch_layout.md §3)

SESSIONS = "sessions.jsonl"
SESSION_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")   # one argv item, never read as an option
SESSION_HOWS = ("env", "id", "dir", "new")
RESUME_ARGS = {"claude": lambda v: ["--resume", v], "codex": lambda v: ["resume", v],
               "agy": lambda v: ["--conversation", v], "opencode": lambda v: ["--session", v],
               "pi": lambda v: ["--session", v], "omp": lambda v: [f"--resume={v}"]}
FRESH_ARGS = {"claude": lambda v: ["--session-id", v], "opencode": lambda v: ["--session", v]}


def _session_entry(line):
    """A sessions.jsonl entry, or None for a damaged line."""
    try:
        e = json.loads(line, parse_constant=_reject_constant)
    except ValueError:
        return None
    if not isinstance(e, dict) or e.get("how") not in SESSION_HOWS \
            or not all(isinstance(e.get(k), str) for k in ("member", "harness", "term", "at")) \
            or not (e.get("model") is None or isinstance(e.get("model"), str)) \
            or not (e.get("claude_config_dir") is None or isinstance(e.get("claude_config_dir"), str)):
        return None
    value = e.get("value")
    if e["how"] == "new":
        return e if value is None else None
    if not isinstance(value, str):
        return None
    good = os.path.isabs(value) if e["how"] == "dir" else SESSION_VALUE.fullmatch(value)
    return e if good else None


def _read_sessions(fd):
    """(newest entry per member, damaged lines skipped, file exists, ends with a newline), relative to fd."""
    try:
        f = private_open(SESSIONS, os.O_RDONLY, fix_mode=False, dir_fd=fd)
    except FileNotFoundError:
        return {}, 0, False, True
    with os.fdopen(f, "rb") as handle:
        data = handle.read()
    newest, skipped = {}, 0
    for line in data.split(b"\n"):
        if line.strip():
            e = _session_entry(line)
            if e is None:
                skipped += 1
            else:
                newest[e["member"]] = e
    return newest, skipped, True, data.endswith(b"\n") or not data


def _sessions(state, decide=None):
    """The one reader and writer of sessions.jsonl, under the team lock: shared to read; exclusive to read, let
    decide(newest) return an entry or None, and append it in one write followed by fsync. A torn last line (a writer
    killed mid-write) gets its newline first. -> (newest entry per member, damaged lines skipped)."""
    with open_log(state).locked(exclusive=decide is not None) as fd:
        if fd is None:
            return {}, 0
        newest, skipped, existed, whole = _read_sessions(fd)
        entry = decide(newest) if decide else None
        if entry is None:
            return newest, skipped
        line = (b"" if whole else b"\n") + json.dumps(entry, separators=(",", ":")).encode() + b"\n"
        out = private_open(SESSIONS, os.O_WRONLY | os.O_APPEND | os.O_CREAT, dir_fd=fd)
        try:
            if os.write(out, line) != len(line):
                raise OSError(errno.EIO, f"short write to {pathlib.Path(state) / SESSIONS}")
            os.fsync(out)
        finally:
            os.close(out)
        if not existed:
            os.fsync(fd)   # the new file's directory entry
        return {**newest, entry["member"]: entry}, skipped


def saved_sessions(state):
    """(newest entry per member, how many damaged lines were skipped)."""
    return _sessions(state)


def sessions_writable(state):
    """down's check before it stops anyone: None, or why sessions.jsonl cannot be appended to and synced."""
    try:
        with open_log(state).locked(exclusive=True) as fd:
            out = private_open(SESSIONS, os.O_WRONLY | os.O_APPEND | os.O_CREAT, dir_fd=fd)
            try:
                os.fsync(out)
            finally:
                os.close(out)
    except (OSError, LogDamage, Problem) as error:
        return state_error(state, error)
    return None


def _member_model(m):
    return agy_choice(m)[0] if m["harness"] == "agy" else m.get("model")


def record_session(cfg, state, member, term, environ=os.environ, model=None, config_dir=None):
    """Called by say for a member: save the harness's session_env value when it should, with the model and Claude
    config directory its terminal was launched with (its factory.model and factory.claude_config_dir labels).
    -> a warning or None."""
    m = cfg.members.get(member) or cfg.disabled[member]
    harness, t = m["harness"], TABLE[m["harness"]]
    value = environ.get(t["session_env"]) if t.get("session_env") else None
    if not value or not SESSION_VALUE.fullmatch(value):
        return None
    follow = t.get("session_follow", True)

    def decide(newest):
        e = newest.get(member)
        if e is not None and e["term"] == term:
            if not follow and e["how"] == "env":
                return None    # once per launch: later captures from this terminal are ignored
            if follow and e["harness"] == harness and e["value"] == value:
                return None
        # the model this terminal was launched with, as up resolved it (an "openrouter/..." for a formation's
        # "openai/..."), so the next up's provider check compares like with like: its label, else its launch's
        # entry, else the formation's
        launched = model or (e["model"] if e is not None and e["term"] == term and e.get("model") else None)
        entry = {"member": member, "harness": harness, "model": launched or _member_model(m), "term": term,
                 "how": "env", "value": value, "at": utc_now()}
        where = config_dir or (e.get("claude_config_dir") if e is not None and e["term"] == term else None)
        return {**entry, "claude_config_dir": where} if where else entry
    try:
        _sessions(state, decide)
    except (OSError, LogDamage, Problem) as error:
        return f"warning: could not record your session: {state_error(state, error)}"
    return None


def launch_entry(state, m, term, how, value):
    """up's entry for a launch: "new" as soon as a fresh launch starts, so an older conversation is never resumed
    in its place; the assigned ID or folder once its brief is delivered. Never replaces an entry say made for this
    terminal, nor repeats one."""
    def decide(newest):
        e = newest.get(m["name"])
        if e is not None and e["term"] == term and (how == "new" or e["how"] == "env"
                                                     or (e["how"], e["value"]) == (how, value)):
            return None                              # never "new" after anything for this terminal (@architect-3)
        entry = {"member": m["name"], "harness": m["harness"], "model": m.get("model"), "term": term, "how": how,
                 "value": value, "at": utc_now()}
        return {**entry, "claude_config_dir": m["claude_config_dir"]} if m.get("claude_config_dir") else entry
    _sessions(state, decide)


def new_session_id(harness):
    """An ID for a conversation that does not exist yet, in the form the harness accepts: a UUID for Claude Code;
    for OpenCode "ses_" and 26 letters and digits (LC-4: a UUID is refused)."""
    if harness == "opencode":
        return "ses_" + "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(26))
    return str(uuid.uuid4())


def session_folder(state, m):
    return pathlib.Path(state) / "sessions" / f"{m['name']}-{m['harness']}"


def _provider(model):
    return model.split("/", 1)[0] if model and "/" in model else None


def compatible(entry, m):
    """Whether m may resume entry's conversation: same harness, a value, and a model resume_model allows (a model
    with no provider prefix does not tell, and is allowed)."""
    if entry is None or entry["harness"] != m["harness"] or entry["value"] is None:
        return False
    if entry.get("claude_config_dir") != m.get("claude_config_dir"):
        return False      # Claude Code keeps conversations in its config directory: --resume elsewhere exits 1
    if entry["how"] == "dir" and TABLE[m["harness"]].get("session") != "dir":
        return False      # --continue outside the member's own session folder would reopen another conversation
    if TABLE[m["harness"]].get("resume_model", "any") == "provider":
        a, b = _provider(entry.get("model")), _provider(m.get("model"))
        return a is None or b is None or a == b
    return True


def session_plan(m, state, entry, fresh):
    """{"args", "resume", "assigned", "notice"}: the session arguments for m's launch from its newest entry. A member
    that ran before with no entry at all gets its notice from the caller, which knows its finished record."""
    harness, t = m["harness"], TABLE[m["harness"]]
    sess = {"args": [], "resume": False, "assigned": None, "notice": None}
    if t.get("session") == "dir":
        folder = session_folder(state, m)
        sess["args"] = ["--session-dir", str(folder)] if harness == "pi" else [f"--session-dir={folder}"]
    if not fresh and compatible(entry, m):
        sess["resume"] = True
        sess["args"] += ["--continue"] if entry["how"] == "dir" else RESUME_ARGS[harness](entry["value"])
        return sess
    if entry is not None and not fresh:
        unrecorded = entry["value"] is None or entry["harness"] == harness and entry.get("model") == m.get("model")
        moved = entry["value"] is not None and entry.get("claude_config_dir") != m.get("claude_config_dir")
        sess["notice"] = (f"@{m['name']} starts fresh: its saved conversation is in the Claude config directory"
                          f" {entry.get('claude_config_dir') or '(default)'}" if moved
                          else f"@{m['name']} starts in a new conversation: none was recorded for it" if unrecorded
                          else f"@{m['name']} starts fresh: its saved conversation is for {entry['harness']}"
                               f" {entry.get('model')}")
    if t.get("session") == "id":
        sess["assigned"] = new_session_id(harness)
        sess["args"] += FRESH_ARGS[harness](sess["assigned"])
    return sess



# ================================================================ starting members (launch_layout.md §4)

def private_dir(parent_fd, name, shown):
    """name below parent_fd, created 0700 when missing, never through a symbolic link: its descriptor."""
    try:
        os.mkdir(name, 0o700, dir_fd=parent_fd)
    except FileExistsError:
        pass
    try:
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    except OSError as error:
        raise Problem(f"expected a private directory at {shown}, found a symbolic link or another file ({error})",
                      f"Remove {shown} and run the command again.") from error
    if stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
        os.fchmod(fd, 0o700)
    return fd


def write_private(dir_fd, name, text):
    fd = private_open(name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, dir_fd=dir_fd)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def merge_settings(base, extra):
    """base with the member's own `settings` from factory.toml on top: tables merge key by key, lists join, any other
    value of extra replaces base's."""
    out = dict(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge_settings(out[key], value)
        elif isinstance(value, list) and isinstance(out.get(key), list):
            out[key] = out[key] + value
        else:
            out[key] = value
    return out


def claude_settings(level, message_dir, extra=None):
    """Claude Code's launch settings for a v2 member (§7): say, inbox and drop run outside a sandbox the owner turned
    on, and at full the hc socket is reachable inside it. The last key skips the first bypassPermissions warning.
    extra: the member's own `settings`, merged on top."""
    script = ["python3", str(SCRIPT)]
    commands = [shlex.join([*script, command]) + " *" for command in ("say", "inbox", "drop", "waive-reply")]
    sandbox = {"excludedCommands": commands, "filesystem": {"allowWrite": [str(message_dir)]}}
    if level == "full":
        sock = os.environ.get("HC_TERMINAL_SOCKET")
        sandbox["network"] = ({"allowUnixSockets": [sock]} if sys.platform == "darwin" and sock
                              else {"allowAllUnixSockets": True})
    permissions = {"allow": [f"Bash({c})" for c in commands] + [f"Write(/{message_dir}/**)"],
                   "additionalDirectories": [str(message_dir)]}
    settings = {"promptSuggestionEnabled": False, "sandbox": sandbox, "skipDangerousModePermissionPrompt": True,
                "permissions": permissions}
    return json.dumps(merge_settings(settings, extra or {}), separators=(",", ":"))


def start_member(cfg, state, hc, m, operator, sess):
    """Start m's harness, by itself, in a new terminal (its worktree exists). -> the terminal record; raises Problem."""
    name, harness = m["name"], m["harness"]
    state = pathlib.Path(state)
    exe = shutil.which(harness)
    if exe is None:
        raise Problem(f"{harness} is not on PATH", TABLE[harness]["install"])
    message_dir = state / "messages" / name
    try:
        root = open_log(state).open_dir(create=True)
    except OSError as error:
        raise Problem(f"cannot open the state directory {state}: {error}", "Fix its permissions, then run up again.") from error
    opened = [root]
    try:
        messages = private_dir(root, "messages", state / "messages")
        opened.append(messages)
        opened.append(private_dir(messages, name, message_dir))
        if TABLE[harness].get("session") == "dir":
            sessions = private_dir(root, "sessions", state / "sessions")
            opened.append(sessions)
            folder = session_folder(state, m)
            opened.append(private_dir(sessions, folder.name, folder))
        prompt_file = state / f"{name}.md"
        m = {**m, "state_dir": state, "message_dir": message_dir, "instructions": prompt_file}
        try:
            write_private(root, prompt_file.name, member_prompt(m, operator, cfg))   # rewritten at every launch
            if harness == "claude":
                settings = claude_settings(m["permissions"], message_dir, m.get("settings"))
                write_private(root, f"{name}.settings.json", settings)
        except OSError as error:
            raise Problem(f"cannot write {prompt_file}: {error}", "Fix the state directory, then run up again.") from error
    finally:
        for fd in opened:
            os.close(fd)
    argv, env = launch_argv(m, prompt_file, sess)
    sess = sess or {"resume": False}
    labels = {"factory.team": team_key(cfg.root), "factory.kind": "member", "factory.member": name,
              "factory.dir": str(state), "name": "@" + name}
    if m.get("model"):
        labels["factory.model"] = m["model"]     # as resolved for this launch, for the sessions say records
    if m.get("claude_config_dir"):
        labels["factory.claude_config_dir"] = m["claude_config_dir"]
    fact = _launch_fact(m, state, sess)
    if fact is not None:
        how, value = fact
        labels["factory.launch"] = json.dumps({"how": how, "value": value, "fresh": not sess["resume"],
                                               "harness": harness, "model": m.get("model"),
                                               **({"claude_config_dir": m["claude_config_dir"]}
                                                  if m.get("claude_config_dir") else {})},
                                              separators=(",", ":"))
    try:
        return hc.run([exe, *argv], cwd=m["dir"], env={"PATH": os.environ.get("PATH", ""), **env}, labels=labels)
    except (HcError, HcDown) as error:
        raise Problem(f"hc could not start @{name}: {error}", "Check that hc runs (hc status), then run up again.")


def _last_line(hc, address):
    try:
        lines = [line.strip() for line in hc.read(address).splitlines() if line.strip()]
    except (HcError, HcDown):
        return ""
    return lines[-1] if lines else ""


OWNER_TRUST_PROMPT = "ask the owner to answer the trust prompt"


def await_ready(hc, started, timeout=LAUNCH_TIMEOUT, clock=time, ready=("idle",)):
    """started: {member: (its terminal record, its harness table)}. Polls every member every 0.5 s until each
    is settled or the deadline passes. -> {member: None when ready, else the reason it is not}. A launch waits for
    idle; brief --send also takes done, the state a real harness rests in after any turn."""
    deadline = clock.monotonic() + timeout
    outcome, answered, shown, words = {}, {name: set() for name in started}, {}, {}
    seen = {}                                        # the dialog each member showed at its last poll
    while True:
        for name, (record, profile) in started.items():
            if name in outcome:
                continue
            address = record["address"]
            try:
                t = hc.get(address)
                if t["state"] == "finished":
                    last = _last_line(hc, address)
                    code = t.get("exit_code")
                    how = (f"exited (code {code})" if code is not None else f"was stopped by signal {t['signal']}"
                           if t.get("signal") is not None else f"ended ({t.get('reason') or 'unknown'})")
                    outcome[name] = how + (f": {last}" if last else "")
                    continue
                word = words[name] = (t.get("status") or {}).get("state")
                if word == "working":
                    seen.pop(name, None)             # two observations of a dialog must be consecutive
                    continue
                screen = "".join(hc.read(address).split())
                dialogs = profile.get("dialogs", [])
                matching = [(text, keys) for text, keys in dialogs if "".join(text.split()) in screen]
                asked = next((d for d in matching if d[0] not in answered[name]), matching[0] if matching else None)
                shown[name] = asked and asked[0]
                if asked:
                    text, keys = asked
                    if not keys:
                        followup = profile.get("after_trust")
                        command = f"{followup} Then run" if followup else "run"
                        outcome[name] = (f"{OWNER_TRUST_PROMPT} in {address}. Do not press keys"
                                         f" there. After the owner answers, {command}"
                                         f" {factory_command('brief', '--send', name)}")
                    elif text not in answered[name] and seen.get(name) == text:
                        hc.keys(address, keys)       # on its second poll: a harness that just drew it may not read yet
                        answered[name].add(text)
                    seen[name] = text
                    continue
                seen.pop(name, None)
                if word in ready:
                    outcome[name] = None
            except (HcError, HcDown) as error:
                outcome[name] = f"could not be watched: {error}"
        if len(outcome) == len(started):
            return outcome
        if clock.monotonic() >= deadline:
            for name in started:
                if name not in outcome:
                    text = shown.get(name)
                    outcome[name] = (f'still asks "{text}" after the answer was sent' if text in answered[name]
                                     else f"not ready after {timeout:g} s ({words.get(name) or 'no status'})")
            return outcome
        clock.sleep(0.5)


# ================================================================ briefs

PUSH_PRECEDENCE = ("For pushing, an explicit rule in this project's `FACTORY.md` takes precedence over the"
                   " member's standing instructions. If the project gives no rule for a push, follow the standing"
                   " instructions. A project-wide push ban includes a developer's own assigned ticket branch.")


def member_prompt(m, operator, cfg, *, include_push_precedence=True):
    """Standing instructions for one member: templates/member-prompt.md, filled in with who it is, its role,
    where it works, and the rules that depend on that."""
    architect = m["role"] == "architect"            # #251, the owner: guided, never restricted
    if m["branch"]:
        reusable = m.get("reusable", False)
        worktree = f"You work in your own git worktree, `{m['dir']}`"
        if not reusable:
            worktree += f", on branch `{m['branch']}`"
        where = f"{worktree}. The main checkout is `{cfg.root}`, on branch `{cfg.main_branch}`."
        if architect:
            rules = [f"- Commit as you need, on `{m['branch']}` by default. Before a new task, bring it up to date"
                     f" with `git merge {cfg.main_branch}`. Stage only your own files, never `git add -A` or"
                     " `git add .`; harness sandboxes may expose unrelated placeholders. If a commit fails (for"
                     f" example your sandbox blocks git), tell {operator}."]
        elif m["role"] in DEVELOPER_ROLES:
            where += " Stay in your worktree."
            if reusable:
                handoff = (f"- For a new ticket, {operator} assigns the branch name and full base commit. In this"
                           " worktree, use `git status` to confirm no Git operation is in progress. Require successful,"
                           " empty output from `git status --porcelain=v1 --untracked-files=all --ignore-submodules=none`."
                           " Then run `git switch --no-track --no-overwrite-ignore -c <branch> <base-sha>` and verify"
                           " the branch and HEAD before writing. For a revision, verify the existing branch and expected"
                           " head and switch with the same clean-tree and ignored-file checks. If a check or switch fails,"
                           f" report the branch, HEAD and status to {operator} and leave the work in place.")
            else:
                handoff = (f"- Stay on your configured branch `{m['branch']}`. Tell {operator} if the ticket needs"
                           " a different branch.")
            rules = [
                handoff,
                ("- Commit small changes on the assigned branch and name the exact branch and head when you ask"
                 " for review. Stage only task files, never `git add -A` or `git add .`. If the sandbox blocks"
                 f" a commit, tell {operator} and agree who commits it for you."),
                ("- After review approval, you may push your own assigned ticket branch without force. If the"
                 " project uses pull requests, you may open its pull request against the integration branch"
                 " without asking again. Follow the project's review and check requirements. Never push main,"
                 f" the integration branch or anyone else's branch. Never force-push or merge. Send conflicts that"
                 f" need a merge to {operator}."),
            ]
        else:
            where += " Stay in your worktree and on your branch."
            rules = [f"- Commit your work on `{m['branch']}` as you go, in small commits with clear messages. That is the"
                     " only branch you commit to. Stage only task files, never `git add -A` or `git add .`;"
                     " harness sandboxes may expose unrelated placeholders. Never push, and never merge into or check out another branch:"
                     f" {operator} reviews your branch and merges it. Before a new task, bring your branch up to date"
                     f" with `git merge {cfg.main_branch}`. If a commit fails (for example your sandbox blocks git),"
                     f" tell {operator} or the teammate concerned and agree who commits it for you."]
    else:
        where = f"You work in `{cfg.root}`, the checkout you share with every teammate who has no worktree of their own."
        rules = ([f"- You may commit as you need. Other agents work in this checkout too, so stage only your own files,"
                  f" never `git add -A` or `git add .`, and tell {operator} what you committed."] if architect
                 else ["- Do not stage files. Never run `git commit`, `git merge` or `git push`."
                       f" {operator} stages only task files and commits."])
    if m["readonly"]:
        rules.append("- You are read-only: do not edit the project's files. You may read anything, build and run"
                     " tests. Write only scratch files outside the repo, or a document you are asked for.")
    if include_push_precedence:
        rules.insert(0, f"- {PUSH_PRECEDENCE}")
    text = (SKILL / "templates/member-prompt.md").read_text()
    for key, value in {"role_rules": cfg.roles[m["role"]][1], "name": m["name"], "role": m["role"], "operator": operator,
                       "draft_dir": str(m["message_dir"] or f"<state>/messages/{m['name']}"),
                       "draft": (shlex.quote(str(m["message_dir"])) if m["message_dir"]
                                 else f"<state>/messages/{m['name']}") + "/FILENAME",
                       "say": shlex.join(["python3", str(SCRIPT), "say"]),
                       "brief": str(cfg.brief_file), "where": where, "rules": "\n".join(rules),
                       "instructions": str(m["instructions"] or f"<state>/{m['name']}.md"),
                       "notes": str(SKILL / "references/notes.md")}.items():
        text = text.replace("{" + key + "}", value)
    return text.rstrip() + "\n" + member_context(m)


def member_context(m):
    """The files of the member's `context` in factory.toml, after its standing instructions: the owner's rules this
    member needs, given in place of a CLAUDE.md it does not load."""
    parts = []
    for path in m.get("context", []):
        try:
            parts.append(pathlib.Path(path).read_text(encoding="utf-8").strip())
        except OSError as error:
            raise SystemExit(f"@{m['name']}: cannot read its context file {path}: {error.strerror}")
    return "".join(f"\n{part}\n" for part in parts)


def render_team_brief(cfg, members, operator, closing=None):
    """The team brief as sent: a roster built from factory.toml now, then FACTORY.md, then the names."""
    L = cfg.operator
    trees = any(m["branch"] for m in members)
    out = ["# Team brief", "",
           f"We are a team of {len(members) + 1} agents, each in its own pane, working on the repo"
           f" `{cfg.root}`. This brief lives in `{BRIEF}` at its root.", "",
           PUSH_PRECEDENCE, "",
           "## Roles", "",
           "| Name | Agent | Role |" + (" Works in |" if trees else ""), "|---|---|---|" + ("---|" if trees else "")]
    operator_agent = ", ".join(x for x in (TABLE.get(L.get("harness"), {}).get("label", L.get("harness")),
                                       L.get("model"), L.get("thinking")) if x)
    out.append(f"| **{operator}** | {operator_agent} | {L.get('notes') or 'Operator.'} |"
               + (" the main checkout |" if trees else ""))
    for m in members:
        meta, _ = cfg.roles[m["role"]]
        if m.get("reusable"):
            where = f" worktree `{m['dir']}` |"
        elif m["branch"]:
            where = f" branch `{m['branch']}` in `{m['dir']}` |"
        else:
            where = " the main checkout |"
        out.append(f"| **{m['name']}** | {TABLE[m['harness']]['label']}, {m['model']}, {m['thinking']}"
                   f" | {m.get('notes') or meta['description']} |" + (where if trees else ""))
    if cfg.body:  # FACTORY.md without its own title and its notes to whoever edits it
        out += ["", re.sub(r"\A# .*\n+", "", re.sub(r"<!--.*?-->\n?", "", cfg.body, flags=re.S)).strip()]
    if trees:
        guidance = (f"To review a teammate's branch: `git diff {cfg.main_branch}...<branch>` shows its commits, from any"
                    " checkout. Run `git -C <its path> branch --show-current` to read the checked-out branch and"
                    " `git -C <its path> status` to see uncommitted changes. For committed work, name the branch and"
                    " exact commit in the review request. For ordinary uncommitted work in the shared checkout,"
                    " request review of the exact diff.")
        out += ["", "## Worktrees", "", guidance]
    names = ", ".join("`" + m["name"] + "`" for m in members)
    messaging = " Use the send command in your standing instructions to message one or more teammates."
    out += ["", "## Talking to each other", "",
            f"Each teammate's name is also their pane's title: {names}, and `{operator}` for the operator."
            + messaging,
            "", closing or "That is the whole team brief. No reply needed."]
    return "\n".join(out) + "\n"


def message_for(cfg, m, members, operator, closing=None):
    """What a member is sent: its standing instructions when its harness cannot hold them as a system prompt,
    then the team brief."""
    brief = render_team_brief(cfg, members, operator, closing)
    if TABLE[m["harness"]]["prompt"] == "file":
        return brief
    prompt = member_prompt(m, operator, cfg, include_push_precedence=False)
    return f"Your standing instructions, then the team brief.\n\n{prompt}\n{brief}"


# ================================================================ worktrees


SANDBOX_MOUNTS = (
    ".bash_profile", ".bashrc", ".gitconfig", ".gitmodules", ".idea", ".mcp.json", ".profile", ".ripgreprc", ".vscode",
    ".zprofile", ".zshrc", ".claude/.cc-writes/", ".claude/agents", ".claude/commands", ".claude/hooks",
    ".claude/launch.json", ".claude/loop.md", ".claude/output-styles", ".claude/routines", ".claude/scheduled_tasks.json",
    ".claude/settings.json", ".claude/settings.local.json", ".claude/skills", ".claude/workflows",
)  # Claude Code's Linux sandbox creates files at these paths, except for the directory ending in "/".
EXCLUDE_MARK = "# factory: Claude Code sandbox mount points"


def _project_owns(path):
    """Keep real files and links visible. Directories are handled by the directory exception."""
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True  # an inaccessible path might contain a real project file
    return not (stat.S_ISDIR(info.st_mode) or stat.S_ISCHR(info.st_mode)
                or stat.S_ISREG(info.st_mode) and not info.st_size)


def exclude_sandbox_mounts(root):
    """Append missing sandbox patterns to Git's shared exclude file and return its path if changed."""
    try:
        found = repo_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir", "--show-toplevel",
                         "--show-prefix")
    except FileNotFoundError:
        return None
    if found.returncode:
        return None  # no Git worktree
    parts = os.fsdecode(found.stdout).split("\n")
    if len(parts) != 4:
        raise OSError(f"Git's paths for {root} could not be read")
    common, top, prefix = parts[:3]
    path = pathlib.Path(common, "info", "exclude")
    if path.is_symlink():
        raise OSError(f"{path} is a symbolic link, and Factory does not write through one")

    listing = repo_git(top, "worktree", "list", "--porcelain", "-z")
    if listing.returncode:
        raise OSError(os.fsdecode(listing.stderr).strip() or f"git worktree list exit {listing.returncode}")
    worktrees = []
    for entry in listing.stdout.removesuffix(b"\0\0").split(b"\0\0"):
        header, *fields = entry.split(b"\0")
        if not header.startswith(b"worktree ") or not os.path.isabs(header[9:]):
            raise OSError(f"Git's worktrees for {root} could not be read")
        if b"bare" not in fields:
            worktrees.append(pathlib.Path(os.fsdecode(header[9:])))

    entries = []
    for base in dict.fromkeys(("", prefix)):
        anchored = "/" + re.sub(r"([\\*?\[])", r"\\\1", base)
        for name in SANDBOX_MOUNTS:
            relative = base + name
            if not any(_project_owns(worktree / relative) for worktree in worktrees):
                probe = None if name.endswith("/") else relative + "/factory-probe"
                entries.append((os.fsencode(anchored + name), probe))

    def missing(text):
        have = set(text.splitlines())
        return have, [(line, probe) for line, probe in entries
                      if not have & {line, line[1:], b"!" + line, b"!" + line[1:]}]

    try:
        todo = missing(path.read_bytes())[1]
    except FileNotFoundError:
        todo = entries
    if not todo:
        return None

    # Probe in an empty worktree so a project's symlinks and submodules cannot block unrelated paths.
    with tempfile.TemporaryDirectory() as empty:
        asked = repo_git(empty, "--git-dir", common, "--work-tree", empty, "check-ignore", "--no-index", "-z", "--stdin",
                         stdin=b"".join(os.fsencode(probe) + b"\0" for _, probe in todo if probe))
    if asked.returncode not in (0, 1):
        raise OSError(os.fsdecode(asked.stderr).strip() or f"git check-ignore exit {asked.returncode}")
    ignored = set(os.fsdecode(asked.stdout).split("\0"))
    path.parent.mkdir(exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o666)
    with os.fdopen(fd, "a+b") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        file.seek(0)
        old = file.read()
        have, todo = missing(old)
        marker = EXCLUDE_MARK.encode()
        add = [marker] if todo and marker not in have else []
        for line, probe in todo:
            add.append(line)
            if probe is not None and probe not in ignored:
                add.append(b"!" + line + b"/")
        if not add:
            return None
        separator = b"\n" if old and not old.endswith(b"\n") else b""
        file.write(separator + b"\n".join(add) + b"\n")
    return path


def ensure_worktree(cfg, m):
    """Recheck worktree identity at launch, then create the checkout if it is missing."""
    path = pathlib.Path(m["dir"])
    checker = Checker(cfg)
    try:
        if checker.check_worktree(m):
            return None
        known = checker.git_read(cfg.root, "rev-parse", "--verify", "--quiet", f"refs/heads/{m['branch']}",
                                 codes=(0, 1)).returncode == 0
        add = ["worktree", "add", str(path), m["branch"]] if known else [
            "worktree", "add", "-b", m["branch"], "--no-track", str(path),
        ]
        p = repo_git(cfg.root, *add, timeout=None)
    except Problem as error:
        return f"{error.what}. {error.fix}"
    except (OSError, subprocess.SubprocessError) as error:
        return f"could not create the worktree {path}: {error}"
    if p.returncode:
        return f"could not create the worktree {path}: {os.fsdecode(p.stderr).strip()}"
    print(f"created worktree {path} on branch {m['branch']}")


# ================================================================ commands

def cfg_of(args, require=True):
    return Config(pathlib.Path(args.cwd or os.getcwd()), require)


def disabled_note(name):
    return f"@{name} is disabled in {CONF} (`disabled = true`): it is not on the team until that line is removed"


def selected_names(cfg, names, off=False):
    """The named members, or every member of the team. off: a disabled member may be named too (down)."""
    names = [n.lstrip("@") for n in names] or list(cfg.members)
    if not off and (disabled := [n for n in names if n in cfg.disabled]):
        raise SystemExit(". ".join(disabled_note(n) for n in disabled) + ".")
    strangers = [n for n in names if n not in cfg.members and n not in cfg.disabled]
    if strangers:
        raise SystemExit(f"{', '.join(strangers)}: not a member in {CONF} (members: {', '.join(cfg.members)})."
                         f" To add a member, add its table to {CONF}.")
    return list(dict.fromkeys(names))


def selected(cfg, names):
    return [plan(cfg, n) for n in selected_names(cfg, names)]


def print_plan(plans, extra_col=None):
    rows = [("Member", "Role", "Harness", "Model", "Thinking", "Permissions") + ((extra_col[0],) if extra_col else ())]
    for p in plans:
        rows.append(("@" + p["name"], p["role"], p["harness"], p["model"] or "?", p["thinking"], p["permissions"])
                    + ((extra_col[1](p),) if extra_col else ()))
    print_table(rows)


def cmd_init(args):
    """Write what the project lacks: FACTORY.md and factory.toml.sample (shared), and this person's own factory.toml, copied
    from the project's sample. factory.toml goes in .gitignore. Nothing that exists is replaced."""
    root = find_root(pathlib.Path(args.cwd or os.getcwd()))

    def git(*a):  # -> exit status, or None without git
        try:
            return subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True)
        except OSError:
            return None
    top = git("rev-parse", "--show-toplevel")
    if top and top.stdout.strip() and not any((root / n).exists() for n in (CONF, BRIEF)):
        root = pathlib.Path(top.stdout.strip())  # the repo root, not a subdirectory
    refuse_dangling_links(root)
    for name, source in ((BRIEF, SKILL / "templates" / BRIEF), (SAMPLE, SKILL / "templates" / CONF), (CONF, root / SAMPLE)):
        if (root / name).exists():
            print(f"kept  {root / name}")
            continue
        (root / name).write_text(source.read_text())
        print(f"wrote {root / name}")
        user = tomllib.loads(source.read_text()).get("user") if name == CONF else None
        if user:  # the sample is shared; whose branches these are is not
            print(f"note: {SAMPLE} sets user = {user!r}, so your worktree branches start with it. Confirm that, or"
                  f" change `user` in {CONF}.")
    ignore = root / ".gitignore"
    lines = ignore.read_text().splitlines() if ignore.exists() else []
    rules = git("check-ignore", "-q", "--no-index", CONF)  # what the rules really do: 0 ignored, 1 not, else no repository
    if not (rules.returncode == 0 if rules and rules.returncode in (0, 1) else CONF in lines):  # a later `!factory.toml` undoes a line
        ignore.write_text("\n".join(lines + [CONF]) + "\n")
        print(f"added {CONF} to {ignore}: it is yours; {SAMPLE} is what the project shares")
    tracked = git("ls-files", "--error-unmatch", CONF)
    if tracked and tracked.returncode == 0:
        print(f"note: git already tracks {CONF}, and .gitignore does not change that. `git rm --cached {CONF}` stops it.")
    print(f"Edit {BRIEF} (project, workflow, where tasks are tracked) and {CONF} (your members), then run"
          f" `{factory_command('check')}`.")


def cmd_harnesses(args):
    """Report installed harnesses and probe models only for selected harnesses."""
    selected = set(args.names)
    if args.list_only and selected:
        stop_with("harnesses --list-only does not take harness names")
    if unknown := selected.difference(TABLE):
        stop_with(f"unknown harness: {', '.join(sorted(unknown))}. Choose from: {', '.join(HARNESSES)}.")
    cfg = None
    if not selected and not args.list_only:
        cfg = cfg_of(args, require=False)
        selected = {member["harness"] for member in cfg.members.values()}
        if harness := cfg.operator.get("harness"):
            selected.add(harness)
    checker = Checker(cfg)
    for h in HARNESSES:
        if args.names and h not in selected:
            continue
        if not shutil.which(h):
            print(f"{h:9} not installed. {TABLE[h]['install']}")
            continue
        if h not in selected:
            print(f"{h:9} installed (models not checked)")
            continue
        ok, missing, broken = [], [], None
        for model in TABLE[h]["models"]:
            try:
                ok.append(CODE[h].model(checker, model, h)[0])
            except Problem as e:
                if "has no model" in e.what or "does not offer" in e.what or "unknown Claude" in e.what:
                    missing.append(model)
                else:  # the harness itself could not answer; the same for every model
                    broken = e
                    break
        if broken:
            print(f"{h:9} installed, but could not list its models: {broken.what}\n{'':10}{broken.fix}")
            continue
        print(f"{h:9} available: {', '.join(ok) or 'none of the recommended models'}")
        if missing:
            print(f"{'':10}not configured: {', '.join(missing)}")
        if h == "codex":
            print(f"{'':10}Codex offers: {', '.join(sorted(checker.probe('codex', codex_models)))}")
        if h == "agy":
            print(f"{'':10}agy offers: {', '.join(sorted(checker.probe('agy-models', agy_models)))}")


def hc_check(environ=os.environ):
    """check's offline lines about hc (hc_client.md): its version, and draft_wait from its config. -> (lines, failed).
    A missing hc is reported and is not a failure; an hc too old or unreadable, or an unreadable config, is."""
    try:
        out = subprocess.run([HC, "--version"], capture_output=True, text=True, timeout=30, check=False)
    except FileNotFoundError:
        return [f"hc: not found ({HC}); install hc {'.'.join(map(str, HC_MIN))} or newer before up"], False
    except (OSError, subprocess.TimeoutExpired) as error:
        return [f"hc: {HC} --version failed: {error}"], True
    first = (out.stdout.strip().splitlines() or [""])[0] if out.returncode == 0 else ""
    found = re.fullmatch(r"hc ([0-9]+(?:\.[0-9]+)+)(?:[-+ ].*)?", first)
    if not found:
        return [f"hc: unrecognised version from {HC} --version: {(first or out.stderr.strip())[:200]!r}"], True
    version = tuple(map(int, found[1].split(".")))
    if version < HC_MIN:
        return [f"hc {found[1]} is too old: Factory needs {'.'.join(map(str, HC_MIN))} or newer"], True
    config = pathlib.Path(environ.get("XDG_CONFIG_HOME") or pathlib.Path.home() / ".config") / "herdr-core/config.toml"
    try:
        wait = tomllib.loads(config.read_text()).get("draft_wait", 60)
    except FileNotFoundError:
        wait = 60
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        return [f"hc {found[1]}; cannot read {config}: {error}"], True
    if type(wait) is not int:
        return [f"hc {found[1]}; draft_wait in {config} must be a whole number of seconds, not {wait!r}"], True
    wait = max(wait, 0)
    lines = [f"hc {found[1]}, draft_wait {wait} s"]
    if wait < 600:
        lines.append(f"warning: raise draft_wait to 600 or more in {config} so a report never lands in text you"
                     " are typing")
    return lines, False


def cmd_check(args):
    cfg = cfg_of(args)
    plans = selected(cfg, args.names)
    ready, problems = check_all(cfg, plans)
    ok = {p["name"]: p for p in ready}
    print_plan([ok.get(p["name"], p) for p in plans], ("Check", lambda p: "ok" if p["name"] in ok else "FAILED"))
    lines, hc_failed = hc_check()
    for line in lines:
        print(line)
    if problems:
        report_problems(problems)
    if problems or hc_failed:
        sys.exit(2)


# ================================================================ team commands
# launch_layout.md §§2, 6, 8 and cli_skill.md §2

def stop_with(reason, code=2):
    print(reason, file=sys.stderr)
    sys.exit(code)


def closings(operator):
    """The brief's last line: (ready, pickup, new conversation) (functional_spec.md §§6.4, 9.4)."""
    ready = (f"Send {operator} one line saying `ready` with the say command in your standing instructions,"
             " then wait for your task.")
    pickup = ("We are picking up where we left off. Check the tracker the brief above names, then send"
              f" {operator} a new one-line pickup report for this launch, even if you sent one before."
              " Say what you were doing and what you will do next. Send it with the"
              f" say command in your standing instructions. A reply in your own pane does not reach {operator}.")
    return ready, pickup, "You are starting in a new session and know nothing of the work so far. " + ready


def role_closing(m, closing):
    """The closing with the role's `on_start` step ahead of it: a role whose first duty at every launch is a setup
    (the scheduler's timers) would otherwise answer the closing's ready or pickup line and wait, skipping it."""
    step = m.get("on_start")
    return f"Before the report below, {step}. Put the result in that report. {closing}" if step else closing


def cancel_closings(operator):
    """The brief's last line for a held member (#244): (resumed, new conversation)."""
    cancelled = (f"Your earlier task was cancelled: do not continue it. Send {operator} a report for this launch with"
                 " the say command in your standing instructions: what you changed (files, commits, pushes), what is"
                 " unfinished, and any command still running. Then wait for new instructions. A reply in your own"
                 f" pane does not reach {operator}.")
    fresh = ("You are starting in a new session and know nothing of the work so far. The task this member was doing"
             " was cancelled: do not start it. Look at your worktree (its status, its recent commits) and send"
             f" {operator} a report with the say command in your standing instructions: what you find changed or"
             " unfinished. Then wait for new instructions.")
    return cancelled, fresh


def cancel_text(operator, reason, earlier):
    """The cancel notice (plan B §5.3), exactly."""
    lines = ["Your current task is cancelled. Stop it now and do not continue it."]
    if reason:
        lines.append(reason.rstrip("\n"))
    listed = ": " + _ids(earlier) if earlier else ""
    lines.append(f"Do not undo anything. Do not act on messages you received before this one{listed} unless"
                 f" {operator} repeats them.")
    lines.append(f"Send {operator} a report with the say command in your standing instructions: what you changed"
                 " (files, commits, pushes), what is unfinished, and any command you left running. Then wait for new"
                 " instructions.")
    return "\n".join(lines) + "\n"


def usage_account(config_dir=None):
    """An account as the status-line hook names it: the resolved Claude config directory, CLAUDE_CONFIG_DIR or
    ~/.claude when the team sets none (the members then inherit this process's environment)."""
    raw = config_dir or os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"
    return str(pathlib.Path(raw).expanduser().resolve())


def usage_reading(records, account):
    """The usage labels of the terminals on this account -> ({window: (resets_at, pct)}, newest backstop epoch).
    agent.usage is "<5h%>,<5h resets_at>,<7d%>,<7d resets_at>", rewritten only when a value changes, so labels carry
    no time: per window the greatest resets_at wins, then the highest pct, since usage only rises within a window."""
    windows, backstop = {}, None
    for record in records:
        labels = record["labels"]
        if labels.get("agent.usage_account") != account:
            continue
        fields = str(labels.get("agent.usage") or "").split(",")
        if len(fields) == 2 * len(USAGE_WINDOWS):
            for i, window in enumerate(USAGE_WINDOWS):
                pct, resets = fields[2 * i:2 * i + 2]
                if pct.isdigit() and resets.isdigit():
                    windows[window] = max(windows.get(window, (0, 0)), (int(resets), int(pct)))
        stamp = str(labels.get("agent.usage_stop") or "")
        if stamp.isdigit():
            backstop = max(backstop or 0, int(stamp))
    return windows, backstop


def usage_crossing(windows, backstop, limit, up_at, now):
    """What stops the team -> (window, pct, resets_at), or None. A window counts until it resets. The backstop (a
    StopFailure rate_limit, which carries no figures) counts when it came after the last up, with the latest reset
    known for the account, or none."""
    for window in USAGE_WINDOWS:
        resets, pct = windows.get(window, (0, 0))
        if resets > now and pct >= limit:
            return window, pct, resets
    if backstop is not None and isinstance(up_at, int) and backstop > up_at:
        known = [(resets, pct, window) for window, (resets, pct) in windows.items() if resets > now]
        if known:
            resets, pct, window = max(known)
            return window, pct, resets
        return "limit", None, None
    return None


def usage_stopped(record, account, now):
    """team.json's usage stop while it holds for this account: until its reset, or until up when none is known."""
    if not isinstance(record, dict) or record.get("account") != account:
        return None
    resets = record.get("resets_at")
    return record if not isinstance(resets, int) or resets > now else None


def usage_until(resets):
    if not isinstance(resets, int):
        return "an unknown time"
    day = time.strftime("%Y-%m-%d", time.localtime(resets))
    same = day == time.strftime("%Y-%m-%d")
    return time.strftime("%H:%M" if same else "%Y-%m-%d %H:%M", time.localtime(resets))


def usage_words(record):
    """"the 5h window at 91% until 13:50", or the backstop's words."""
    if record.get("pct") is None:
        return f"its usage limit (no figures; reset at {usage_until(record.get('resets_at'))})"
    return f"{record['pct']}% of the {record['window']} window (until {usage_until(record.get('resets_at'))})"


def usage_stop_text(operator, record):
    """The stop notice to every running member: a cancel notice (passes the hold) that asks for the work to be saved."""
    return (f"Your current task is cancelled: the team's account reached {usage_words(record)}. Stop it now and do not"
            " continue it. Do not undo anything and do not push.\n"
            "Commit your work in progress on your ticket branch, post its progress on your ticket as your role does,"
            f" then send {operator} a one-line report with the say command in your standing instructions: what is"
            " committed and what is unfinished. Then wait: Factory stops the team once its members are idle.\n")


def _operator_pane(hc, team, verb):
    """The team view, after checking this command runs in the operator's pane (as down does)."""
    try:
        view = team_view(hc, team)
    except (HcDown, HcError) as error:
        stop_with(f"hc is not reachable: {error}")
    if view.operator is None or view.operator["address"] != os.environ.get("HC_TERMINAL_ID"):
        stop_with(f"run {verb} from the operator's pane")
    return view


def _team_command(args, verb):
    if not os.environ.get("HC_TERMINAL_ID"):
        stop_with(f"run {verb} from the operator's pane")
    hc = Hc()
    try:
        cfg, state, _ = resolve_team(args, hc)
    except HcDown as error:
        stop_with(f"hc is not reachable: {error}")
    except Problem as error:
        stop_with(state_access_error(None, error) or f"{error.what}; {error.fix}")
    return hc, cfg, state, team_key(cfg.root)


def cmd_cancel(args):
    """Stop a member's turn, hold its queue and tell it to report and wait (#244, plan B §5.3)."""
    hc, cfg, state, team = _team_command(args, "cancel")
    name = args.name.lstrip("@")
    if name in cfg.disabled:
        stop_with(disabled_note(name))
    if name not in cfg.members:
        stop_with(f"@{name} is not on the team (members: {', '.join(cfg.members)})")
    lock = lifecycle_lock(state)
    try:
        sys.exit(_cancel(cfg, hc, team, state, name, args))
    finally:
        os.close(lock)


def _cancel(cfg, hc, team, state, name, args):
    operator = cfg.operator["name"]
    view = _operator_pane(hc, team, "cancel")
    record = view.terminal(name)
    if record is None or view.state(name) in ("gone", "not started"):
        stop_with(f"@{name} is not running; to hold its queue run {factory_command('down', name, '--cancel')}")
    reason = None
    if args.file is not None or args.reason is not None:
        try:
            reason, _ = _say_payload(types.SimpleNamespace(file=args.file, message=args.reason), state, operator, False)
        except ValueError as error:
            stop_with(str(error))
    log, lines, in_flight = open_log(state), [], []

    def capture(fresh):
        """Under the hold's own lock: the ordinary copies already claimed, which may still arrive (architect-2)."""
        in_flight.extend(m["id"] for m, _ in fresh.pending(name)
                         if not passes_hold(m) and fresh.outcome(m["id"], name)["o"] == "sending")

    try:
        require_current_keeper(cfg, state, hc, view)
    except Problem as error:
        stop_with(f"{error.what}; {error.fix}")
    try:
        hold_for_cancel(state, [name], guard=(log.read_box()[1], capture))
    except (Problem, LogDamage, OSError) as error:
        if access := state_access_error(state, error):
            stop_with(f"the hold could not be confirmed. {access}. Check {factory_command('status')} before retrying.", 1)
        stop_with(f"{error.what}; {error.fix}" if isinstance(error, Problem) else str(error))
    term = record["address"]
    try:
        record = hc.get(term)                        # after the hold: what decides the press (plan §5.3 step 3)
    except (HcError, HcDown) as error:
        record = {"status": None, "turn": None, "unread": True}
        lines.append(f"@{name}'s terminal could not be read ({error}); Factory pressed nothing")
    status = record.get("status") or {}
    state_word, turn = status.get("state"), record.get("turn")
    try:
        box = log.read_box()[1]
    except (LogDamage, OSError) as error:
        box = None
        lines.append(f"the log could not be read ({state_error(state, error)}); what reached @{name} is not listed")
    reached = sorted(ident for (ident, to), rec in (box.outcomes.items() if box else ())
                     if to == name and rec["o"] == "delivered" and rec.get("term") == term
                     and rec.get("turn") == turn and box.msgs[ident]["kind"] == "say"
                     and not passes_hold(box.msgs[ident])) if state_word == "working" else []
    stopped = state_word not in ("working", "blocked", None)   # None: the terminal could not be read
    if state_word == "working":
        try:
            outcome = hc.interrupt(term, 5).get("outcome")
            after = hc.get(term)
        except HcError as error:
            outcome, after = ("exited" if error.kind == "finished" else f"{error.kind}: {error.message}"), None
        except HcDown as error:
            outcome, after = f"hc is not reachable: {error}", None
        now = (after or {}).get("status") or {}
        if outcome == "exited":
            lines.append(f"@{name}: its harness exited; run {factory_command('up', name)}")
        elif (outcome not in ("still_working", "unknown") and after is not None and now.get("state") != "working"
              and isinstance(after.get("turn"), int) and isinstance(turn, int) and after["turn"] > turn):
            stopped = True
            lines.append(f"@{name}: its turn ended (stopped by cancel, or it finished as cancel pressed the stop key)")
        else:
            lines.append(f"@{name}: could not confirm its turn ended ({outcome})")
    elif state_word == "blocked":
        lines.append(f"@{name}: is blocked on a dialog; Factory pressed nothing. Answer or dismiss it in its pane")
    elif state_word is not None:
        lines.append(f"@{name}: was not working")
    elif not record.get("unread"):
        lines.append(f"@{name}: its state is not known yet; Factory pressed nothing")
    sent = False
    try:
        ident, offset, _ = log.add(operator, [name], cancel_text(operator, reason, reached), kind="say",
                                   meta={"what": "cancel"})
    except (NotStored, LogDamage) as error:
        lines.append(f"@{name} is held, but the cancel notice was not sent ({state_error(state, error)}). Run"
                     f" {factory_command('cancel', name)} again to send it")
    except OSError as error:
        lines.append(f"@{name} is held. A cancel notice may have reached it ({state_error(state, error)})."
                     " Before sending anything more,"
                     f" check {factory_command('inbox', '--for', name)} and its pane, or wait for its report")
    else:
        try:
            got = wait_outcomes(log, ident, [name], offset)[name]
        except (LogDamage, OSError) as error:
            got = {"o": "unconfirmed", "why": f"its outcome could not be read: {state_error(state, error)}"}
        if got["o"] == "dropped":
            lines.append(f"@{name} is held, but the cancel notice was not sent ({got.get('why')}). Run"
                         f" {factory_command('cancel', name)} again to send it")
        elif got["o"] == "unconfirmed":
            lines.append(f"@{name} is held. Cancel notice {ident} may have reached it ({got.get('why')}). Before"
                         f" sending anything more, check {factory_command('inbox', '--for', name)} and its pane, or"
                         " wait for its report")
        else:
            sent = True
            lines.append(f"cancel notice: message {ident} " + outcome_lines({name: got}, operator, operator)[0][0]
                         .split(": ", 1)[1])
    if reached:
        lines.append(f"reached @{name} during that turn, it may still act on them: {_ids(reached)}")
    if in_flight:
        lines.append(f"being delivered when the hold began, they may still arrive: {_ids(in_flight)}")
    with contextlib.suppress(LogDamage, OSError):
        box = log.read_box()[1]
    waiting = held_waiting(box, name) if box else []
    lines.append(f"held: {len(waiting)} messages waiting for @{name}" + (f" ({_ids(waiting)})" if waiting else "")
                 + "; nothing was dropped")
    lines.append(f"Factory undid nothing. Check {plan(cfg, name, state)['dir']} and for commands still running.")
    lines.append(f"when @{name} has reported: {factory_command('drop', 'N...')} for the ones to discard, then"
                 f" {factory_command('release', name)}")
    print("\n".join(lines))
    return 0 if stopped and sent else 1


def cmd_release(args):
    """End the hold of members after a cancel (#244, plan B §5.5)."""
    hc, cfg, state, team = _team_command(args, "release")
    names = list(dict.fromkeys(n.lstrip("@") for n in args.names))
    lock = lifecycle_lock(state)
    try:
        sys.exit(_release(cfg, hc, team, state, names, args.drop_queued))
    except (Problem, OSError, NotStored) as error:
        if access := state_access_error(state, error):
            stop_with(f"the release did not finish. {access}. Check {factory_command('status')} before retrying.", 1)
        raise
    finally:
        os.close(lock)


def _release(cfg, hc, team, state, names, drop):
    operator = cfg.operator["name"]
    view = _operator_pane(hc, team, "release")
    log = open_log(state)
    try:
        held, box = read_team(state).get("held") or {}, log.read_box()[1]
    except (Problem, LogDamage, OSError) as error:
        stop_with(state_error(state, error))
    for name in names:
        if name not in held:
            stop_with(f"@{name} is not held")
        if not drop and view.state(name) == "not started":
            stop_with(f"@{name} is stopped; released now, its {len(held_waiting(box, name))} waiting messages would"
                      f" be dropped. Run {factory_command('up', name)} first, or"
                      f" {factory_command('release', name, '--drop-queued')}")
    code = 0
    for name in names:
        if drop:
            code |= _release_dropping(log, state, view, name, operator)
            continue
        set_held(state, [name], False)
        try:
            ensure_keeper(cfg, state, hc, view)
        except (Problem, HcDown, HcError, OSError, LogDamage) as error:
            print(f"warning: @{name} was released. The keeper could not be checked ({state_error(state, error)}).",
                  file=sys.stderr)
        waiting = held_waiting(box, name)
        print(f"released @{name}: {len(waiting)} messages will be delivered in order ({_ids(waiting)})" if waiting
              else f"released @{name}: nothing was waiting")
    return code


def _release_dropping(log, state, view, name, operator):
    """release --drop-queued for one member: list, then drop exactly the listed copies, then release."""
    box = log.read_box()[1]
    ids = held_waiting(box, name)
    try:
        for ident in ids:
            msg = box.msgs[ident]
            first = (msg.get("text") or "").splitlines()[0][:80] if msg.get("text") else ""
            print(f"message {ident} from @{msg['from']} at {msg['at']}: {first}", flush=True)
    except OSError:
        return 1                                     # nothing listed, nothing dropped: the hold stays
    try:
        dropped = log.drop_queued(box, [name], why=f"dropped by @{operator}", ids=set(ids))
    except (LogDamage, NotStored, OSError) as error:
        with contextlib.suppress(LogDamage, OSError):
            box = log.read_box()[1]
        gone = [i for i in ids if box.outcome(i, name).get("why") == f"dropped by @{operator}"]
        print(f"@{name} stays held: the drop failed ({state_error(state, error)}); dropped so far:"
              f" {_ids(gone) or 'none'}")
        return 1
    done = [i for i, _ in dropped]
    if done:
        print(f"dropped: {_ids(done)}")
    for ident in (i for i in ids if i not in done):
        print(f"not dropped: #{ident} ({outcome_word(box.outcome(ident, name))})")
    stopped = view.state(name) == "not started"

    def keep(fresh):
        """For a stopped member, judged under the lock that clears the hold (lead-dev at 5acf7b5): a copy that
        arrived, or came back from a refused claim, would otherwise be dropped unseen by M1; so would one still
        being delivered, if its refusal comes later."""
        if not stopped:
            return None
        more = held_waiting(fresh, name)
        flying = [msg["id"] for msg, _ in fresh.pending(name)
                  if not passes_hold(msg) and fresh.outcome(msg["id"], name)["o"] == "sending"]
        if more:
            return (f"{len(more)} more messages are waiting ({_ids(more)}). Run"
                    f" {factory_command('release', name, '--drop-queued')} again, or {factory_command('up', name)}")
        if flying:
            return (f"{_ids(flying)} {'is' if len(flying) == 1 else 'are'} still being delivered. Run"
                    f" {factory_command('release', name, '--drop-queued')} again once settled, or"
                    f" {factory_command('up', name)}")
        return None

    try:
        set_held(state, [name], False, guard=(box, keep))
    except ValueError as error:
        print(f"@{name} stays held: {error}")
        return 1
    print(f"released @{name}")
    return 0


def check_operator(cfg, team, me, view):
    """up's refusals, read-only (launch_layout.md §2): exits 2 with the reason."""
    labels = me.get("labels") or {}
    if labels.get("factory.team") and labels["factory.team"] != team:
        stop_with(f"this pane is @{labels.get('factory.member')} of team {labels['factory.team']}; run up from a pane"
                  " that is not on a team")
    if labels.get("factory.team") == team and labels.get("factory.kind") in ("member", "keeper"):
        stop_with("run up from the operator's pane, not a member's")
    if me.get("status") is None:
        stop_with("this pane reports no agent status to hc (OSC 7501); see the harness notes in the docs")
    other = view.operator
    if other is not None and other["address"] != me["address"] and other.get("status") is not None:
        stop_with(f"@{other['labels'].get('factory.member')} is running in {other['address']}; use that pane")


def mark_operator(cfg, hc, team, me, view, state):
    """After preflight: any other live operator terminal of this team becomes operator-lost, then this one is the
    operator."""
    name = cfg.operator["name"]
    for record in hc.list(team):
        if (record["state"] == "live" and record["address"] != me["address"]
                and record["labels"].get("factory.kind") in ("operator", "operator-lost")):
            hc.label(record["address"], {"factory.kind": "operator-lost"})
    hc.label(me["address"], {"factory.team": team, "factory.kind": "operator", "factory.member": name,
                             "factory.dir": str(state), "name": "@" + name})


def lifecycle_lock(state):
    """Hold <state>/up.lock across up, down or a manual brief, including launch fact settlement. Returns its fd."""
    try:
        directory = open_log(state).open_dir(create=True)
        try:
            fd = private_open("up.lock", os.O_RDWR | os.O_CREAT, dir_fd=directory)
        finally:
            os.close(directory)
    except (OSError, Problem) as error:
        if access := state_access_error(state, error):
            stop_with(f"{access}. Nothing was changed.")
        stop_with(f"cannot open the lifecycle lock in {state}: {error}")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        stop_with("another up, down or brief --send is running for this team")
    except OSError as error:
        os.close(fd)
        if access := state_access_error(state, error):
            stop_with(f"{access}. Nothing was changed.")
        raise
    return fd


def try_lifecycle_lock(state):
    """lifecycle_lock for the keeper, which must never exit: the fd, or None while another up, down or brief holds
    the lock. Other failures raise."""
    directory = open_log(state).open_dir(create=True)
    try:
        fd = private_open("up.lock", os.O_RDWR | os.O_CREAT, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except OSError:
        os.close(fd)
        raise
    return fd


def end_cause(record):
    """Why a gone member's terminal stopped (launch_layout.md §8), and its last observed state or None."""
    reason = record.get("reason")
    cause = ("its harness ended" if record["state"] == "live"
             else f"exited (code {record.get('exit_code')})" if reason == "exited"
             else "was killed" if reason == "killed" else "hc stopped" if reason == "server_stop"
             else f"was lost ({reason})")
    return cause, (record.get("labels") or {}).get("factory.last")


def interrupted_line(name, record, box):
    """§8: why a gone member stopped, and the last message it got."""
    cause, word = end_cause(record)
    line = f"@{name} interrupted: {cause} " + (f"while {word}." if word else "(state unknown).")
    msg = box.last_to(name) if box is not None else None
    if msg:
        line += f" Last message to it: #{msg['id']} from @{msg['from']} at {msg['at']}."
    return line


def _launch_fact(m, state, sess):
    """The fact to settle for this launch, or None when it resumed by ID."""
    if sess.get("assigned"):
        return "id", sess["assigned"]
    if TABLE[m["harness"]].get("session") == "dir":
        return "dir", str(session_folder(state, m))
    return None if sess["resume"] else ("new", None)


def _valid_launch_fact(fact):
    if not isinstance(fact, dict) or "model" not in fact or "value" not in fact \
            or type(fact.get("fresh")) is not bool \
            or not isinstance(fact.get("harness"), str) \
            or not (fact.get("model") is None or isinstance(fact["model"], str)) \
            or not (fact.get("claude_config_dir") is None or isinstance(fact["claude_config_dir"], str)
                    and os.path.isabs(fact["claude_config_dir"])):
        return False
    how, value = fact.get("how"), fact.get("value")
    if how == "new":
        return value is None and fact["fresh"]
    if not isinstance(value, str):
        return False
    if how == "dir":
        return os.path.isabs(value)
    return how == "id" and bool(SESSION_VALUE.fullmatch(value))


def settle_launches(cfg, state, hc, view, box):
    """Save the launch facts owed by live or finished members. Return unsaved members and warning lines."""
    failed, warnings = {}, []
    briefed = box.briefed()
    for name in (*cfg.members, *cfg.disabled):       # a disabled member's conversation is kept too (#265)
        record = view.terminal(name) or view.finished(name)
        raw = record["labels"].get("factory.launch") if record else None
        if not raw:
            continue
        try:
            fact = json.loads(raw, parse_constant=_reject_constant)
        except (TypeError, ValueError):
            fact = None
        if not _valid_launch_fact(fact):
            warnings.append(f"@{name}: malformed factory.launch label on {record['address']}; left in place")
            continue
        member = {"name": name, "harness": fact["harness"], "model": fact["model"],
                  "claude_config_dir": fact.get("claude_config_dir")}
        address, how = record["address"], fact["how"]
        try:
            if fact["fresh"]:
                launch_entry(state, member, address, "new", None)
            if how != "new":
                if address not in briefed:
                    continue
                launch_entry(state, member, address, how, fact["value"])
        except (OSError, LogDamage, Problem) as error:
            failed[name] = state_error(state, error)
            continue
        try:
            hc.label(address, {"factory.launch": ""})
        except (HcDown, HcError) as error:
            warnings.append(f"@{name}: its conversation was saved, but the launch label could not be cleared: {error}")
    return failed, warnings


def _settle_current_launches(cfg, state, hc, team, log):
    try:
        view, box = team_view(hc, team), log.read_box()[1]
    except (HcDown, HcError, LogDamage, OSError) as error:
        print(f"warning: could not check for unsaved conversations: {error}", file=sys.stderr)
        return {}
    failed, warnings = settle_launches(cfg, state, hc, view, box)
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    return failed


def _warn_unsaved_launches(failed):
    for name, why in failed.items():
        print(f"warning: @{name}: its conversation could not be saved yet: {why}", file=sys.stderr)


def _busy_brief(outcome):
    return outcome["o"] == "queued" and outcome["why"] == "busy"


def wait_briefs(log, box, briefs, deadline, busy_deadline):
    """Follow {recipient: (id, expected terminal, first brief)} through one log cursor.

    A first brief seen busy gets the longer shared deadline. Keep following its sending and busy requeues.
    Return each final sample or its read error.
    """
    pending, results = dict(briefs), {}
    first = {(ident, name) for name, (ident, _, initial) in briefs.items() if initial}
    busy = {pair for pair in first if _busy_brief(box.outcome(*pair))}
    while pending:
        try:
            records, offset = log.read(box.offset)
            box.apply(records)
            box.offset = offset
        except (LogDamage, OSError) as error:
            results.update(dict.fromkeys(pending, error))
            break
        busy.update((rec["id"], rec["to"]) for rec in records if rec["t"] == "out" and _busy_brief(rec)
                    and (rec["id"], rec["to"]) in first)
        now = time.monotonic()
        next_deadline = busy_deadline
        for name, (ident, terminal, _) in list(pending.items()):
            outcome = box.outcome(ident, name)
            follows_busy = (ident, name) in busy
            limit = busy_deadline if follows_busy else deadline
            waiting = (outcome["o"] == "sending" and outcome["term"] == terminal
                       or outcome["o"] == "queued" and outcome["why"] == ("busy" if follows_busy else "waiting"))
            if waiting and now < limit:
                next_deadline = min(next_deadline, limit)
            else:
                results[name] = outcome
                del pending[name]
        if pending:
            time.sleep(min(0.2, next_deadline - now))
    return results


def _brief_lines(name, ident, outcome, terminal):
    """The lines up and brief --send print for one brief, and whether it is confirmed."""
    o = outcome["o"]
    if outcome.get("term") not in (None, terminal):
        return [f"@{name}: brief {ident} {outcome_word(outcome)} on {outcome['term']}, expected {terminal}. Run"
                f" {factory_command('status')}."], False
    if o == "delivered":
        return [f"@{name}: brief {ident} delivered"], True
    if o in ("sending", "queued"):
        why = f" ({outcome['why']})" if o == "queued" else ""
        return [f"@{name}: brief {ident} is still {o}{why}; the keeper delivers it when it can. Run"
                f" {factory_command('status')}."], False
    return [f"@{name}: brief {ident} {o} ({outcome.get('why')}): check @{name}'s pane, then run"
            f" {factory_command('brief', '--send', name)}"], False


def _pending_brief(box, name):
    for msg, _ in reversed(box.pending(name)):
        if msg["kind"] == "brief":
            return msg["id"]
    return None


def _pending_brief_line(box, name):
    if ident := _pending_brief(box, name):
        return f"@{name}: first brief {ident} is still {outcome_word(box.outcome(ident, name))}"
    return None


def _remove_record(hc, record):
    """A gone member's old record, once its new terminal exists: kill a live shell first, then rm."""
    for call in ((hc.kill,) if record["state"] == "live" else ()) + (hc.rm,):
        try:
            call(record["address"])
        except HcError as error:
            if error.kind not in ("not_found", "finished"):
                print(f"warning: could not remove {record['address']}: {error}", file=sys.stderr)
        except HcDown as error:
            print(f"warning: could not remove {record['address']}: {error}", file=sys.stderr)


def report_disabled_running(cfg, view):
    """up never stops a disabled member silently: it names each one that still runs, and the command (#265)."""
    for name in cfg.disabled:
        if view.terminal(name) is not None:
            print(f"@{name} is disabled in {CONF} but still running: stop it with {factory_command('down', name)}")


def cmd_up(args):
    cfg = cfg_of(args)
    names = selected_names(cfg, args.names)
    if not names and not cfg.disabled:
        raise SystemExit(f"no members in {CONF}; add one, then run `{factory_command('up')}`")
    if args.timeout <= 0:
        stop_with("--timeout must be a positive number of seconds")
    me_id = os.environ.get("HC_TERMINAL_ID")
    if not me_id:
        stop_with("run the operator inside an hc terminal, such as a rodeo pane")
    hc, team, operator = Hc(), team_key(cfg.root), cfg.operator["name"]
    if not names:                                    # every member is disabled: look, and start nothing (#265)
        try:
            report_disabled_running(cfg, team_view(hc, team))
        except (HcDown, HcError) as error:
            stop_with(f"hc is not reachable: {error}")
        stop_with(f"every member in {CONF} is disabled; nothing was started")
    try:
        state = state_for(cfg, hc)
    except HcDown as error:
        stop_with(f"hc is not reachable: {error}")
    except Problem as error:
        stop_with(f"{error.what}. Correct or clear that terminal's factory.dir label, then run"
                  f" {factory_command('up')} again.")
    hc.expect_core = hc.core
    lock = lifecycle_lock(state)
    try:
        _up(cfg, args, hc, team, operator, state, names, me_id)
    except (Problem, OSError, NotStored) as error:
        if access := state_access_error(state, error):
            stop_with(f"{access}. Check {factory_command('status')} before retrying up.", 3)
        raise
    finally:
        os.close(lock)


def _up(cfg, args, hc, team, operator, state, names, me_id):
    try:
        me, view = hc.get(me_id), team_view(hc, team)
    except (HcDown, HcError) as error:
        stop_with(f"hc is not reachable: {error}")
    check_operator(cfg, team, me, view)
    try:
        current = read_team(state)
    except Problem:
        current = None                               # unreadable: rebuilt below, after preflight
    if current and (current["team"] != team or current["core"] != hc.core or current["root"] != str(cfg.root)):
        stop_with(f"{state}/team.json belongs to another checkout or hc core; remove it, then run"
                  f" {factory_command('up')}")
    log = open_log(state)
    try:
        box = log.read_box()[1]
    except (LogDamage, OSError) as error:
        stop_with(f"the message log cannot be read: {state_error(state, error)}")
    unfinished = sorted({r["labels"].get("factory.member") for r in hc.list(team)
                         if r["labels"].get("factory.down") and r["labels"].get("factory.kind") == "member"}
                        & set(names))
    if unfinished:                                   # a stop not recorded yet: a replacement could get its messages
        stop_with("the last stop of " + ", ".join("@" + n for n in unfinished) + " was not recorded; run "
                  + factory_command("down", *unfinished) + " first")
    targets = [n for n in names if view.state(n) in ("not started", "gone")]
    running = [n for n in names if n not in targets]
    if running:
        print("already running: " + ", ".join("@" + n for n in running)
              + (" (--fresh starts only members that are not running)" if args.fresh else ""))
    report_disabled_running(cfg, view)
    plans = checked(cfg, [plan(cfg, n, state) for n in targets]) if targets else []
    usage = usage_stopped((current or {}).get("usage_stop"), cfg.account, time.time())
    if usage is not None and not usage.get("forced") and isinstance(usage.get("resets_at"), int):
        if not getattr(args, "force", False):
            stop_with(f"stopped for usage: {usage['account']} reached {usage_words(usage)}. Run"
                      f" {factory_command('up')} after that, or add --force to start now.")
        usage = {**usage, "forced": True}            # kept, so the keeper does not stop the team again
    elif usage is not None and not usage.get("forced"):
        print(f"warning: a usage stop on {usage['account']} has no known reset; starting anyway", file=sys.stderr)
        usage = None
    # Preflight passed: from here on up changes things.
    mark_operator(cfg, hc, team, me, view, state)
    facts = {"v": 1, "root": str(cfg.root), "team": team, "core": hc.core, "up": True, "up_at": int(time.time()),
             "usage_stop": usage}
    if current is None:                              # once more: one failed read must not erase a hold (#244)
        with contextlib.suppress(Problem):
            current = read_team(state)
    lost = []
    try:
        current = update_team(state, reset=current is None, lost=lost, **facts)
    except TeamUnreadable as error:                  # a read error proves no damage: leave the file as it is
        detail = state_access_error(state, error) or error.__cause__ or error
        print(f"{state}/team.json could not be read ({detail}); it was left as it is and no member"
              f" was started. Run {factory_command('up')} again", file=sys.stderr)
        sys.exit(3)
    if lost and box.msgs:                            # the operator's §9.6 exception: resume, but say so
        how = "could not be read and was rebuilt" if lost[0] == "malformed" else "was missing and was written again"
        print(f"warning: {state}/team.json {how}, so Factory cannot vouch that"
              f" {', '.join('@' + n for n in cfg.members)} {'is' if len(cfg.members) == 1 else 'are'} not held after"
              f" a cancel: any hold is gone and their waiting messages will be delivered. Check"
              f" {factory_command('status')} and their inboxes before assigning work.", file=sys.stderr)
    try:
        if excluded := exclude_sandbox_mounts(cfg.root):
            print(f"excluded Claude Code's sandbox mount points from git status in {excluded}")
    except (OSError, subprocess.SubprocessError) as error:
        print(f"warning: could not exclude Claude Code's sandbox mount points from git status ({error}); they may"
              " show as untracked files: never stage or delete them", file=sys.stderr)
    unsaved = _settle_current_launches(cfg, state, hc, team, log)
    failed, fixes = {}, {}                           # per-member launch failures and their recovery commands
    for name, why in unsaved.items():
        if name in targets:
            failed[name] = f"its conversation could not be saved ({why}); not restarted"
        else:
            _warn_unsaved_launches({name: why})
    was_live = [n for n in cfg.members if view.terminal(n) is not None and view.state(n) != "gone"]
    for m in plans:
        old = view.terminal(m["name"]) or view.finished(m["name"])
        if old is not None and view.state(m["name"]) == "gone":
            print(interrupted_line(m["name"], old, box))
    if not was_live:
        print("\n".join(pending_lines(state, operator)))
        try:
            rows, warnings = log.leftovers()
        except (LogDamage, OSError) as error:
            print(f"warning: leftover message files could not be checked: {state_error(state, error)}", file=sys.stderr)
        else:
            for line in format_leftovers(rows):
                print(line)
            for warning in warnings:
                print(f"warning: {warning}", file=sys.stderr)
    try:
        keeper = ensure_keeper(cfg, state, hc, view, force=True)   # also when every member runs: delivery comes back
    except (Problem, HcDown, HcError, OSError, LogDamage) as error:
        stop_with(f"the keeper could not be checked or started ({state_error(state, error)}). No member was started.", 3)
    if not plans:
        _place_team(cfg, state, hc, team, me, keeper, {})
        return
    replacements = {}
    for m in plans:
        if m["branch"] and m["name"] not in failed:
            err = ensure_worktree(cfg, m)
            if err:
                failed[m["name"]] = err
    newest, skipped = saved_sessions(state)
    if skipped:
        print(f"skipped {skipped} damaged entries in {state / SESSIONS}")
    starts = {}                                      # name -> (m, sess, record)

    def start(m, sess):
        try:
            record = start_member(cfg, state, hc, m, operator, sess)
        except Problem as error:
            failed[m["name"]] = state_access_error(state, error) or f"{error.what} ({error.fix})"
            return
        except OSError as error:
            if not (access := state_access_error(state, error)):
                raise
            failed[m["name"]] = access
            return
        if not sess["resume"]:                       # before its brief: a late one must not leave the old entry newest
            try:
                launch_entry(state, m, record["address"], "new", None)
            except (OSError, LogDamage, Problem) as error:
                _remove_record(hc, record)           # an unrecorded fresh launch could let an old conversation back
                failed[m["name"]] = f"its fresh launch could not be recorded ({state_error(state, error)}), so up stopped it"
                again = factory_command("up", m["name"], *(["--fresh"] if args.fresh else []))
                fixes[m["name"]] = f"fix {state / SESSIONS}, then {again}"
                return None
        starts[m["name"]] = (m, sess, record)
        how = "resumed" if sess["resume"] else "started"
        where = f", worktree {m['dir']}" if m["branch"] else ""
        print(f"{how} @{m['name']} ({m['role']}) on {m['harness']} {m['model']}, thinking {m['thinking']},"
              f" permissions {m['permissions']} in {record['address']}{where}")
        return record

    for m in plans:
        if m["name"] in failed:
            continue
        old = view.terminal(m["name"]) or view.finished(m["name"])
        entry = newest.get(m["name"])
        sess = session_plan(m, state, entry, args.fresh)
        if sess["notice"] is None and entry is None and old is not None and not args.fresh:
            sess["notice"] = f"@{m['name']} starts in a new conversation: none was recorded for it"
        if sess["notice"]:
            print(sess["notice"])
        record = start(m, sess)
        if record is not None and old is not None:
            replacements[old["address"]] = record["address"]
            _remove_record(hc, old)                  # the new terminal exists before the old record goes

    _place_team(cfg, state, hc, team, me, keeper, replacements)

    def ready_group(names_now):
        group = {n: (starts[n][2], TABLE[starts[n][0]["harness"]]) for n in names_now}
        return await_ready(hc, group, timeout=args.timeout) if group else {}

    launch_end = time.monotonic() + args.timeout
    ready = ready_group(list(starts))
    ended = ("exited", "was stopped", "ended")
    retry = [n for n, why in ready.items() if why and starts[n][1]["resume"] and why.startswith(ended)]
    replacements = {}
    for n in retry:
        m, _, record = starts.pop(n)
        print(f"@{n}: its saved conversation could not be resumed ({ready.pop(n)}); starting fresh")
        fresh = start(m, session_plan(m, state, None, True))
        if fresh is not None:
            replacements[record["address"]] = fresh["address"]
            _remove_record(hc, record)
    if replacements:
        _place_team(cfg, state, hc, team, me, keeper, replacements)
    ready.update(ready_group([n for n in retry if n in starts]))
    for n, why in ready.items():
        if why:
            failed[n] = why
    ready_text, pickup_text, fresh_text = closings(operator)
    cancelled_text, cancelled_fresh = cancel_closings(operator)
    try:
        held = read_team(state).get("held") or {}    # up holds the lifecycle lock: no cancel since preflight
    except Problem:
        held = (current or {}).get("held") or {}
    roster = [plan(cfg, n, state) for n in cfg.members]
    briefs = {}
    for n in [n for n in starts if ready.get(n) is None]:
        m, sess, _ = starts[n]
        ran_before = newest.get(n) is not None or view.terminal(n) is not None or view.finished(n) is not None
        closing = role_closing(m, pickup_text if sess["resume"] else fresh_text if ran_before else ready_text)
        if n in held:                                # #244: report and wait, never pick the task up again
            closing = cancelled_text if sess["resume"] else cancelled_fresh
        try:
            ident, _, warning = log.add(operator, [n], message_for(cfg, m, roster, operator, closing), kind="brief")
        except NotStored as error:
            failed[n] = f"its brief was not stored: {state_error(state, error)}"
            continue
        except LogDamage as error:
            failed[n], fixes[n] = f"its brief was not stored: {error}", f"repair the log, then {factory_command('up')}"
            continue
        except OSError as error:                     # the storage outcome is unknown: never a second brief
            failed[n] = f"its brief may be stored: {state_error(state, error)}"
            fixes[n] = f"{factory_command('inbox', '--for', n)}, and {factory_command('status')}"
            continue
        if warning:
            print(f"warning: brief {ident}: {warning}", file=sys.stderr)
        briefs[n] = (ident, starts[n][2]["address"], True)
    start_wait = time.monotonic()
    outcomes = wait_briefs(log, box, briefs, start_wait + SAY_WAIT, max(start_wait, launch_end) + SAY_WAIT)
    for n, (ident, terminal, _) in briefs.items():
        outcome = outcomes[n]
        if isinstance(outcome, Exception):
            failed[n] = f"brief {ident} is stored; its outcome could not be read ({state_error(state, outcome)})"
            fixes[n] = factory_command("status")
            continue
        lines, confirmed = _brief_lines(n, ident, outcome, terminal)
        print("\n".join(lines))
        if not confirmed:
            failed[n] = None                          # already reported above, including the recovery command
    _warn_unsaved_launches(_settle_current_launches(cfg, state, hc, team, log))
    joined = [starts[n][0] for n in briefs if n not in failed and starts[n][0]["name"] not in newest
              and view.terminal(n) is None and view.finished(n) is None]
    others = [n for n in was_live if n not in starts]
    if joined and others:
        news = "; ".join(f"{m['name']} ({m['role']}, {TABLE[m['harness']]['label']} {m['model']})" for m in joined)
        try:
            log.add(operator, others, f"Joined the team: {news}. No reply needed.")
        except (LogDamage, NotStored, OSError) as error:
            print(f"warning: the news of who joined was not stored: {state_error(state, error)}", file=sys.stderr)
    if starts:
        print(f"Read {SKILL / 'references' / 'leading.md'} before assigning the first task. "
              "A member may still be reading a delivered brief. "
              "Wait for each started member's ready or pickup report before assigning them work. "
              "End your turn while waiting.")
    held_started = [n for n in starts if n in held]
    if held_started:
        with contextlib.suppress(LogDamage, OSError):
            box = log.read_box()[1]
            for n in held_started:
                print(f"@{n} is held after a cancel: {len(held_waiting(box, n))} messages waiting. Read its report,"
                      f" then {factory_command('release', n)}.")
    if failed:
        ended += ("could not be watched",)
        for n, why in failed.items():
            if why is None:
                continue
            if why.startswith(OWNER_TRUST_PROMPT):     # the dialog report already gives its recovery command
                print(f"@{n} is not ready: {why}", file=sys.stderr)
                continue
            if n in fixes:
                fix = fixes[n]
            elif n in starts and not why.startswith(ended):
                fix = factory_command("brief", "--send", n)              # it runs; it has no confirmed brief
            else:
                fix = factory_command("up", n)
            print(f"@{n} is not ready: {why}. Then run: {fix}", file=sys.stderr)
        sys.exit(3)


def cmd_down(args):
    hc, cfg, state, team = _team_command(args, "down")
    names = selected_names(cfg, args.names, off=True)
    lock = lifecycle_lock(state)
    try:
        if getattr(args, "cancel", False):           # #244: hold first, so nothing ordinary reaches them later
            view = _operator_pane(hc, team, "down")
            try:
                require_current_keeper(cfg, state, hc, view)
            except Problem as error:
                stop_with(f"{error.what}; {error.fix}")
            try:
                hold_for_cancel(state, names)
            except (Problem, LogDamage, OSError) as error:
                if access := state_access_error(state, error):
                    stop_with(f"the holds could not be confirmed. {access}. Check {factory_command('status')}"
                              " before retrying.", 1)
                stop_with(f"{error.what}; {error.fix}" if isinstance(error, Problem) else str(error))
        code = _down(cfg, hc, team, state, names)
        if getattr(args, "cancel", False):           # held first, so one not stopped is held while running
            with contextlib.suppress(HcDown, HcError):
                after = team_view(hc, team)
                for name in names:
                    if after.terminal(name) is not None:
                        print(f"@{name} was not stopped and is held: {factory_command('release', name)}")
        sys.exit(code)
    finally:
        os.close(lock)


def _stop(hc, log, state, name, record):
    """factory.down and the kill, then the stop record (launch_layout.md §6). The terminal record stays until the
    queue sweep has run: while it carries factory.down, up will not replace the member. -> whether it is recorded."""
    address = record["address"]
    try:
        hc.label(address, {"factory.down": "1"})      # before the kill: the keeper drops, not requeues
        if record["state"] == "live":
            hc.kill(address)
    except HcError as error:
        if error.kind != "finished":
            print(f"@{name} ({address}) could not be stopped: {error}")
            return False
    except HcDown as error:
        print(f"@{name} ({address}) could not be stopped: {error}")
        return False
    try:
        mark_stopped(state, [address], log.read_box()[1])
    except (Problem, ValueError, OSError, LogDamage) as error:
        print(f"@{name} stopped, but the stop could not be recorded ({state_error(state, error)});"
              f" its record {address} is kept."
              f" Run {factory_command('down', name)} again.")
        return False
    return True


def _down(cfg, hc, team, state, names, by_keeper=False):
    """by_keeper: the keeper's usage stop, which holds the lifecycle lock without the operator's pane. It leaves the
    keeper's own pane to the operator: the keeper exits once the team is marked down."""
    try:
        records = hc.list(team)
    except (HcDown, HcError) as error:
        stop_with(f"hc is not reachable: {error}")
    view = View(records)
    if not by_keeper and (view.operator is None or view.operator["address"] != os.environ["HC_TERMINAL_ID"]):
        stop_with("run down from the operator's pane")
    problem = sessions_writable(state)
    if problem:
        print(f"sessions cannot be saved ({problem}): members left running")
        return 1
    log, code, stopped, recorded = open_log(state), 0, {}, []
    try:
        box = log.read_box()[1]
    except (LogDamage, OSError) as error:
        print(f"sessions cannot be saved ({state_error(state, error)}): members left running")
        return 1
    prior_drops = {pair for pair, outcome in box.outcomes.items()
                   if pair[1] in names and outcome["o"] == "dropped"}
    unsaved, warnings = settle_launches(cfg, state, hc, view, box)
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    for name in names:
        if name in unsaved:
            kept = f"@{name} left running" if view.terminal(name) else f"@{name}'s record kept"
            print(f"sessions cannot be saved ({unsaved[name]}): {kept}")
            code = 1
            continue
        current = view.terminal(name) or view.finished(name)
        earlier = [r for r in records if r["state"] == "finished" and r["labels"].get("factory.down")
                   and r["labels"].get("factory.kind") == "member" and r["labels"].get("factory.member") == name]
        if current is None and not earlier:
            print(f"@{name} was not running")
            continue
        word = view.state(name) if current is not None else "stopped"
        for record in [r for r in (current, *earlier) if r is not None]:   # an earlier down's unfinished stop too
            if _stop(hc, log, state, name, record):
                stopped[name] = word
                recorded.append((name, record["address"]))
            else:
                code = 1
    if stopped:
        try:
            box = log.read_box()[1]
            log.drop_queued(box, list(stopped), why="stopped by down", keep_held=True)
            log.refresh(box)
            # The keeper can drop a copy after the stop is recorded and before this sweep.
            queued = collections.Counter(name for (ident, name), outcome in box.outcomes.items()
                                         if name in stopped and (ident, name) not in prior_drops
                                         and outcome["o"] == "dropped" and outcome["why"] == "stopped by down")
            held = (read_team(state).get("held") or {})
            kept = {n: len(held_waiting(box, n)) for n in stopped if n in held}
        except (LogDamage, OSError, NotStored, Problem) as error:
            print(f"could not finish dropping queued messages to the stopped members ({state_error(state, error)});"
                  " their records are kept."
                  f" Run {factory_command('down', *stopped)} again.")
            return 1
        for name, word in stopped.items():
            if name in kept:                         # a hold always keeps the queue (#244)
                print(f"stopped @{name} (was {word}); {kept[name]} queued messages held"
                      f" ({factory_command('release', name)} or {factory_command('drop', 'N...')})")
            else:
                print(f"stopped @{name} (was {word}); {queued[name]} queued messages dropped")
        for name, address in recorded:               # only now: the swept stop no longer needs its gate
            try:
                hc.rm(address)
            except (HcError, HcDown) as error:
                if not (isinstance(error, HcError) and error.kind == "not_found"):
                    print(f"@{name}'s record {address} could not be removed ({error}); run"
                          f" {factory_command('down', name)} again")
                    code = 1
    try:
        after = hc.list(team)
    except (HcDown, HcError) as error:
        print(f"could not check whether any member still runs: {error}")
        return 1
    members = [r for r in after if r["labels"].get("factory.kind") == "member"]
    last = not any(r["labels"].get("factory.member") in cfg.members for r in members)
    if recorded or (last and not by_keeper):
        keeper = View(after).keeper if last and not by_keeper else None
        _unplace_team(state, hc, recorded, last and not by_keeper, keeper["address"] if keeper else None)
    if last:
        for record in members:
            if record["state"] == "live":
                name, address = record["labels"].get("factory.member"), record["address"]
                if name in cfg.disabled:
                    print(f"@{name} ({address}) is disabled in {CONF} but still running. Run"
                          f" {factory_command('down', name)} to stop it.", file=sys.stderr)
                else:
                    print(f"@{name} ({address}) is still running outside factory.toml. Run hc kill {address} to stop"
                          " it.", file=sys.stderr)
                code = 1
        try:
            update_team(state, up=False)
        except (Problem, ValueError, OSError, LogDamage) as error:
            print(f"the team could not be marked down: {state_error(state, error)}")
            code = 1
        print(f"run {factory_command('up')} to bring members back")
    return code


def operator_unstarted(terminal, box, cfg):
    """keeper.md §5, the operator's case of an unstarted delivery: shown by status, never typed into its input.
    -> one line per delivery to the operator (notes excepted) that did not start a turn while it is still idle at
    that turn, on a harness that can hold a typed message unsent; [] otherwise."""
    status = terminal.get("status") or {}
    harness = status_harness(status, cfg.operator.get("harness"))
    if TABLE.get(harness or "", {}).get("unstarted") != "note":
        return []
    name = cfg.operator["name"]
    if status.get("state") not in ("idle", "done"):
        return []
    found = sorted(ident for (ident, to), rec in box.outcomes.items()          # every one, not the newest only
                   if to == name and rec.get("o") == "delivered" and rec.get("started") is False
                   and rec.get("turn") == terminal.get("turn") and rec.get("term") == terminal.get("address")
                   and box.msgs[ident]["kind"] != "note")
    return [f"operator: unstarted message #{ident} in {terminal.get('address')}: typed but did not start a turn;"
            f" find #{ident} with {factory_command('inbox', '--for', name, '--id', ident)} and"
            f" give its sender and exact text to a person, who compares them with the operator's input before pressing"
            f" Enter there." for ident in found]


def cmd_status(args):
    hc = Hc()
    try:
        cfg, state, _ = resolve_team(args, hc)
        team = team_key(cfg.root)
        records = hc.list(team)
    except HcDown as error:
        stop_with(f"hc is not reachable: {error}")
    except HcError as error:
        stop_with(f"keeper: could not be checked (hc refused the status check: {error})")
    except Problem as error:
        if access := state_access_error(None, error):
            stop_with(f"keeper: could not be checked ({access})")
        stop_with(f"{error.what}; {error.fix}")
    view, operator = View(records), cfg.operator["name"]
    print(f"factory {VERSION} ({SCRIPT}), hc {'.'.join(map(str, hc.version))}, team {team}")
    box = None                                       # unreadable: pending_lines prints the diagnosis
    with contextlib.suppress(LogDamage, OSError, Problem):
        box = open_log(state).read_box()[1]
    rows = [("Member", "Role", "Harness", "Model", "Thinking", "State", "Turn", "Terminal")]
    o = cfg.operator
    for name, role, harness, model, thinking in (
            [(operator, "operator", o.get("harness", ""), o.get("model", ""), o.get("thinking", ""))]
            + [(n, p["role"], p["harness"], p["model"] or "?", p["thinking"])
               for n, p in ((n, plan(cfg, n, state)) for n in cfg.members)]):
        live, finished = view.terminal(name), view.finished(name)
        shells = view.shells(name)
        rows.append(("@" + name, role, harness, model, thinking,
                     view.state(name) + (f", {shells_word(shells)}" if shells else ""),
                     str(live["turn"]) if live else "", (live or finished or {}).get("address", "")))
    print_table(rows)
    print(f"@{operator}'s row is from factory.toml; Factory cannot see what its pane runs.")   # #277
    if cfg.disabled:                                 # they exist, and are off (#265)
        running = [n for n in cfg.disabled if view.terminal(n) is not None]
        print(f"disabled in {CONF}: " + ", ".join("@" + n for n in cfg.disabled)
              + (f". Still running: {', '.join('@' + n for n in running)}; stop with {factory_command('down', *running)}"
                 if running else ""))
    for name in cfg.members:
        if view.state(name) == "gone":
            print(interrupted_line(name, view.terminal(name) or view.finished(name), box))
    print("\n".join(pending_lines(state, operator)))
    try:
        team_meta = read_team(state)
    except Problem as error:
        print(f"reply status unavailable: {error.what}")
    else:
        for line in held_lines(team_meta, box):
            print(line)
        if usage := usage_stopped(team_meta.get("usage_stop"), cfg.account, time.time()):
            print(f"stopped for usage on {usage['account']} until {usage_until(usage.get('resets_at'))}"
                  + (" (started anyway with up --force)" if usage.get("forced") else ""))
        if box is not None:
            waived = team_meta.get("reply_waived", {})
            for msg, name in reply_requests(box):
                if line := reply_status(box, msg, name, waived.get(name, ())):
                    print(line)
    keeper_error = None
    try:
        keeper = ensure_keeper(cfg, state, hc, view)
        if keeper is None and view.keeper is not None:
            keeper = view.keeper["address"]  # a stopped team can still have a keeper finishing its last tick
        beat = read_beat(state) if keeper is not None else None
    except (Problem, HcDown, HcError, OSError, LogDamage) as error:
        keeper_error = error
    panes = None
    with contextlib.suppress(HcDown, HcError, KeyError, TypeError, AttributeError):
        doc, _ = hc.doc_get()
        panes = {} if doc is None else blocks(doc)
    if keeper_error is not None:
        print(f"keeper: could not be checked ({state_error(state, keeper_error)})")
    elif keeper is None:
        print("keeper: not running")
    else:
        pane_hint = f", no pane (run {factory_command('up')})" if panes is not None and keeper not in panes else ""
        if beat is None or beat[2] != keeper:
            print(f"keeper: starting ({keeper}){pane_hint}")
        else:
            version = "" if beat[1] == VERSION else f", replacing itself (it runs {beat[1]})"
            print(f"keeper: running, version {beat[1]}, last loop {int(beat[3])} s ago{version}{pane_hint}")
    live_members = {name: record["address"] for name in cfg.members if (record := view.terminal(name))}
    if panes is not None:
        headless = [f"@{name}" for name, term in live_members.items() if term not in panes]
        if headless:
            print(f"no pane: {', '.join(headless)} (run {factory_command('up')})")
    if box is not None:
        briefed = box.briefed()
        for name, term in live_members.items():
            if term not in briefed and view.state(name) not in ("starting", "gone"):
                pending = _pending_brief_line(box, name)
                print(pending or f"@{name} has no confirmed brief: run {factory_command('brief', '--send', name)}")
    reachable = view.operator_reachable
    print("operator: reachable" if reachable
          else f"operator: not reachable: run {factory_command('up')} in the operator's pane")
    if reachable and box is not None:
        for line in operator_unstarted(view.operator, box, cfg):
            print(line)
    for word, hint in (("blocked", "blocked: waiting on an approval or a question."),
                       ("gone", "gone: run `{command}` to bring them back.")):
        hit = [n for n in cfg.members if view.state(n) == word]
        if hit:
            print(f"{', '.join('@' + n for n in hit)} " + hint.format(command=factory_command("up", *hit)))
    for stray in view.strays:
        print(f"stray: {stray['address']} is another terminal for @{stray['labels'].get('factory.member')};"
              " Factory does not use it")
    try:
        size = (pathlib.Path(state) / Log.LOG).stat().st_size
    except OSError:
        size = 0
    if size > 64 * 1024 * 1024:
        print(f"warning: the message log is {size // (1024 * 1024)} MiB ({pathlib.Path(state) / Log.LOG})")


def held_lines(team, box):
    """status: each held member, since when, how many ordinary messages wait for it, and how to release it (#244)."""
    lines = []
    for name, since in (team.get("held") or {}).items():
        waiting = "?" if box is None else len(held_waiting(box, name))
        lines.append(f"held: @{name} since {since}, {waiting} waiting; release with: {factory_command('release', name)}")
    return lines


def _brief_preview(cfg, name, state):
    p = plan(cfg, name, state)
    if state is None:
        print(f"paths are final after {factory_command('up')}", file=sys.stderr)
    print(f"# @{p['name']} ({p['role']}) on {p['harness']} {p['model']}, thinking {p['thinking']}\n")
    print(member_prompt(p, cfg.operator["name"], cfg))


def cmd_brief(args):
    names = [n.lstrip("@") for n in args.names]
    if args.send:
        sys.exit(_brief_send(args, names))
    try:
        cfg, state, _ = find_team(args)
    except (Problem, HcError):
        cfg, state = cfg_of(args), None
    if names:
        for name in selected_names(cfg, names):
            _brief_preview(cfg, name, state)
        return
    print(render_team_brief(cfg, [plan(cfg, n, state) for n in cfg.members], cfg.operator["name"]))


def _brief_send(args, names):
    if not os.environ.get("HC_TERMINAL_ID"):
        stop_with("run brief --send from the operator's pane")
    hc = Hc()
    try:
        cfg, state, me = resolve_team(args, hc)
    except HcDown as error:
        stop_with(f"hc is not reachable: {error}")
    except Problem as error:
        stop_with(f"{error.what}; {error.fix}")
    if me is None or me["labels"].get("factory.kind") != "operator":
        stop_with("run brief --send from the operator's pane")
    lock = lifecycle_lock(state)
    try:
        return _brief_send_locked(cfg, state, hc, me, names)
    finally:
        os.close(lock)


def _brief_send_locked(cfg, state, hc, me, names):
    team = team_key(cfg.root)
    try:
        view = team_view(hc, team)
    except (HcDown, HcError) as error:
        stop_with(f"hc is not reachable: {error}")
    operator = cfg.operator["name"]
    if view.operator is None or view.operator["address"] != me["address"]:
        stop_with("run brief --send from the operator's pane")
    every = names in ([], ["all"])
    names = [n for n in cfg.members if view.terminal(n) is not None] if every else selected_names(cfg, names)
    missing = [n for n in names if view.terminal(n) is None]
    if missing or not names:
        stop_with("not running: " + ", ".join("@" + n for n in missing or cfg.members))
    log = open_log(state)
    try:
        box = log.read_box()[1]
    except (LogDamage, OSError) as error:
        stop_with(str(error))
    briefed, roster = box.briefed(), [plan(cfg, n, state) for n in cfg.members]
    try:
        held = read_team(state).get("held") or {}
    except Problem as error:
        stop_with(f"{error.what}; a held member's brief could lose its cancel. {error.fix}")
    ready_text = (f"Send {operator} one line saying `ready` with the say command in your standing instructions,"
                  " and mention any work you have already picked up, then wait for your task.")
    code, sent = 0, {}
    for name in names:
        record = view.terminal(name)
        terminal = record["address"]
        first = terminal not in briefed
        m = plan(cfg, name, state)
        if not first:
            closing = "No reply needed."
        else:                                        # its first brief: only once it is ready and past its dialogs
            if pending := _pending_brief(box, name):
                if _busy_brief(box.outcome(pending, name)):
                    sent[name] = (pending, terminal, True)
                else:
                    print(f"{_pending_brief_line(box, name)}; run {factory_command('status')}")
                    code = 1
                continue
            # done as well as idle: a replacement that already answered its unconfirmed brief rests in done
            # (Claude Code member case 8 at 97afeec), and a dialog on screen still stops it, as at launch
            why = await_ready(hc, {name: (record, TABLE[m["harness"]])}, timeout=5,
                              ready=("idle", "done"))[name]
            if why:
                print(f"@{name} is not ready: {why}")
                code = 1
                continue
            closing = cancel_closings(operator)[0] if name in held else role_closing(m, ready_text)
        try:
            ident, _, warning = log.add(operator, [name], message_for(cfg, m, roster, operator, closing), kind="brief")
        except (LogDamage, NotStored, OSError) as error:
            print(f"@{name}: brief not stored: {error}")
            code = 1
            continue
        if warning:
            print(f"warning: brief {ident}: {warning}", file=sys.stderr)
        sent[name] = (ident, terminal, first)
    wait = SAY_WAIT
    try:
        if ensure_keeper(cfg, state, hc, view) is None:
            print(f"warning: the team is stopped; the briefs are stored and wait for {factory_command('up')}.",
                  file=sys.stderr)
            wait = 0
    except (Problem, HcDown, HcError, OSError, LogDamage) as error:
        print(f"warning: the keeper could not be checked ({state_error(state, error)}). The briefs are stored."
              f" Run {factory_command('status')}.", file=sys.stderr)
        wait = 0                                     # read each outcome once
    deadline = time.monotonic() + wait
    outcomes = wait_briefs(log, box, sent, deadline, deadline)
    for name, (ident, terminal, _) in sent.items():
        outcome = outcomes[name]
        if isinstance(outcome, Exception):
            print(f"@{name}: brief {ident} is stored; its outcome could not be read: {outcome}")
            code = 1
            continue
        lines, confirmed = _brief_lines(name, ident, outcome, terminal)
        print("\n".join(lines))
        code = code or (0 if confirmed else 1)
    _warn_unsaved_launches(_settle_current_launches(cfg, state, hc, team, log))
    return code


def print_table(rows):
    widths = [max(len(str(r[i])) for r in rows) for i in range(len(rows[0]))]
    for i, r in enumerate(rows):
        print("  ".join(str(c).ljust(w) for c, w in zip(r, widths)).rstrip())
        if i == 0:
            print("  ".join("-" * w for w in widths).rstrip())


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    interleaved = {}

    def options_for(command):
        return argparse.ArgumentParser(prog=f"{ap.prog} {command}")

    def with_options(command, options, help_text):
        parser = sub.add_parser(command, parents=[options], add_help=False, help=help_text)
        options.print_help, options.print_usage = parser.print_help, parser.print_usage
        interleaved[command] = parser, options
        return parser

    def common(sp):
        sp.add_argument("--cwd", help="where to look for FACTORY.md and factory.toml (default: here, then parent directories)")

    def launching(sp):
        sp.add_argument("--timeout", type=float, default=LAUNCH_TIMEOUT,
                        help=f"seconds to wait for the members to be ready (default {LAUNCH_TIMEOUT})")
        common(sp)

    def selection(sp):
        sp.add_argument("names", nargs="*", help="member names (default: every member in factory.toml)")

    it = sub.add_parser("init", help="write the FACTORY.md, factory.toml.sample and factory.toml a project lacks")
    common(it)

    harnesses = sub.add_parser("harnesses", help="list installed harnesses and check selected models")
    harnesses.add_argument("names", nargs="*", metavar="NAME", help="harnesses to check (default: those in factory.toml)")
    harnesses.add_argument("--list-only", action="store_true", help="check PATH without running any harness")
    common(harnesses)

    ck = sub.add_parser("check", help="verify members can launch; launches nothing")
    selection(ck)
    common(ck)

    up = sub.add_parser("up", help="check and start or resume members, then send their briefs",
                        epilog="Native harness flags go in the member's `args` in factory.toml.")
    selection(up)
    up.add_argument("--fresh", action="store_true", help="start new conversations instead of resuming")
    up.add_argument("--force", action="store_true", help="start even while a usage stop holds until its reset")
    launching(up)

    down = sub.add_parser("down", help="stop members; up resumes their conversations")
    selection(down)
    down.add_argument("--cancel", action="store_true",
                      help="hold their queues first: after up they report and wait, and get nothing until release")
    common(down)

    cn_options = options_for("cancel")
    cn_options.add_argument("--file", help="read the reason from this file")
    common(cn_options)
    cn = with_options("cancel", cn_options, "hold a member's queue, press its stop key if it works, ask it to report and wait")
    cn.add_argument("name", help="the member")
    cn.add_argument("reason", nargs="?", help="why, added to the notice (or --file)")

    rl_options = options_for("release")
    rl_options.add_argument("--drop-queued", action="store_true", help="list, then drop, the messages waiting for them")
    common(rl_options)
    rl = with_options("release", rl_options, "end the hold after a cancel: waiting messages are delivered in order")
    rl.add_argument("names", nargs="+", help="held members")

    st = sub.add_parser("status", help="members and whether they are running")
    common(st)

    ib = sub.add_parser("inbox", help="print committed messages for a recipient")
    ib.add_argument("count", nargs="?", type=int, default=10, help="last N messages (default 10)")
    ib.add_argument("--for", dest="for_name", help="recipient name (default: this member or the operator)")
    ib.add_argument("--id", dest="ids", type=inbox_ids, metavar="N[,M][,A-B]",
                    help="look up these message IDs and ranges instead of the last N messages")
    common(ib)

    bf = sub.add_parser("brief", help="print the team brief, a member's standing instructions (NAME), or --send it")
    bf.add_argument("names", nargs="*", help="a member's name; with --send: all, or these members")
    bf.add_argument("--send", action="store_true")
    common(bf)

    sy_options = options_for("say")
    sy_options.add_argument("--file", help="send this file's contents")
    sy_options.add_argument("--needs-reply", action="store_true", help="ask each recipient for a linked reply")
    sy_options.add_argument("--reply-to", type=int, action="append", metavar="ID", help="link a reply to a message (repeatable)")
    sy_options.add_argument("--review-branch", metavar="BRANCH", help="check this local branch when delivering a review request")
    sy_options.add_argument("--review-commit", metavar="OID", help="full commit ID requested for review")
    sy_options.add_argument("--no-wake", action="store_true", help="defer only the operator's copy of a routine update")
    sy_options.add_argument("--replaces", type=int, action="append", metavar="N",
                            help="this message replaces message N (repeatable): a copy still waiting is never delivered")
    sy = with_options("say", sy_options, "message teammates from your member or operator pane")
    sy.add_argument("to", nargs="+", help="recipient names separated by spaces or commas, or all for members only; "
                    "the last argument is the message unless --file")

    dr_options = options_for("drop")
    dr_options.add_argument("--for", dest="for_name", help="only this recipient's copy")
    common(dr_options)
    dr = with_options("drop", dr_options, "drop the copies of messages that are still waiting (sender or operator)")
    dr.add_argument("ids", nargs="+", type=int, metavar="N", help="message IDs")

    wr = sub.add_parser("waive-reply", help="end a reply request (requester or operator)")
    wr.add_argument("id", type=int, metavar="N", help="request message ID")
    wr.add_argument("--for", dest="for_name", help="only this recipient's copy")
    common(wr)

    keeper = sub.add_parser("keeper", help="run the team's delivery process")
    keeper.add_argument("--state", required=True)

    if argv and argv[0] in interleaved:
        parser, options = interleaved[argv[0]]
        # Parse flags across the prefix. The regular parser validates the unconsumed words and the
        # literal suffix together. An attached option value, such as --file=--, stays in the prefix.
        end_options = argv.index("--", 1) if "--" in argv[1:] else len(argv)
        parsed, remaining = options.parse_known_args(argv[1:end_options])
        args = parser.parse_args([*remaining, *argv[end_options:]], namespace=parsed)
        args.cmd = argv[0]
    else:
        args = ap.parse_args(argv)
    if args.cmd == "say":
        args.message = args.to.pop() if args.file is None and len(args.to) > 1 else None
    {"init": cmd_init, "harnesses": cmd_harnesses, "check": cmd_check, "up": cmd_up, "down": cmd_down,
     "status": cmd_status, "inbox": cmd_inbox, "brief": cmd_brief, "say": cmd_say, "drop": cmd_drop,
     "cancel": cmd_cancel, "release": cmd_release, "waive-reply": cmd_waive_reply,
     "keeper": cmd_keeper}[args.cmd](args)


if __name__ == "__main__":
    main()
