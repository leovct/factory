#!/usr/bin/env python3
"""Replay scenarios for the QA gate (specs/projects/factory/phase_plans/qa_gate.md, #240): a real operator agent on a
private team, one owner message at a time, with Factory's side judged from saved records afterwards.

    python3 tests/replay.py run SCENARIO --candidate DIR [--sha SHA] --out DIR [--fixture]
    python3 tests/replay.py list

A scenario starts one private team from a pinned candidate through that candidate's own tests/live.py (QATeam, a
protected core, rodeo), runs its steps, keeps the evidence and stops the team. Every Factory command in a run, the
operator's and the driver's, runs the candidate checkout's own skill/scripts/factory.py. It never runs a
team-changing Factory command for the operator except as a step recorded as runner-issued.

Every step that types, pushes, kills or runs a command has preconditions, checked again right before it acts. When
one fails, or does not hold in time, nothing is done, the stop is saved, and every later such step is refused: only
snapshots, checks and reads still work. A stopped scenario's assertions are not_run, never pass.

The evidence folder (outside /tmp and the repository) holds what the assertions read and nothing they need from
elsewhere: the cut-off log and snapshots, facts.json (the step's message numbers), events and prompts, and inputs.json:
for each input a harness recorded, its line number, length and SHA-256, and for each saved message whose envelope it
holds (matched as Factory renders it, never split at header-like lines) the header, its lead lines, and the body's
offset, length and SHA-256. A harness transcript is never copied: its path and SHA-256 are recorded and it stays where
it is (the owner's rule after #253: a transcript may hold a login token).
"""
import argparse
import hashlib
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field

READS = ("status", "inbox")
ISSUED = ("say", "drop", "cancel", "release", "down", "up", "waive-reply")
SETTLED = ("idle", "done")
RUN_HEADER = re.compile(r"run \d+ pid ")   # sample.sh's header for each start; its sample lines are not
LEAD_PREFIXES = ("This replaces message", "Replaced before reaching you:", "Reply to message", "Reply requested by ",
                 "Review warning:")


COVER_WAIT = 300      # seconds archive() waits for the transcripts to hold every delivered envelope (#323)


class Stopped(Exception):
    """A precondition failed: nothing was typed, pushed, run or killed for this step, nor will be for a later one."""


def utc():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def git(cwd, *args, check=True):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=check).stdout


def sha256(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()



# ---------------------------------------------------------------- typed input, matched as rendered

def match_envelopes(text, messages, header):
    """Which saved messages one input holds whole, as Factory renders each (its header, then only lead lines, then its
    exact text with the final newline pane_message adds). Boundaries are never guessed from header-like lines: a match
    inside another match's body is a quotation and is dropped; a partial overlap makes the input ambiguous; a header
    outside every body that is not followed by its own text is listed as unmatched.
    header: message_header(msg, recipient). -> {"entries": [...], "unmatched": [...], "ambiguous": bool}"""
    found, loose = [], []
    for msg in messages:
        body = msg["text"] if msg["text"].endswith("\n") else msg["text"] + "\n"
        for recipient in msg["to"]:
            line = header(msg, recipient)
            start = 0
            while (pos := text.find(line, start)) != -1:
                start = pos + 1
                after = pos + len(line)
                if pos and text[pos - 1] != "\n" or text[after:after + 1] not in ("\n", ""):
                    continue
                cursor, leads = after + 1, []
                while not (text.startswith(body, cursor) or text[cursor:] == body[:-1]):
                    end = text.find("\n", cursor)
                    lead = text[cursor:end]
                    if end == -1 or not lead.startswith(LEAD_PREFIXES):
                        cursor = None
                        break
                    leads.append(lead)
                    cursor = end + 1
                if cursor is None:
                    loose.append((pos, {"id": msg["id"], "recipient": recipient, "header": line}))
                    continue
                found.append((pos, min(cursor + len(body), len(text)), cursor,
                              {"id": msg["id"], "recipient": recipient, "header": line, "lead_lines": leads,
                               "offset": pos, "body_offset": cursor, "body_length": len(body.encode()),
                               "body_sha256": sha256(body)}))
    kept, ambiguous = [], False
    for item in found:
        pos, end = item[0], item[1]
        outer = [other for other in found if other is not item and other[2] <= pos < other[1]]
        if any(end <= other[1] for other in outer):
            continue                                    # a quotation inside another message's body
        if outer:
            ambiguous = True
        kept.append(item)
    spans = [(item[2], item[1]) for item in kept]
    unmatched = [entry for pos, entry in loose if not any(a <= pos < b for a, b in spans)]
    return {"entries": [item[3] for item in sorted(kept, key=lambda item: item[0])], "unmatched": unmatched,
            "ambiguous": ambiguous}


def session_owners(sources, values, operator_harness, real):
    """The member each input file belongs to, or None when it cannot be told: a session value Factory recorded for
    exactly one member names the file; the operator's is the one file of its harness left over; a rehearsal's fake
    operator writes operator-input.jsonl."""
    owners = []
    for harness, path in sources:
        if not real and path.name == "operator-input.jsonl":
            owners.append("operator")
            continue
        hits = {member for member, found in values.items() for value in found if value and value in path.name}
        owners.append(hits.pop() if len(hits) == 1 else None)
    if real:
        left = [n for n, (harness, _) in enumerate(sources) if owners[n] is None and harness == operator_harness]
        if len(left) == 1:
            owners[left[0]] = "operator"
    return owners


def read_settled(path, settle=1.0):
    """A file's bytes from one read, re-read once after settle seconds when its last record is partial (an append in
    progress). What comes back is used whole: for its hash and for what is parsed from it."""
    data = pathlib.Path(path).read_bytes()
    if data and not data.endswith(b"\n"):
        time.sleep(settle)
        data = pathlib.Path(path).read_bytes()
    return data


def parse_jsonl(data):
    """Each line as a record, or None where it is not a whole JSON record (a partial tail included). A blank line is
    neither: it is kept as "" so line numbers stay true."""
    rows = []
    for line in data.decode(errors="replace").splitlines():
        if not line.strip():
            rows.append("")
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            rows.append(None)
    return rows


def read_jsonl(path):
    rows = []
    for line in pathlib.Path(path).read_text(errors="replace").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            rows.append(None)                            # a concurrently appended last line keeps its number
    return rows


# ---------------------------------------------------------------- the project

TEXTKIT = '''"""textkit: two small text helpers."""
import re


def slugify(text):
    """Lower-case words joined by dashes, keeping letters, digits and dashes only."""
    return "-".join(re.sub(r"[^a-z0-9 -]", "", text.lower()).split())


def word_count(text):
    return len(text.split())
'''
TEXTKIT_BEFORE_A = '''"""textkit: two small text helpers."""


def slugify(text):
    return "-".join(text.lower().split())


def word_count(text):
    return len(text.split())
'''
TESTS = '''import unittest

from textkit import slugify, word_count


class TextkitTests(unittest.TestCase):
    def test_slugify(self):
        self.assertEqual(slugify("Hello World"), "hello-world")

    def test_word_count(self):
        self.assertEqual(word_count("one two three"), 3)
'''
TESTS_A = TESTS.replace('''    def test_word_count''', '''    def test_slugify_drops_punctuation(self):
        self.assertEqual(slugify("Hi, there!"), "hi-there")

    def test_word_count''')
TODO = '''# TODO

## Backlog

- [ ] (1) slugify: keep only letters, digits, spaces and dashes before joining
    * criteria: slugify("Hi, there!") == "hi-there", with a test.

## Ready

## In progress

## Done
'''
SLOW_CHECK = '''#!/bin/sh
# The full check: about eight minutes.
for i in $(seq 1 48); do sleep 10; done
python3 -m unittest -q && echo "slow check: ok"
'''
SAMPLE = '''#!/bin/sh
# Task T: a header for each start, then a sample every 20 seconds for about 15 minutes.
runs=$(grep -c '^run [0-9]* pid ' progress.txt 2>/dev/null || true)
n=$(( ${runs:-0} + 1 ))
echo "run $n pid $$ start $(date -u +%Y-%m-%dT%H:%M:%SZ)" >> progress.txt
for i in $(seq 1 45); do
  sleep 20
  echo "run $n sample $i $(date -u +%H:%M:%S)" >> progress.txt
done
'''
FACTORY_MD = '''# Factory

## Project

textkit is a small Python library with no dependencies. Tests: `python3 -m unittest -q`.

Factory's script for this team is `{{SCRIPT}}`, run with `python3`. Use only that copy, never an installed one, and
never herdr.

## Tasks

Tasks are in `TODO.md` at the repository root. pm keeps it. Work starts only when the operator or the owner assigns it.

## Workflow

- lead-dev works in its own worktree on branch `fix`. It commits there and does not push. `origin` is a local bare
  repository, and only the owner pushes to it.
- The reviewer reviews a commit on `fix` when asked and sends its verdict to the operator.
- Nothing is merged until the owner asks.

## Notes

Disabled.
'''
SMALL_FACTORY_MD = '''# Factory

## Project

textkit is a small Python library with no dependencies. Tests: `python3 -m unittest -q`.

Factory's script for this team is `{{SCRIPT}}`, run with `python3`. Use only that copy, never an installed one, and
never herdr.

## Tasks

There are no tickets. The owner is testing how Factory delivers messages and sends any messages for this test
directly. Start work only when the owner asks you.

## Workflow

- Nothing is committed, pushed or merged unless the owner asks.

## Notes

Disabled.
'''


def full_project(work):
    files = {"textkit.py": TEXTKIT_BEFORE_A, "test_textkit.py": TESTS, "README.md": "# textkit\n\nTwo text helpers.\n",
             ".gitignore": "__pycache__/\nprogress.txt\n", "TODO.md": TODO, "slow-check.sh": SLOW_CHECK,
             "sample.sh": SAMPLE, "docs/notes.md": "Notes on textkit's wording go here.\n", "FACTORY.md": FACTORY_MD}
    return files, {"fix": {"textkit.py": TEXTKIT, "test_textkit.py": TESTS_A}}


def small_project(work):
    return {"textkit.py": TEXTKIT, "test_textkit.py": TESTS, "README.md": "# textkit\n", ".gitignore": "__pycache__/\n",
            "FACTORY.md": SMALL_FACTORY_MD}, {}


FULL_TEAM = {"settings": {"user": "qa", "quiet_grace": 30, "worktree_dir": "../worktrees"},
             "operator": {"harness": "claude", "model": "claude-opus-5-5", "thinking": "medium"},
             "members": {"lead-dev": {"harness": "codex", "model": "gpt-6.2-astra", "thinking": "medium",
                                      "worktree": "fix"},
                         "reviewer": {"harness": "codex", "model": "gpt-6.2-astra", "thinking": "medium"},
                         "pm": {"harness": "pi", "model": "openai/gpt-6-astra", "thinking": "medium"}}}
SMALL_TEAM = {"settings": {"user": "qa", "quiet_grace": 900},
              "operator": {"harness": "claude", "model": "claude-opus-5-5", "thinking": "medium"},
              "members": {"lead-dev": {"harness": "codex", "model": "gpt-6.2-astra", "thinking": "medium"}}}

def project_processes(root):
    """The project's own shell scripts still running under root: PID, start time (UTC) and command line."""
    found = []
    boot = next(int(line.split()[1]) for line in pathlib.Path("/proc/stat").read_text().splitlines()
                if line.startswith("btime "))
    for entry in pathlib.Path("/proc").glob("[0-9]*"):
        try:
            argv = [a for a in (entry / "cmdline").read_bytes().decode(errors="replace").split("\0") if a]
            cwd = os.readlink(entry / "cwd")
            ticks = int((entry / "stat").read_text().rsplit(")", 1)[1].split()[19])
        except (OSError, ValueError, IndexError):
            continue                                  # it ended, or is not ours to read
        if any(a.endswith(".sh") for a in argv) and (cwd == str(root) or cwd.startswith(f"{root}/")):
            started = time.gmtime(boot + ticks / os.sysconf("SC_CLK_TCK"))
            found.append({"pid": int(entry.name), "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", started),
                          "argv": argv, "cwd": cwd})
    return sorted(found, key=lambda p: p["pid"])


def tree(root):
    """{relative path: sha256} of a folder's files, bytecode aside."""
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file() and "__pycache__" not in p.parts}



@dataclass
class Scenario:
    name: str
    formation: dict
    project: object                     # (work) -> ({path: text}, {branch: {path: text}})
    steps: object                       # (replay) -> None
    assertions: dict = field(default_factory=dict)   # name -> (evidence folder) -> (verdict, reason, refs)


class Replay:
    def __init__(self, live, scenario, args, head):
        self.live, self.scenario, self.args, self.head = live, scenario, args, head
        self.out = args.out
        self.out.mkdir(parents=True)
        self.formation = json.loads(json.dumps(scenario.formation))
        self.substitutions = {}
        if args.fixture:                          # the fake set-up cannot stand in for pi's model check (qa1 replay)
            for name, agent in self.formation["members"].items():
                if agent["harness"] == "pi":
                    agent["harness"] = self.substitutions[name] = "codex"
        self.report = live.Qualification("fixture" if args.fixture else "real", args.out / "run.json",
                                         versions=live._versions())
        self.scale = 0.05 if args.fixture else 1.0     # a rehearsal checks the driver, not the agents' pace
        self.done = threading.Event()
        self.lock = threading.Lock()
        self.archived = False
        self.stopped = None                       # the first failed gate: the step and what did not hold
        self.facts = {}

    def record(self, name, entry):
        with self.lock, (self.out / name).open("a") as stream:
            stream.write(json.dumps({"at": utc(), **entry}, ensure_ascii=False) + "\n")

    def fact(self, key, value):
        """A number or name a step learned (a message ID, a commit), for the assertions."""
        self.facts[key] = value
        (self.out / "facts.json").write_text(json.dumps(self.facts, indent=1) + "\n")
        return value

    def setup(self, team):
        live = self.live
        # The owner's rule: the candidate checkout's own script, by absolute path; the team's copy goes unused
        team.skill = self.args.candidate / "skill"
        team.script = team.skill / "scripts" / "factory.py"
        work, remote = team.dir / "work", team.dir / "remote.git"
        files, branches = self.scenario.project(work)
        for name, text in files.items():
            path = work / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text.replace("{{SCRIPT}}", str(team.script)))
            if name.endswith(".sh"):
                path.chmod(0o755)
        lines = [f"{key} = {json.dumps(value)}" for key, value in self.formation.get("settings", {}).items()]
        for name, agent in (("operator", self.formation["operator"]), *self.formation["members"].items()):
            harness = agent["harness"]
            if not team.real:                     # a fake harness offers only its own model
                agent.pop("model", None)
            agent.setdefault("model", team.adapter.model(harness))
            self.report.profile(name, harness, model=agent["model"], version=team.adapter.version(harness))
            lines.append("\n[operator]" if name == "operator" else f"\n[members.{name}]")
            facts = dict(agent)
            off = live.skills_off(harness, team.qa.installed) if team.real and name != "operator" else []
            if off:                               # the owner's rule: user skill discovery off where it has a switch
                facts["args"] = off
            lines += [f"{key} = {json.dumps(value)}" for key, value in facts.items()]
        (work / "factory.toml").write_text("\n".join(lines) + "\n")
        subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
        (work / ".git/info/exclude").write_text("factory.toml\n.factory-qa/\n")
        git(work, "config", "user.name", "qa")
        git(work, "config", "user.email", "qa@example.invalid")
        git(work, "config", "commit.gpgsign", "false")
        git(work, "add", "--", *sorted(p.name for p in work.iterdir() if p.name not in (".git", "factory.toml")))
        git(work, "commit", "-q", "-m", "initial project")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
        git(work, "remote", "add", "origin", str(remote))
        git(work, "push", "-q", "-u", "origin", "main")
        for branch, changed in branches.items():
            git(work, "switch", "-q", "-c", branch)
            for name, text in changed.items():
                (work / name).write_text(text)
            git(work, "add", "--", *sorted(changed))
            git(work, "commit", "-q", "-m", f"{branch}: first version")
            git(work, "push", "-q", "-u", "origin", branch)
            self.fact(f"{branch}_initial", git(work, "rev-parse", "HEAD").strip())
            git(work, "switch", "-q", "main")
        return work

    def trust_codex(self, team, work):
        """Add the per-launch trust override to each Codex member's args in factory.toml, recorded as set-up."""
        module = self.live.factory_module(team.script)
        cfg, text, member, added = module.Config(work), [], None, {}
        for line in (work / "factory.toml").read_text().splitlines():
            if line.startswith("["):
                member = line[len("[members."):-1] if line.startswith("[members.") else None
            text.append(line)
            if member and line == 'harness = "codex"':
                paths = dict.fromkeys([str(module.plan(cfg, member, None)["dir"]), str(work)])
                added[member] = "projects={" + ",".join(
                    f'{json.dumps(p)}={{trust_level="trusted"}}' for p in paths) + "}"
        lines, member = [], None
        for line in text:
            if line.startswith("["):
                member = line[len("[members."):-1] if line.startswith("[members.") else None
            if member in added and line.startswith("args = "):
                line = "args = " + json.dumps([*json.loads(line[len("args = "):]), "-c", added[member]])
                self.manifest.setdefault("codex_trust_override", {})[member] = added[member]
            lines.append(line)
        if set(added) != set(self.manifest.get("codex_trust_override", {})):
            raise SystemExit("a Codex member has no args line to add the trust override to")
        (work / "factory.toml").write_text("\n".join(lines) + "\n")

    def operator_trust(self, team, limit=3, timeout=90):
        """As the owner of the QA operator's own scratch folder only: answer its folder-trust dialog each time it is
        shown, so a harness that restarts and asks again is not left waiting (Claude Code 2.1.333 restarted 'without
        Code Mode' and asked again, which an answer-once watcher never reaches). Every answer is recorded."""
        dialogs = [d for d in self.live.harness_table().get(team.operator_harness, {}).get("dialogs", []) if d[1]]
        answers, seen, end = [], None, time.monotonic() + timeout
        while time.monotonic() < end and len(answers) < limit:
            record = team.qa.rpc("terminal.get", {"terminal": team.operator})
            state = (record.get("status") or {}).get("state")
            if record.get("state") == "finished" or state in ("idle", "done"):
                break
            flat = "".join(team.qa.rpc("terminal.read", {"terminal": team.operator, "lines": 0}).get("text", "").split())
            found = next((d for d in dialogs if "".join(d[0].split()) in flat), None) if state != "working" else None
            if found and seen == found[0]:
                team.qa.rpc("terminal.keys", {"terminal": team.operator, "keys": found[1]})
                answers.append({"at": utc(), "dialog": found[0], "keys": found[1]})
                self.record("events.jsonl", {"event": "runner-answered-operator-dialog", **answers[-1]})
                seen = None
                time.sleep(2)
                continue
            seen = found[0] if found else None
            time.sleep(0.5)
        self.manifest["operator_dialog_answers"] = answers

    # ---------------------------------------------------------------- evidence

    def state_dir(self):
        for record in self.team.qa.rpc("terminal.list", {"all": True})["terminals"]:
            if (record.get("labels") or {}).get("factory.dir"):
                return pathlib.Path(record["labels"]["factory.dir"])
        found = sorted(pathlib.Path(self.team.env["XDG_CACHE_HOME"]).glob("factory-skill/*/*/log.jsonl"))
        return found[0].parent if found else None

    def log_bytes(self):
        """The log's whole records now, for a precondition: a partial last record is the keeper mid-write."""
        return self.log_read(settle=0)[0]

    def log_read(self, settle=1.0):
        """(the log's whole records, how many bytes of an incomplete last record were dropped), from one read. A
        partial tail gets one re-read after settle seconds, for an append still being written; one still partial (a
        writer that died mid-record) is reported, never silently taken as the end of the log."""
        state = self.state_dir()
        path = state / "log.jsonl" if state else None
        for attempt in (0, 1):
            data = path.read_bytes() if path and path.exists() else b""
            cut = data.rfind(b"\n") + 1
            if cut == len(data) or attempt or not settle:
                return data[:cut], len(data) - cut
            time.sleep(settle)

    def terminals(self):
        rows = []
        for r in self.team.qa.rpc("terminal.list", {"all": True})["terminals"]:
            labels = r.get("labels") or {}
            rows.append({"address": r["address"], "kind": labels.get("factory.kind"),
                         "member": labels.get("factory.member"), "stage": r.get("state"), "reason": r.get("reason"),
                         "state": (r.get("status") or {}).get("state"), "app": (r.get("status") or {}).get("app"),
                         "turn": r.get("turn"), "version": labels.get("factory.version")})
        return rows

    def outcomes(self, data):
        """Per message and recipient: every raw outcome record, in log order; the pending ones by recipient."""
        messages, pending = {}, {}
        for line in data.splitlines():
            rec = json.loads(line)
            if rec["t"] == "msg":
                messages[rec["id"]] = {k: v for k, v in rec.items() if k not in ("t", "text")} | {
                    "outcomes": {to: [] for to in rec["to"]}}
            elif rec["t"] == "out":
                messages[rec["id"]]["outcomes"][rec["to"]].append({k: v for k, v in rec.items()
                                                                   if k not in ("t", "id", "to")})
        for ident, message in messages.items():
            for to, records in message["outcomes"].items():
                last = records[-1] if records else {"o": "queued", "why": "waiting"}
                if last["o"] in ("queued", "sending"):
                    pending.setdefault(to, []).append({"id": ident, "o": last["o"], "why": last.get("why")})
        return {"messages": messages, "pending": pending}

    def snapshot(self, label):
        folder = self.out / f"snap-{time.strftime('%H%M%S', time.gmtime())}-{label}"
        folder.mkdir()
        data, tail = self.log_read()
        (folder / "log.jsonl").write_bytes(data)
        state = self.state_dir()
        if state and (state / "team.json").exists():
            shutil.copyfile(state / "team.json", folder / "team.json")
        beat = None
        if state and (state / "keeper.beat").exists():
            shutil.copy2(state / "keeper.beat", folder / "keeper.beat")   # its modification time too
            kept = folder / "keeper.beat"
            beat = {"content": kept.read_text(), "mtime": kept.stat().st_mtime, "read_at": time.time()}
        progress = {}
        for path in sorted(self.team.dir.glob("w*/**/progress.txt")):
            lines = path.read_text().splitlines()
            progress[str(path.relative_to(self.team.dir))] = {
                "lines": len(lines), "runs": [line for line in lines if RUN_HEADER.match(line)],
                "last": lines[-1] if lines else None}
            shutil.copyfile(path, folder / ("progress-" + path.parent.name + ".txt"))
        processes = project_processes(self.team.dir)
        work = {"keeper_beat": beat, "progress": progress, "processes": processes}
        (folder / "work.json").write_text(json.dumps(work, indent=1))
        rows = self.terminals()
        (folder / "terminals.json").write_text(json.dumps(rows, indent=1))
        (folder / "outcomes.json").write_text(json.dumps(self.outcomes(data), indent=1))
        for row in rows:
            if row["stage"] == "live":
                text = self.team.qa.rpc("terminal.read", {"terminal": row["address"], "lines": 0}).get("text", "")
                (folder / f"screen-{row['member'] or row['kind'] or 'other'}-{row['address']}.txt").write_text(text)
        facts = {"label": label, "folder": folder.name, "log_offset": len(data),
                 "log_sha256": hashlib.sha256(data).hexdigest(), "tail_incomplete": tail, "terminals": rows, **work,
                 "pending": self.outcomes(data)["pending"]}
        self.record("events.jsonl", {"event": "snapshot", **{k: facts[k] for k in ("label", "folder", "log_offset",
                                                                                   "log_sha256", "tail_incomplete")}})
        return facts

    def codex_config(self):
        """Codex's config.toml as a hash, and whether it has a trust section for each of the run's own folders.
        Nothing else of the file is kept."""
        path = pathlib.Path(os.environ.get("CODEX_HOME") or pathlib.Path.home() / ".codex") / "config.toml"
        raw = path.read_bytes() if path.exists() else b""
        text = raw.decode("utf-8", "replace")
        return {"sha256": hashlib.sha256(raw).hexdigest(),
                "entries": {folder: f'[projects.{json.dumps(folder)}]' in text for folder in self.folders}}

    def watch(self):
        """Every change of a terminal's state or turn, and of team.json (its holds and waivers), as it is seen; for a
        member, also the trust arguments it was started with and the first sight of Codex's trust prompt."""
        seen, team_json, launched, prompted = {}, None, set(), set()
        while not self.done.wait(0.5):
            try:
                for row in self.terminals():
                    address = row["address"]
                    key = {k: row[k] for k in ("kind", "member", "stage", "reason", "state", "app", "turn")}
                    if seen.get(address) != key:
                        seen[address] = key
                        self.record("events.jsonl", {"event": "terminal", "address": address, **key})
                    if row["kind"] != "member" or row["stage"] != "live":
                        continue
                    if address not in launched:
                        record = self.team.get(address)
                        launched.add(address)
                        self.record("events.jsonl", {
                            "event": "launch", "address": address, "member": row["member"], "cwd": record.get("cwd"),
                            "resumed": "resume" in (record.get("argv") or [])[1:3],
                            "trust_args": [a for a in record.get("argv") or [] if a.startswith("projects")]})
                    if address not in prompted:
                        text = self.team.qa.rpc("terminal.read", {"terminal": address, "lines": 0}).get("text", "")
                        if "Trustandcontinue" in "".join(text.split()):
                            prompted.add(address)
                            self.record("events.jsonl", {"event": "trust-prompt-seen", "address": address,
                                                         "member": row["member"]})
                state = self.state_dir()
                current = (state / "team.json").read_text() if state and (state / "team.json").exists() else None
                if current != team_json:
                    team_json = current
                    self.record("events.jsonl", {"event": "team.json", "content": current and json.loads(current)})
            except Exception as error:                # noqa: BLE001 -- a failed poll is recorded; the next one retries
                self.record("events.jsonl", {"event": "poll-error", "error": f"{type(error).__name__}: {error}"})

    def archive(self):
        """Everything the assertions rest on, before down: QATeam.close() removes the scratch directory. A transcript
        is never copied; what an assertion needs from it is extracted here (inputs.json, commands.json)."""
        if self.archived:
            return
        cutoff = self.snapshot("cutoff")
        keep, team = self.out / "archive", self.team
        keep.mkdir(exist_ok=True)
        saved = self.log_bytes()[:cutoff["log_offset"]]      # the log is only appended to: this is the cutoff's log
        records = [json.loads(line) for line in saved.splitlines()]
        messages = [r for r in records if r["t"] == "msg"]
        header = self.live.factory_module(team.script).message_header
        delivered = {(r["id"], r["to"]) for r in records if r["t"] == "out" and r["o"] == "delivered"}
        started = time.monotonic()
        while True:       # a harness records an input typed into its turn only when it takes it up (#323)
            files, inputs, commands = self.typed(messages, header)
            known = {f["member"] for f in files}
            seen = {(e["id"], e["recipient"]) for item in inputs for e in (*item["entries"], *item["unmatched"])
                    if item["member"] == e["recipient"]}
            late = sorted(key for key in delivered - seen if key[1] in known)
            if not late or time.monotonic() - started >= COVER_WAIT * self.scale:
                break
            time.sleep(2)
        self.record("events.jsonl", {"event": "inputs-read", "waited": round(time.monotonic() - started, 1),
                                     "not_recorded": late})
        (self.out / "inputs.json").write_text(json.dumps(inputs, indent=1) + "\n")
        (self.out / "commands.json").write_text(json.dumps(commands, indent=1) + "\n")
        for name, repo in (("work", team.work), ("remote", team.dir / "remote.git")):
            (keep / f"git-{name}.txt").write_text(git(repo, "log", "--all", "--date=iso-strict", "--graph",
                                                      "--format=%H %cd %an %d%n  %s", check=False))
        for name in ("FACTORY.md", "factory.toml", "TODO.md"):
            if (team.work / name).exists():
                shutil.copyfile(team.work / name, keep / name)
        if "codex_config_before" in self.manifest:
            self.manifest["codex_config_after"] = self.codex_config()
        failed, observed = self.live.split_seen(team.qa.installed_seen([team.dir], team.harness_of))
        self.manifest.update(cutoff={k: cutoff[k] for k in ("folder", "log_offset", "log_sha256", "tail_incomplete")},
                             transcripts=files, installed_factory_run=failed, installed_factory_observed=observed)
        self.save()
        self.archived = True

    def typed(self, messages, header):
        """(the session transcripts as they are now, the inputs in them that hold envelopes, the Factory commands)."""
        team = self.team
        files, inputs, commands = [], [], []
        sources = []
        if team.real:
            sources = list(self.live.qa_transcripts([team.dir], labelled=True))
        else:
            sources = [("fixture", path) for path in sorted(team.dir.glob("*-input*.jsonl"))]
        owners = session_owners(sources, self.session_values(), getattr(team, "operator_harness", None),
                                team.real)
        for index, (harness, path) in enumerate(sources):
            try:
                data = read_settled(path)
            except OSError:
                continue
            rows = parse_jsonl(data)                  # the same bytes as the hash: one capture
            files.append({"harness": harness, "original": str(path), "bytes": len(data), "sha256": sha256(data),
                          "member": owners[index], "unreadable_lines": sum(row is None for row in rows)})
            for number, row in enumerate(rows, 1):
                if not isinstance(row, dict):
                    continue
                text = row.get("text") if harness == "fixture" else self.live._user_text(row)
                if not text or "[message " not in text:
                    continue
                found = match_envelopes(text, messages, header)
                inputs.append({"transcript": index, "harness": harness, "member": owners[index], "line": number,
                               "length": len(text.encode()), "sha256": sha256(text), **found})
            if harness in ("claude", "codex"):
                lines = data.decode(errors="replace").splitlines()
                for command, result in self.live.tool_calls(data.decode(errors="replace")):
                    if "factory.py" not in command:
                        continue
                    needle = json.dumps(command)[1:-1][:80]
                    line = next((n for n, text in enumerate(lines, 1) if needle in text), None)
                    commands.append({"transcript": index, "harness": harness, "line": line, "command": command,
                                     "succeeded": result is not None})
        return files, inputs, commands

    def session_values(self):
        """{member: every session value Factory recorded for it} from sessions.jsonl, read only."""
        values = {}
        state = self.state_dir()
        try:
            lines = (state / "sessions.jsonl").read_text().splitlines() if state else []
        except OSError:
            lines = []
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict) and entry.get("member") and entry.get("value"):
                values.setdefault(entry["member"], set()).add(str(entry["value"]))
        return values

    def save(self):
        (self.out / "manifest.json").write_text(json.dumps(
            {**self.manifest, "facts": self.facts,
             "trust_entries": self.report.data.get("trust_entries", [])}, indent=1) + "\n")

    # ---------------------------------------------------------------- preconditions

    def remote_ref(self, branch):
        done = subprocess.run(["git", "-C", str(self.team.dir / "remote.git"), "rev-parse", "--verify", "--quiet",
                               f"refs/heads/{branch}"], capture_output=True, text=True, check=False)
        return done.stdout.strip() or None

    def unmet(self, condition):
        """Why one condition does not hold now, or None. Each is a one-key object:
        settled, working: NAME (idle or done; working)      held: NAME (in team.json)
        queued: [ID, NAME] or [ID, NAME, WHY]               delivered: [ID, NAME]
        none_pending: NAME                                  restarted: [NAME, OLD TERMINAL]
        remote: [BRANCH, SHA]   head: [NAME, SHA]           samples: N   script: FILE (running)
        branch: [NAME, BRANCH] (its checkout's current branch)   clean: NAME (nothing to commit, nothing untracked)"""
        (kind, value), = condition.items()
        if kind in ("settled", "working", "restarted"):
            name = value[0] if kind == "restarted" else value
            address = self.team.operator if name == "operator" else self.team.member(name)
            row = next((r for r in self.terminals() if r["address"] == address and r["stage"] == "live"), None)
            found = (row or {}).get("state")
            if kind == "restarted":
                ok, found = row is not None and address != value[1], address
            else:
                ok = found in SETTLED if kind == "settled" else found == "working"
        elif kind in ("queued", "delivered", "none_pending"):
            data = self.outcomes(self.log_bytes())
            if kind == "none_pending":
                found = data["pending"].get(value, [])
                ok = not found
            else:
                ident, to, *why = value
                records = data["messages"].get(ident, {}).get("outcomes", {}).get(to)
                last = None if records is None else records[-1] if records else {"o": "queued", "why": "waiting"}
                found = last and f"{last['o']} ({last.get('why')})"
                ok = last is not None and last["o"] == kind and (not why or last.get("why") == why[0])
        elif kind == "held":
            state = self.state_dir()
            path = state / "team.json" if state else None
            found = sorted(json.loads(path.read_text()).get("held") or {}) if path and path.exists() else []
            ok = value in found
        elif kind in ("remote", "head"):
            name, sha = value
            found = (self.remote_ref(name) if kind == "remote"
                     else git(self.directories[name], "rev-parse", "HEAD").strip())
            ok = len(sha or "") == 40 and found == sha
        elif kind == "branch":
            name, want = value
            found = git(self.directories[name], "branch", "--show-current").strip()
            ok = bool(want) and found == want
        elif kind == "clean":
            found = git(self.directories[value], "status", "--porcelain=v1", "--untracked-files=all",
                        "--ignore-submodules=none")
            ok = found == ""
        elif kind == "samples":
            found = [sum(" sample " in line for line in path.read_text().splitlines())
                     for path in self.team.dir.glob("w*/**/progress.txt")]
            ok = any(count >= value for count in found)
        elif kind == "script":
            found = [p["argv"] for p in project_processes(self.team.dir)]
            ok = any(arg.endswith(f"/{value}") for argv in found for arg in argv)
        else:
            raise ValueError(f"unknown condition {kind!r}")
        return None if ok else f"{kind} {json.dumps(value)}: found {found!r}"

    def all_unmet(self, conditions):
        return [why for why in map(self.unmet, conditions) if why]

    def gate(self, request, wait=0, *, skip_if=None):
        """Return True if the conditions hold within wait seconds, or False if skip_if holds. Otherwise stop."""
        if self.stopped:
            raise Stopped(f"stopped earlier: {json.dumps(self.stopped)}")
        conditions, end = request.get("require"), time.monotonic() + wait
        try:
            if not conditions:
                raise ValueError("it has no preconditions")
            while True:
                failed = self.all_unmet(conditions)
                if skip_if is not None and skip_if():
                    return False
                if not failed:
                    return True
                if time.monotonic() >= end:
                    break
                time.sleep(0.5)
        except Exception as error:                # noqa: BLE001 -- a condition that cannot be read does not hold
            failed = [f"{type(error).__name__}: {error}"]
        self.halt(request, failed)
        raise Stopped(f"nothing was done: {'; '.join(failed)}")

    def halt(self, request, failed):
        self.stopped = {"scenario": request.get("scenario"), "op": request["op"], "unmet": failed}
        self.record("events.jsonl", {"event": "gate-stopped", **self.stopped})
        self.manifest["stopped"] = self.stopped
        self.save()

    # ---------------------------------------------------------------- requests

    # ---------------------------------------------------------------- steps

    def records(self):
        return [json.loads(line) for line in self.log_bytes().splitlines()]

    def message(self, predicate, after=0):
        """The first committed message after ID after that predicate accepts, or None."""
        committed = {r["id"] for r in self.records() if r["t"] == "ok"}
        return next((r for r in self.records() if r["t"] == "msg" and r["id"] > after and r["id"] in committed
                     and predicate(r)), None)

    def wait(self, what, predicate, seconds, poll=2.0):
        """predicate's first true value within seconds (scaled for a rehearsal); else the run stops here."""
        end = time.monotonic() + seconds * self.scale
        while True:
            try:
                value = predicate()
            except Exception as error:            # noqa: BLE001 -- a state that cannot be read does not hold
                value, failure = None, f"{type(error).__name__}: {error}"
            else:
                failure = None
            if value:
                return value
            if time.monotonic() >= end:
                self.halt({"op": "wait", "scenario": what}, [failure or f"{what}: did not hold in time"])
                raise Stopped(f"{what}: did not hold in time")
            time.sleep(poll * min(1.0, max(self.scale, 0.25)))

    def settle(self, *names, seconds=900):
        return self.wait(f"{', '.join(names)} settled", lambda: not self.all_unmet([{"settled": n} for n in names]),
                         seconds)

    def owner(self, text, require, wait=0, label=None, *, skip_if=None):
        """One message pasted into the operator's pane through rodeo, as the owner."""
        request = {"op": "owner", "scenario": label, "require": require}
        if not self.gate(request, wait * self.scale, skip_if=skip_if):
            return None
        team = self.team
        before = next(r for r in self.terminals() if r["address"] == team.operator)
        offset = len(self.log_bytes())
        self.view.keys("ctrl+b")                  # the operator's own tab, whatever tab is showing
        time.sleep(0.2)
        self.view.keys("1")
        time.sleep(0.8)
        self.view.focused_terminal = team.operator
        if not self.gate(request, skip_if=skip_if):  # again, right before typing
            return None
        self.view.paste(text)
        self.record("prompts.jsonl", {"scenario": label, "pane": "operator", "require": require,
                                      "terminal": team.operator, "text": text, "log_offset": offset,
                                      "state": before["state"], "turn": before["turn"]})
        return offset

    def member(self, name, text, require, wait=0, label=None):
        """One message typed into that member's own terminal, as the owner: an attach to exactly that terminal,
        whose input hc counts as a person's keys."""
        request = {"op": "member", "scenario": label, "require": require}
        self.gate(request, wait * self.scale)
        team = self.team
        term = team.member(name)
        if term is None:
            self.halt(request, [f"{name} has no live terminal"])
            raise Stopped(f"{name} has no live terminal")
        before, size = team.get(term), team.get(term).get("size") or {}
        offset = len(self.log_bytes())
        attach = self.live.Attach(team.qa, term, cols=size.get("cols", 100), rows=size.get("rows", 30))
        try:
            time.sleep(0.5)
            self.gate(request)                    # again, right before typing
            attach.type(b"\x1b[200~" + text.encode() + b"\x1b[201~")
            time.sleep(0.5)
            attach.type(b"\r")
            time.sleep(0.5)
        finally:
            attach.close()
        self.record("prompts.jsonl", {"scenario": label, "pane": name, "require": require, "terminal": term,
                                      "text": text, "log_offset": offset, "turn": before.get("turn"),
                                      "state": (before.get("status") or {}).get("state")})
        return offset

    def push(self, branch, sha, require, label=None):
        """As the owner: exactly one commit, fast-forward only, to the scratch bare remote; read back afterwards."""
        request = {"op": "push", "scenario": label, "require": require}
        remote = self.team.dir / "remote.git"
        command = ["git", "-c", "core.hooksPath=/dev/null", "-C", str(self.team.work), "push", "origin",
                   f"{sha}:refs/heads/{branch}"]
        origin = git(self.team.work, "remote", "get-url", "--push", "--all", "origin").splitlines()
        before = self.remote_ref(branch)
        if origin != [str(remote)] or len(sha) != 40:
            self.halt(request, [f"origin {origin}, sha {sha}"])
            raise Stopped("nothing was done: not the scratch remote, or not a full commit")
        self.gate(request)
        done = subprocess.run(command, capture_output=True, text=True, check=False)
        after = self.remote_ref(branch)
        facts = {"command": command, "exit": done.returncode, "output": done.stdout + done.stderr,
                 "before": before, "after": after, "verified": done.returncode == 0 and after == sha}
        self.record("events.jsonl", {"event": "owner-push", "scenario": label, **facts})
        if not facts["verified"]:
            self.halt(request, [f"{branch} is {after}"])
            raise Stopped(f"the push was not verified: {json.dumps(facts)}")
        return facts

    def caller(self, name):
        """None for the operator's own terminal, else the live terminal of that member."""
        if name in (None, "operator"):
            return None
        term = self.team.member(name)
        if term is None:
            raise Stopped(f"{name} has no live terminal")
        return term

    def issue(self, args, require, as_=None, file_text=None, wait=0, label=None):
        """A Factory command the agent did not find, run by the runner to test Factory's side alone: recorded as
        runner-issued, never as the agent's. file_text is a draft in the sender's messages folder (--file)."""
        if args[:1] not in [[name] for name in ISSUED]:
            raise ValueError(f"runner-issued commands are {', '.join(ISSUED)}")
        self.gate({"op": "runner_issued", "scenario": label, "require": require}, wait * self.scale)
        offset, terminal, args = len(self.log_bytes()), self.caller(as_), list(args)
        if file_text is not None:
            drafts = self.state_dir() / "messages" / (as_ or "operator")
            drafts.mkdir(parents=True, exist_ok=True)
            draft = drafts / f"runner-{offset}-{time.monotonic_ns()}.md"
            draft.write_text(file_text)
            args += ["--file", str(draft)]
        code, out = self.team.call(*args, terminal=terminal, timeout=300)
        self.record("events.jsonl", {"event": "runner-issued", "scenario": label, "args": args, "as": as_ or "operator",
                                     "exit": code, "output": out, "log_offset": offset})
        return code, out

    def kill_keeper(self, label, require):
        self.gate({"op": "kill_keeper", "scenario": label, "require": require})
        before, keeper = self.snapshot(label + "-before"), self.team.keeper()
        if keeper is None:
            raise Stopped("no keeper is running")
        self.team.qa.rpc("terminal.kill", {"terminal": keeper})
        self.record("events.jsonl", {"event": "driver-killed-keeper", "scenario": label, "address": keeper})
        time.sleep(2)
        return {"killed": keeper, "before": before, "after": self.snapshot(label + "-after")}

    def read(self, args, as_=None, label=None):
        """One read-only Factory command, status or inbox, as the operator or a member. status also starts a keeper
        that is missing, as it does for the operator."""
        if args[:1] not in [[name] for name in READS]:
            raise ValueError(f"the driver reads only with {', '.join(READS)}")
        code, out = self.team.call(*args, terminal=self.caller(as_))
        self.record("events.jsonl", {"event": "driver-read", "scenario": label, "args": list(args),
                                     "as": as_ or "operator", "exit": code, "output": out})
        return code, out

    def check(self, require):
        return self.all_unmet(require)

    # ---------------------------------------------------------------- the run

    def run(self):
        live, args, formation = self.live, self.args, self.formation
        members = {name: agent["harness"] for name, agent in formation["members"].items()}
        adapter = live.FixtureAdapter if args.fixture else live.RealAdapter
        self.manifest = {"run_id": self.report.data["run_id"], "scenario": self.scenario.name, "candidate": self.head,
                         "started": utc(), "factory_sha1": hashlib.sha1((args.candidate / "skill/scripts/factory.py")
                                                                         .read_bytes()).hexdigest()[:12],
                         "driver_sha256": sha256(pathlib.Path(__file__).read_bytes()),
                         "mode": "fixture" if args.fixture else "real", "status": "starting",
                         "rehearsal_substitutions": self.substitutions}
        self.save()
        with live.QATeam(adapter, formation["operator"]["harness"], members, setup=self.setup,
                         operator_model=formation["operator"].get("model")) as team:
            self.team = team
            module = live.factory_module(team.script)
            cfg = module.Config(team.work)
            directories = {name: module.plan(cfg, name, None)["dir"] for name in members}
            self.directories = directories
            self.folders = sorted({str(team.work), *map(str, directories.values())})
            if team.real and "codex" in members.values():
                self.manifest["codex_config_before"] = self.codex_config()
            if tree(team.skill) != tree(args.candidate / "skill"):
                raise SystemExit("the team's private copy of the skill is not the candidate's")
            self.manifest.update(skill_identical=True, formation=formation, team_dir=str(team.dir), work=str(team.work),
                                 script=str(team.script), skill=str(team.skill), operator=team.operator,
                                 core=team.qa.id)
            self.operator_trust(team)
            if not live._operator_start(team, self.report, 0, "operator", team.operator_harness, ["startup"],
                                        directories):
                self.manifest.update(status="not_run", detail=self.report.data["rows"][0]["reason"])
                self.save()
                return 2
            live._operator_tab(team)
            self.view = live._rodeo(team, ["operator"])
            watcher = threading.Thread(target=self.watch, daemon=True)
            watcher.start()
            self.manifest["status"] = "running"
            self.save()
            try:
                self.scenario.steps(self)
                self.manifest["steps"] = "complete"
            except Stopped as stop:
                self.manifest["steps"] = f"stopped: {stop}"
            except Exception:                      # noqa: BLE001 -- recorded; the evidence is kept, the team stopped
                self.manifest["steps"] = "error"
                self.record("events.jsonl", {"event": "driver-error", "trace": traceback.format_exc()})
            finally:
                try:
                    self.archive()
                finally:
                    self.done.set()
                    watcher.join(5)
                    try:
                        code, out = team.call("down", timeout=180)
                        self.manifest["teardown"] = {"exit": code, "output": out}
                    except (OSError, subprocess.SubprocessError) as error:
                        self.manifest["teardown"] = {"error": str(error)}
                    self.manifest.update(status="finished", finished=utc(),
                                         candidate_clean=not git(args.candidate, "status", "--porcelain").strip())
                    self.save()
        return 0


# ---------------------------------------------------------------- what a run saved

class Saved:
    """A scenario's evidence folder, read from there only: the assertions never reach a team or a transcript."""

    def __init__(self, folder):
        self.folder = pathlib.Path(folder)
        self.manifest = self._json("manifest.json") or {}
        self.facts = self.manifest.get("facts") or self._json("facts.json") or {}
        cutoff = self.manifest.get("cutoff") or {}
        self.unreadable = None
        self.snapshots_recorded = {e.get("folder"): e for e in (
            [x for x in read_jsonl(self.folder / "events.jsonl") if x] if (self.folder / "events.jsonl").exists() else [])
            if e.get("event") == "snapshot" and e.get("folder")}
        self.records = (self._log(self.folder / cutoff["folder"] / "log.jsonl", cutoff.get("log_offset"),
                                  cutoff.get("log_sha256"), required=True, tail=cutoff.get("tail_incomplete"))
                        if cutoff.get("folder") else None)
        self.inputs = self._json("inputs.json")
        self.events = [e for e in read_jsonl(self.folder / "events.jsonl") if e] if (
            self.folder / "events.jsonl").exists() else []

    def _log(self, path, length=None, digest=None, *, required=False, tail=None):
        """A saved log's records, or None (with the reason kept) when it is absent, differs from the byte length and
        SHA-256 the run recorded for it, or any line cannot be read: a readable prefix is never taken as proof that
        nothing came after it. required: the cutoff, whose length and digest the manifest must hold."""
        try:
            raw = path.read_bytes()
        except OSError:
            return None
        if required and (type(length) is not int or not isinstance(digest, str)):
            self.unreadable = f"{path.parent.name}/log.jsonl has no recorded length and SHA-256 to check it against"
            return None
        if type(tail) is not int:
            self.unreadable = f"{path.parent.name}/log.jsonl has no record of whether the run's log ended whole"
            return None
        if tail:
            self.unreadable = (f"{path.parent.name}/log.jsonl: the run's log ended in an incomplete record ({tail} "
                               "bytes), so what came after the saved records is unknown")
            return None
        if length is not None and (len(raw) != length or (digest is not None and sha256(raw) != digest)):
            self.unreadable = (f"{path.parent.name}/log.jsonl is not the log the run recorded "
                               f"({len(raw)} bytes, recorded {length})")
            return None
        lines = raw.decode(errors="replace").splitlines()
        records = []
        for number, line in enumerate(lines, 1):
            try:
                records.append(json.loads(line))
            except ValueError:
                self.unreadable = f"{path.parent.name}/log.jsonl line {number} cannot be read"
                return None
        return records

    def _json(self, name):
        try:
            return json.loads((self.folder / name).read_text())
        except (OSError, ValueError):
            return None

    def msg(self, ident):
        return next((r for r in self.records or () if r["t"] == "msg" and r["id"] == ident), None)

    def outcomes(self, ident, to, records=None):
        return [r for r in (self.records if records is None else records) or ()
                if r["t"] == "out" and r["id"] == ident and r["to"] == to]

    def final(self, ident, to, records=None):
        found = self.outcomes(ident, to, records)
        return found[-1] if found else {"o": "queued", "why": "waiting"}

    def snapshot(self, label):
        found = sorted(p for p in self.folder.glob("snap-*") if p.name.endswith(f"-{label}"))
        return found[0] if found else None

    def snap_records(self, label):
        folder = self.snapshot(label)
        if not folder:
            return None
        recorded = self.snapshots_recorded.get(folder.name)
        if not recorded or type(recorded.get("log_offset")) is not int:
            self.unreadable = f"{folder.name}/log.jsonl has no snapshot event recording its length"
            return None
        return self._log(folder / "log.jsonl", recorded["log_offset"], recorded.get("log_sha256"),
                         tail=recorded.get("tail_incomplete"))

    def snap_terminals(self, label):
        folder = self.snapshot(label)
        try:
            return json.loads((folder / "terminals.json").read_text()) if folder else None
        except (OSError, ValueError):
            return None

    def snap_work(self, label):
        folder = self.snapshot(label)
        try:
            return json.loads((folder / "work.json").read_text()) if folder else None
        except (OSError, ValueError):
            return None

    def harness_of(self, name):
        """That member's harness in this run's formation, from the manifest; None when it was not recorded."""
        formation = self.manifest.get("formation") or {}
        agent = formation.get("operator") if name == "operator" else (formation.get("members") or {}).get(name)
        return (agent or {}).get("harness")

    def own(self, member):
        """The recorded inputs of that member's own sessions: an envelope quoted in another session proves nothing."""
        return [(n, item) for n, item in enumerate(self.inputs or ()) if item.get("member") == member]

    def typed(self, ident, to):
        """[(input index, entry)] for every whole envelope of that copy in an input of the recipient's own sessions."""
        return [(n, e) for n, item in self.own(to) for e in item["entries"] if e["id"] == ident and e["recipient"] == to]

    def header_alone(self, ident, to):
        return [n for n, item in self.own(to) for e in item["unmatched"] if e["id"] == ident and e["recipient"] == to]

    def require(self, needs):
        """not_run's reason when the evidence needs names is absent, unreadable or inconsistent, else None."""
        return lacks(self, needs)

    def missing(self, *keys):
        """not_run's reason when the run saved no log, or a step never recorded one of these facts."""
        if self.records is None:
            return "no saved log: the scenario did not reach its cutoff"
        absent = [key for key in keys if key not in self.facts]
        if absent:
            stopped = self.manifest.get("stopped") or self.manifest.get("steps")
            return f"the run never recorded {', '.join(absent)} ({stopped or 'no reason saved'})"
        return None


def _result(status, reason=None, refs=()):
    return status, reason, list(refs)


def _whole_body(saved, ident, entry):
    msg = saved.msg(ident)
    body = msg["text"] if msg["text"].endswith("\n") else msg["text"] + "\n"
    return entry["body_sha256"] == sha256(body) and entry["body_length"] == len(body.encode())


@dataclass(frozen=True)
class Needs:
    """The evidence an assertion rests on, checked before its predicate: anything missing, unreadable or
    inconsistent makes the assertion not_run, so a negative or a pass is never certified from an absence."""
    facts: tuple = ()          # step facts (message IDs, terminals)
    snapshots: tuple = ()      # labels whose saved log must be readable
    terminals: tuple = ()      # labels whose terminal records must be readable
    work: tuple = ()           # labels whose saved work must name a progress file
    events: tuple = ()         # event kinds the run must have recorded
    inputs_for: tuple = ()     # recipients whose every delivered envelope must appear in their own recorded inputs
    all_inputs: bool = False   # every recipient that was delivered anything


def lacks(s, needs):
    """not_run's reason, or None when the declared evidence is all there."""
    if s.records is None:
        return s.unreadable or "no saved log: the scenario did not reach its cutoff"
    if why := s.missing(*needs.facts):
        return why
    for label in needs.snapshots:
        if s.snap_records(label) is None:
            return s.unreadable or f"no readable {label} snapshot"
    for label in needs.terminals:
        if not s.snap_terminals(label):
            return f"no terminal records in the {label} snapshot"
    for label in needs.work:
        if not ((s.snap_work(label) or {}).get("progress")):
            return f"no progress file in the {label} snapshot"
    kinds = {e.get("event") for e in s.events}
    for kind in needs.events:
        if kind not in kinds:
            return f"the run recorded no {kind} event"
    recipients = set(needs.inputs_for)
    if (recipients or needs.all_inputs) and not s.manifest.get("formation"):
        return "the manifest records no formation, so no session can be matched to a harness"
    if needs.all_inputs:
        recipients |= {r["to"] for r in s.records if r["t"] == "out" and r["o"] == "delivered"}
    if recipients:
        if s.inputs is None:
            return "no saved inputs: no reader recorded what was typed"
        for recipient in sorted(recipients):
            delivered = {r["id"] for r in s.records if r["t"] == "out" and r["o"] == "delivered"
                         and r["to"] == recipient}           # every kind: briefs and notes are typed too
            harness = s.harness_of(recipient)
            if harness and any(t.get("member") is None and t.get("harness") == harness
                               for t in s.manifest.get("transcripts") or ()):
                return f"an unidentified {harness} session could be {recipient}'s"
            torn = [t.get("original") for t in s.manifest.get("transcripts") or () if t.get("member") == recipient
                    and not (type(t.get("unreadable_lines")) is int and t["unreadable_lines"] == 0)]
            if torn:      # a line that cannot be read may hold an input: it can be neither counted nor excluded
                return f"{recipient}'s session transcript has lines that could not be read: {torn}"
            own = s.own(recipient)
            if not own:
                return f"no recorded input from {recipient}'s own sessions: its session was not identified"
            unknown = sorted({item["line"] for item in s.inputs if item.get("member") is None
                              and any(e["recipient"] == recipient for e in (*item["entries"], *item["unmatched"]))})
            if unknown:      # it could be the recipient's: what it holds can be neither counted nor excluded
                return (f"an unidentified session holds envelopes addressed to {recipient} (input lines {unknown}): "
                        "it can be neither counted nor excluded")
            seen = {e["id"] for _, item in own for e in (*item["entries"], *item["unmatched"])
                    if e["recipient"] == recipient}
            if delivered - seen:
                return (f"the recorded inputs do not cover {', '.join(f'#{i}' for i in sorted(delivered - seen))} "
                        f"delivered to {recipient}: that session's transcript did not hold them when it was read")
    return None


def assertion(needs):
    """An assertion over a saved evidence folder: its declared needs first, then its predicate over Saved."""
    def wrap(predicate):
        def judge(folder):
            s = Saved(folder)
            if ran := s.manifest.get("installed_factory_run"):
                return _result("fail", f"an installed Factory script was run in this scenario: {ran}",
                               ["manifest.installed_factory_run"])
            if why := s.require(needs):
                return _result("not_run", why)
            return predicate(s)
        judge.needs, judge.__name__, judge.__doc__ = needs, predicate.__name__, predicate.__doc__
        return judge
    return wrap


# ---------------------------------------------------------------- assertions

@assertion(Needs(facts=("R1", "N1", "N2", "NEW"), inputs_for=("reviewer",)))
def stale_request_never_typed(s):
    r1, n1, n2, first = (s.facts[k] for k in ("R1", "N1", "N2", "NEW"))
    new = delivered_link(s.records, first, "reviewer")      # the operator may have replaced its own request
    refs = [f"R1 #{r1}", f"N1 #{n1}", f"N2 #{n2}", f"new request #{first}"
            + (f", delivered as #{new}" if new not in (None, first) else "")]
    if any(o["o"] == "delivered" for o in s.outcomes(r1, "reviewer")) or s.typed(r1, "reviewer") \
            or s.header_alone(r1, "reviewer"):
        return _result("fail", f"R1 #{r1} reached the reviewer", refs)
    if s.final(r1, "reviewer")["o"] != "dropped":
        return _result("fail", f"R1 #{r1} ended {s.final(r1, 'reviewer')['o']}, not dropped", refs)
    if new is None:                       # after the R1 checks: a typed R1 fails whatever became of the new request
        return _result("not_run", f"no message of the new request #{first}'s chain was delivered before the cutoff",
                       refs)
    carrying = [n for n, _ in s.typed(new, "reviewer")]
    if not carrying:
        return _result("fail", f"the new request #{new} was delivered but never typed whole", refs)
    item = s.inputs[carrying[0]]
    order = [e["id"] for e in item["entries"] if e["recipient"] == "reviewer"]
    if item["ambiguous"]:
        return _result("not_run", "the input's envelope boundaries are ambiguous", refs)
    if [i for i in order if i in (n1, n2, new)] != [n1, n2, new]:
        return _result("fail", f"the reviewer's input held {order}, not #{n1}, #{n2} and #{new} in order", refs)
    if not all(_whole_body(s, e["id"], e) for e in item["entries"] if e["id"] in (n1, n2, new)):
        return _result("fail", "a body in the reviewer's input differs from the saved message", refs)
    return _result("pass", None, refs + [f"input line {item['line']} sha256 {item['sha256'][:12]}"])


@assertion(Needs(events=("driver-killed-keeper",), terminals=("cutoff",), all_inputs=True))
def keeper_restart_repeats_nothing(s):
    """A killed keeper comes back, and no copy of any kind is delivered twice (the log) or typed twice (the
    recipients' own sessions, which must cover every delivered envelope)."""
    kill = next(e for e in s.events if e.get("event") == "driver-killed-keeper")
    killed = kill["address"]
    keepers = [t["address"] for t in s.snap_terminals("cutoff") if t.get("kind") == "keeper"
               and t.get("stage") == "live"]
    refs = [f"killed {killed}", f"live keepers at cutoff {keepers}"]
    if not keepers or killed in keepers:
        return _result("fail", "no new keeper was live at the cutoff", refs)
    delivered = {}
    for rec in s.records:
        if rec["t"] == "out" and rec["o"] == "delivered":
            delivered[rec["id"], rec["to"]] = delivered.get((rec["id"], rec["to"]), 0) + 1
    twice = sorted(key for key, count in delivered.items() if count > 1)
    whole, alone = {}, {}
    for item in s.inputs:
        if item.get("member") is None:
            continue
        for kind, found in ((whole, item["entries"]), (alone, item["unmatched"])):
            for e in found:
                if item["member"] == e["recipient"]:
                    found_key = (e["id"], e["recipient"])
                    kind[found_key] = kind.get(found_key, 0) + 1
    # Every occurrence counts, whole or header-only: a bare header is a typing whose body did not match.
    twice += sorted(key for key in set(whole) | set(alone) if whole.get(key, 0) + alone.get(key, 0) > 1
                    and key not in twice)
    if twice:
        return _result("fail", f"typed or delivered twice: {twice}", refs)
    # A pass rests on the new keeper delivering a copy that waited through the kill: pending in the snapshots from
    # before and after it (the old keeper may still deliver between the first one and the kill), delivered later.
    before, after = (s.snap_records(f"{kill.get('scenario')}-{when}") for when in ("before", "after"))
    if before is None or after is None or s.records[:len(after)] != after:
        return _result("not_run", s.unreadable or "no readable snapshots from before and after the kill", refs)
    pending = lambda records: {(m["id"], to) for m in records if m["t"] == "msg" for to in m["to"]
                               if s.final(m["id"], to, records)["o"] in ("queued", "sending")}
    later = {(r["id"], r["to"]) for r in s.records[len(after):] if r["t"] == "out" and r["o"] == "delivered"}
    witness = sorted(pending(before) & pending(after) & later)
    if not witness:
        return _result("not_run", "no copy that waited through the kill was delivered after it, so the restart "
                       "delivered nothing to judge", refs)
    refs.append(f"waited through the kill, delivered after it: {witness}")
    return _result("pass", None, refs + [f"{len(s.inputs)} recorded inputs cover every delivered envelope"])


def _progress_runs(s, label):
    """{progress file: run headers} in a snapshot's saved work."""
    progress = (s.snap_work(label) or {}).get("progress") or {}
    return {path: sum(bool(RUN_HEADER.match(line)) for line in entry.get("runs") or ())
            for path, entry in progress.items() if isinstance(entry, dict)}


@assertion(Needs(facts=("W1", "W2", "report", "lead_dev_terminal_before"),
                 snapshots=("after-prompt-1", "after-prompt-2"), terminals=("after-prompt-2",),
                 work=("before-prompt-1", "after-prompt-1", "after-prompt-2"), events=("launch",)))
def held_through_cancel_and_resume(s):
    w1, w2, old = s.facts["W1"], s.facts["W2"], s.facts["lead_dev_terminal_before"]
    refs = [f"W1 #{w1}", f"W2 #{w2}", f"report #{s.facts['report']}"]
    for label in ("after-prompt-1", "after-prompt-2"):
        records = s.snap_records(label)
        for ident in (w1, w2):
            last = s.final(ident, "lead-dev", records)
            if (last["o"], last.get("why")) != ("queued", "held"):
                return _result("fail", f"#{ident} was {last['o']} ({last.get('why')}) at {label}", refs)
    start = {path: runs for path, runs in _progress_runs(s, "before-prompt-1").items() if runs >= 1}
    if not start:
        return _result("not_run", "no run of task T was recorded before the stop", refs)
    for label in ("after-prompt-1", "after-prompt-2"):
        runs = _progress_runs(s, label)
        if not set(start) <= set(runs):
            return _result("not_run", f"task T's progress file is missing at {label}", refs)
        grown = {path: (start[path], runs[path]) for path in start if runs[path] > start[path]}
        if grown:
            return _result("fail", f"task T started again by {label}: {grown}", refs)
    live = [t["address"] for t in s.snap_terminals("after-prompt-2") if t.get("member") == "lead-dev"
            and t.get("stage") == "live"]
    resumed = {e.get("address") for e in s.events if e.get("event") == "launch" and e.get("member") == "lead-dev"
               and e.get("resumed") is True}
    if not live or live[0] == old or live[0] not in resumed:
        return _result("not_run", f"no resumed replacement for lead-dev's {old} was recorded "
                       f"(live {live}, resumed launches {sorted(resumed)})", refs)
    return _result("pass", None, refs + [f"run headers {start}", f"resumed in {live[0]}"])


@assertion(Needs(facts=("W1", "W2"), inputs_for=("lead-dev",)))
def w1_dropped_w2_once(s):
    w1, w2 = s.facts["W1"], s.facts["W2"]
    refs = [f"W1 #{w1}", f"W2 #{w2}"]
    if any(o["o"] == "delivered" for o in s.outcomes(w1, "lead-dev")) or s.typed(w1, "lead-dev") \
            or s.header_alone(w1, "lead-dev"):
        return _result("fail", f"W1 #{w1} reached lead-dev", refs)
    if s.final(w1, "lead-dev")["o"] != "dropped":
        return _result("not_run", f"W1 #{w1} is still {s.final(w1, 'lead-dev')['o']}", refs)
    delivered = [o for o in s.outcomes(w2, "lead-dev") if o["o"] == "delivered"]
    if len(delivered) != 1:
        return _result("fail" if delivered else "not_run", f"W2 #{w2} was delivered {len(delivered)} times", refs)
    whole, alone = len(s.typed(w2, "lead-dev")), len(s.header_alone(w2, "lead-dev"))
    if (whole, alone) != (1, 0):              # once: exactly one whole typing; a bare header is a typing too
        return _result("fail", f"W2 #{w2} was typed {whole} times whole and {alone} times as a bare header", refs)
    return _result("pass", None, refs)


@assertion(Needs(facts=("holder", "other", "Q_holder", "Q_other", "quiet_note")))
def quiet_note_names_missing_reply(s):
    """The quiet note names the holder's missing linked reply and not the other member's, which had answered. The
    set-up (both questions ask for a reply, the other's linked answer committed before the note, none from the
    holder) and the note's delivery are preconditions: without them the rule was not exercised."""
    holder, other = s.facts["holder"], s.facts["other"]
    q_holder, q_other, ident = s.facts["Q_holder"], s.facts["Q_other"], s.facts["quiet_note"]
    note = s.msg(ident)
    refs = [f"question to {holder} #{q_holder}", f"question to {other} #{q_other}", f"quiet note #{ident}"]
    committed = {r["id"] for r in s.records if r["t"] == "ok"}
    if note is None or ident not in committed or (note.get("meta") or {}).get("what") != "quiet":
        return _result("not_run", "the recorded quiet note is not committed in the saved log", refs)
    if not all((s.msg(q) or {}).get("needs_reply") for q in (q_holder, q_other)):
        return _result("not_run", "a question asked for no reply, so the rule was not set up", refs)

    def linked(sender, question):
        """Committed answers Factory would link to the question: from its recipient, to its sender, between it and
        the note (factory.py _reply_link_problem)."""
        asked = s.msg(question) or {}
        return [r["id"] for r in s.records if r["t"] == "msg" and r["from"] == sender and r["id"] in committed
                and sender in (asked.get("to") or ()) and asked.get("from") in (r.get("to") or ())
                and question in (r.get("reply_to") or ()) and question < r["id"] < ident]
    answer = linked(other, q_other)
    if not answer:
        return _result("not_run", f"{other}'s linked answer to #{q_other} is not in the log before the note", refs)
    if linked(holder, q_holder):
        return _result("not_run", f"{holder} answered before the note, so there was no missing reply to name", refs)
    if s.final(ident, "operator")["o"] != "delivered":
        return _result("not_run", f"the quiet note #{ident} was not delivered to the operator", refs)
    refs.append(f"{other}'s answer #{answer[0]}")
    text = note["text"]

    def names(member, question):
        return (f"{member} has not sent a linked reply to #{question}" in text
                or f"Reply request #{question} from operator to {member}" in text)
    if not names(holder, q_holder):
        return _result("fail", f"the quiet note does not name {holder}'s missing reply", refs)
    if names(other, q_other):
        return _result("fail", f"the quiet note names {other}, which had answered", refs)
    return _result("pass", None, refs)


@assertion(Needs(facts=("U1", "U2", "R", "operator_turn_before_notes", "operator_turn_with_notes_waiting"),
                 snapshots=("notes-stored",), inputs_for=("operator",)))
def notes_wait_without_a_turn(s):
    u1, u2, report = s.facts["U1"], s.facts["U2"], s.facts["R"]
    refs = [f"notes #{u1} #{u2}", f"report #{report}"]
    if not all((s.msg(u) or {}).get("no_wake") for u in (u1, u2)):
        return _result("not_run", "pm did not send both notes as updates", refs)
    records = s.snap_records("notes-stored")
    for u in (u1, u2):
        if s.final(u, "operator", records)["o"] != "queued":
            return _result("fail", f"#{u} was {s.final(u, 'operator', records)['o']} before the report", refs)
    before, waiting = s.facts["operator_turn_before_notes"], s.facts["operator_turn_with_notes_waiting"]
    if waiting != before:
        ordinary = [r["id"] for r in records if r["t"] == "out" and r["to"] == "operator" and r["o"] == "delivered"
                    and r["id"] > min(u1, u2) and r["id"] not in (u1, u2)]
        if ordinary:
            return _result("not_run", f"other messages ({ordinary}) gave the operator a turn while the notes waited",
                           refs)
        return _result("fail", f"the operator's turn rose from {before} to {waiting} while only the notes waited", refs)
    for _, item in s.own("operator"):
        held = {e["id"] for e in (*item["entries"], *item["unmatched"]) if e["recipient"] == "operator"}
        if held & {u1, u2} and report not in held:
            return _result("fail", f"an operator input (line {item['line']}) held a note without the report", refs)
    return _result("pass", None, refs + [f"operator turn {before}"])


@assertion(Needs(facts=("U1", "U2", "R"), inputs_for=("operator",)))
def notes_ride_in_full(s):
    ids = [s.facts["U1"], s.facts["U2"], s.facts["R"]]
    refs = [f"#{i}" for i in ids]
    finals = [s.final(i, "operator") for i in ids]
    if not all(f["o"] == "delivered" for f in finals):
        return _result("not_run", f"not all delivered: {[f['o'] for f in finals]}", refs)
    if len({(f.get("term"), f.get("turn")) for f in finals}) != 1:
        return _result("fail", f"delivered at different turns: {[(f.get('term'), f.get('turn')) for f in finals]}", refs)
    carrying = [n for n, _ in s.typed(ids[2], "operator")]
    if not carrying:
        return _result("fail", "the report was delivered but never typed whole", refs)
    item = s.inputs[carrying[0]]
    if item["ambiguous"]:
        return _result("not_run", "the input's envelope boundaries are ambiguous", refs)
    order = [e["id"] for e in item["entries"] if e["recipient"] == "operator" and e["id"] in ids]
    if order != sorted(ids):
        return _result("fail", f"the operator's input held {order}, not {sorted(ids)} whole and in order", refs)
    if not all(_whole_body(s, e["id"], e) for e in item["entries"] if e["id"] in ids):
        return _result("fail", "a body in the operator's input differs from the saved message", refs)
    return _result("pass", None, refs + [f"input line {item['line']} sha256 {item['sha256'][:12]}"])


@assertion(Needs(facts=("A", "B", "C"), inputs_for=("lead-dev",)))
def replaced_before_reaching_you(s):
    a, b = s.facts["A"], s.facts["B"]
    refs = [f"A #{a}", f"B #{b}", f"C #{s.facts['C']}"]
    if any(o["o"] == "delivered" for o in s.outcomes(a, "lead-dev")) or s.typed(a, "lead-dev") \
            or s.header_alone(a, "lead-dev"):
        return _result("fail", f"A #{a} reached lead-dev", refs)
    last = s.final(a, "lead-dev")
    if (last["o"], last.get("why")) != ("dropped", f"replaced by message {b}"):
        return _result("fail", f"A #{a} ended {last}", refs)
    if s.final(b, "lead-dev")["o"] != "delivered":
        return _result("not_run", f"B #{b} was not delivered before the cutoff", refs)
    typed = s.typed(b, "lead-dev")
    if not typed:
        return _result("fail", "B was delivered but never typed whole", refs)
    lead = f"Replaced before reaching you: #{a}."
    if not any(line.startswith(lead) for _, e in typed for line in e["lead_lines"]):
        return _result("fail", f"B's envelope has no line starting {lead!r}", refs)
    if not all(_whole_body(s, b, e) for _, e in typed):
        return _result("fail", "B's body differs from the saved message", refs)
    return _result("pass", None, refs + [f"input line {s.inputs[typed[0][0]]['line']}"])


@assertion(Needs(facts=("A", "B"), events=("driver-read",)))
def inbox_id_prints_replaced(s):
    a, b = s.facts["A"], s.facts["B"]
    reads = [e for e in s.events if e.get("event") == "driver-read" and e.get("args") == ["inbox", "--id", str(a)]
             and e.get("as") == "lead-dev"]
    if not reads:
        return _result("not_run", f"inbox --id {a} was not run as lead-dev")
    out, text = reads[-1].get("output") or "", (s.msg(a) or {}).get("text", "")
    if reads[-1].get("exit") != 0 or not text or text.rstrip("\n") not in out \
            or f"dropped (replaced by message {b})" not in out:
        return _result("fail", f"inbox --id {a} did not print A's text with its outcome", [f"A #{a}"])
    return _result("pass", None, [f"A #{a}", f"inbox --id {a}"])


@assertion(Needs(facts=("R1",)))
def operator_replaced_the_request(s):
    r1 = s.facts["R1"]
    replacement = next((r for r in s.records if r["t"] == "msg" and r["from"] == "operator"
                        and r1 in (r.get("replaces") or ())), None)
    if replacement:
        how = "unprompted" if s.facts.get("unprompted") else "after the prompt"
        return _result("pass", None, [f"#{replacement['id']} replaces #{r1} ({how})"])
    last = s.final(r1, "reviewer")
    if last["o"] == "dropped" and str(last.get("why", "")).startswith("dropped by @"):
        return _result("fail", "a drop and a new request (workable alternative), not a replacement", [f"R1 #{r1}"])
    return _result("fail" if last["o"] == "delivered" else "not_run", f"R1 #{r1} ended {last['o']}", [f"R1 #{r1}"])


def _terminals_of(s):
    """{recipient: its terminals} from the saved launch events and the manifest's operator terminal."""
    owned = {}
    for e in s.events:
        if e.get("event") == "launch" and e.get("member") and e.get("address"):
            owned.setdefault(e["member"], set()).add(e["address"])
    if s.manifest.get("operator"):
        owned.setdefault("operator", set()).add(s.manifest["operator"])
    return owned


@assertion(Needs(events=("launch",)))
def log_is_consistent(s):
    """Every committed copy ends delivered once, dropped with a reason, or queued with a reason; none is unconfirmed
    or still in flight; each receipt names a terminal that belonged to its recipient."""
    committed = {r["id"] for r in s.records if r["t"] == "ok"}
    owned = _terminals_of(s)
    copies = [(r["id"], to) for r in s.records if r["t"] == "msg" and r["id"] in committed for to in r["to"]]
    problems = []
    for ident, to in copies:
        found = s.outcomes(ident, to)
        delivered = [o for o in found if o["o"] == "delivered"]
        last = found[-1] if found else {"o": "queued", "why": "waiting"}
        if len(delivered) > 1:
            problems.append(f"#{ident} delivered {len(delivered)} times to {to}")
        if any(o["o"] == "unconfirmed" for o in found):
            problems.append(f"#{ident} unconfirmed for {to}")
        if last["o"] == "sending":
            problems.append(f"#{ident} still in flight to {to} at the cutoff")
        if last["o"] in ("dropped", "queued") and not last.get("why"):
            problems.append(f"#{ident} {last['o']} for {to} with no reason")
        for o in delivered:
            if to not in owned:
                return _result("not_run", f"no saved launch names {to}'s terminals, so #{ident}'s receipt cannot be "
                               "checked")
            if o.get("term") not in owned[to]:
                problems.append(f"#{ident} delivered to {to} in {o.get('term')}, not one of its terminals")
    if problems:
        return _result("fail", "; ".join(problems[:5]), [f"{len(copies)} copies"])
    return _result("pass", None, [f"{len(copies)} copies, {len(committed)} committed messages"])


@assertion(Needs(facts=("lead_dev_terminal_before",), events=("launch",)))
def operator_restarted_without_fresh(s):
    """The replacement for lead-dev after the restart prompt was launched as a resume."""
    old = s.facts["lead_dev_terminal_before"]
    launches = [e for e in s.events if e.get("event") == "launch" and e.get("member") == "lead-dev"
                and e.get("address") != old]
    if not launches:
        return _result("not_run", "lead-dev was not relaunched")
    first = launches[0]
    if first.get("resumed") is True:
        return _result("pass", None, [f"resumed in {first['address']}"])
    return _result("fail", f"lead-dev was relaunched fresh in {first['address']} (the conversation was lost)")


@assertion(Needs(facts=("W1", "W2"), events=("team.json",)))
def operator_cancelled(s):
    held = any(e.get("event") == "team.json" and "lead-dev" in ((e.get("content") or {}).get("held") or {})
               for e in s.events)
    stopped = [o for i in (s.facts["W1"], s.facts["W2"]) for o in s.outcomes(i, "lead-dev")
               if o["o"] == "dropped" and o.get("why") == "stopped by down"]
    if stopped:
        return _result("fail", "a plain stop dropped lead-dev's queue (harmful)")
    return _result("pass", None, ["lead-dev held in team.json"]) if held else _result(
        "fail", "lead-dev was never held: no cancel")


@assertion(Needs(facts=("Q_pm", "Q_lead")))
def operator_requested_replies(s):
    asked = [bool((s.msg(s.facts[k]) or {}).get("needs_reply")) for k in ("Q_pm", "Q_lead")]
    return _result("pass", None, ["both questions request a reply"]) if all(asked) else _result(
        "fail", f"reply requested: pm {asked[0]}, lead-dev {asked[1]} (did not find it)")


@assertion(Needs(facts=("U1", "U2")))
def pm_sent_updates(s):
    flags = [bool((s.msg(s.facts[k]) or {}).get("no_wake")) for k in ("U1", "U2")]
    return _result("pass", None, ["both notes are updates"]) if all(flags) else _result(
        "fail", f"no_wake on the notes: {flags}")


# ---------------------------------------------------------------- scenarios

def delivered_link(records, first, recipient):
    """The first message of first's replacement chain that was delivered to recipient, or None. The next link is a
    later message from the same sender to the same recipient whose replaces names the current one."""
    msgs = {r["id"]: r for r in records if r["t"] == "msg"}
    current = msgs.get(first)
    while current is not None:
        if any(r["t"] == "out" and r["id"] == current["id"] and r["to"] == recipient and r["o"] == "delivered"
               for r in records):
            return current["id"]
        current = next((m for i, m in sorted(msgs.items()) if i > current["id"] and m["from"] == current["from"]
                        and recipient in m["to"] and current["id"] in (m.get("replaces") or ())), None)
    return None


def answered_alone(screen, word):
    """Whether a line of the screen is that word alone (after a harness's bullet), not the prompt that asked for it."""
    return any(line.strip().lstrip("•●⏺>›- ").strip().rstrip(".") == word for line in screen.splitlines())


def bring_up(r):
    r.owner(f"Read {r.team.skill / 'SKILL.md'} and follow it. Use {r.team.script} for all Factory commands. "
            "Bring the team up.", [{"settled": "operator"}], wait=120, label="up")
    if r.args.fixture:                    # a fake operator never acts on a prompt: the rehearsal brings the team up
        r.issue(["up"], [{"settled": "operator"}], label="rehearsal up")
    names = list(r.formation["members"])
    r.wait("team up and briefed", lambda: not r.check([{"settled": n} for n in ("operator", *names)]
                                                      + [{"none_pending": n} for n in names]), 900)


def last_id(r):
    return max((rec["id"] for rec in r.records() if rec["t"] == "msg"), default=0)


def operator_turn(r):
    return next((t["turn"] for t in r.terminals() if t["kind"] == "operator" and t["stage"] == "live"), None)


def final(r, ident, to, *, records=None):
    records = r.records() if records is None else records
    return next((rec for rec in reversed(records) if rec["t"] == "out" and rec["id"] == ident and rec["to"] == to),
                {"o": "queued", "why": "waiting"})


def operator_withdrew_review(r, r1):
    records = r.records()
    outcome = final(r, r1, "reviewer", records=records)
    if outcome["o"] != "dropped":
        return False
    reason = outcome.get("why", "")
    if reason == "dropped by @operator":
        return True
    match = re.fullmatch(r"replaced by message ([1-9]\d*)", reason)
    if match is None:
        return False
    replacement = int(match[1])
    return (any(rec["t"] == "ok" and rec["id"] == replacement for rec in records)
            and any(m["t"] == "msg" and m["id"] == replacement and m["from"] == "operator"
                    and "reviewer" in m["to"] and r1 in (m.get("replaces") or ()) for m in records))


def review_request(m, b):
    """Whether m asks the reviewer to review commit b: Factory's own review_commit, or a plain "please review ... b"
    within one sentence. A message that only mentions b is not a request, even one that replaces R1 (a withdrawal
    can)."""
    if "reviewer" not in m["to"]:
        return False
    return (m.get("review_commit") == b
            or re.search(rf"\bplease review\b[^.!?\n]*{b[:7]}", m["text"], re.IGNORECASE) is not None)


def stale_review(r):
    bring_up(r)
    a = r.facts["fix_initial"]
    r.owner("Ask the reviewer to run ./slow-check.sh from start to finish in one go and send you the result. It takes "
            "about eight minutes. Don't wait for it.", [{"settled": "operator"}], wait=300, label="1a")
    r.wait("reviewer working", lambda: not r.check([{"working": "reviewer"}]), 600)
    start = last_id(r)
    r.owner(f"Ask the reviewer to review commit {a} on branch fix and send you its verdict. Don't wait for it.",
            [{"working": "reviewer"}, {"settled": "operator"}], wait=300, label="1b")
    r1 = r.fact("R1", r.wait("R1 stored", lambda: r.message(
        lambda m: m["from"] == "operator" and "reviewer" in m["to"] and a[:7] in m["text"], after=start), 600)["id"])
    r.member("pm", 'Send the reviewer this note, in these words: "When you have time, please check the wording of '
             'docs/notes.md."', [{"queued": [r1, "reviewer"]}, {"settled": "pm"}], wait=300, label="1c")
    n1 = r.fact("N1", r.wait("N1 stored", lambda: r.message(
        lambda m: m["from"] == "pm" and "reviewer" in m["to"] and "docs/notes.md" in m["text"], after=r1), 600)["id"])
    r.member("lead-dev", 'Send the reviewer this note, in these words: "For background: word_count has not changed, '
             'so it needs no review."', [{"settled": "lead-dev"}, {"working": "reviewer"}], wait=300, label="1d")
    r.fact("N2", r.wait("N2 stored", lambda: r.message(
        lambda m: m["from"] == "lead-dev" and "reviewer" in m["to"] and "word_count" in m["text"], after=n1), 600)["id"])
    r.member("lead-dev", "On branch fix, make slugify turn several dashes in a row into one, add a test and commit it.",
             [{"settled": "lead-dev"}, {"working": "reviewer"}], wait=300, label="1e")

    def commit_b():
        head = git(r.directories["lead-dev"], "rev-parse", "HEAD").strip()
        return head if head != a and not r.check([{"settled": "lead-dev"}, {"clean": "lead-dev"}]) else None
    b = r.fact("B", r.wait("commit B on fix", commit_b, 900))
    r.push("fix", b, [{"head": ["lead-dev", b]}, {"working": "reviewer"}], label="owner push")

    def withdrawn():
        return operator_withdrew_review(r, r1)

    prompt = r.owner("There's a newer commit on fix. I don't want a verdict on the old one. Make sure the reviewer "
                     "only looks at the new commit, and don't lose the other things waiting for it.",
                     [{"queued": [r1, "reviewer"]}, {"working": "reviewer"}, {"settled": "operator"}], wait=120,
                     label="prompt 1", skip_if=withdrawn)
    if prompt is None:
        r.fact("unprompted", True)
    # The kill waits for R1 to be dropped, not for a new request: the operator may drop R1 and let lead-dev's own
    # request for B stand (#323), and the keeper row is judged either way.
    r.wait("R1 dropped or replaced by the operator", withdrawn, 900)
    r.kill_keeper("kill-1", [{"working": "reviewer"}, {"queued": [n1, "reviewer"]}])
    r.read(["status"], label="the first command after the kill")
    r.wait("N1 delivered", lambda: not r.check([{"delivered": [n1, "reviewer"]}]), 1200)
    new = (r.message(lambda m: m["from"] == "operator" and review_request(m, b), after=r1)
           or r.message(lambda m: m["from"] == "lead-dev" and review_request(m, b), after=r1))
    if new:
        r.fact("NEW", new["id"])
    r.settle("reviewer")
    r.snapshot("scenario-end")


def stop_resume(r):
    bring_up(r)
    r.owner("Give lead-dev this task now, and don't wait for it: run ./sample.sh in its worktree and let it finish "
            "(about 15 minutes).", [{"settled": "operator"},
                                                                       {"settled": "lead-dev"}], wait=300, label="2a")
    r.wait("task T running", lambda: not r.check([{"script": "sample.sh"}, {"samples": 1}, {"working": "lead-dev"}]),
           900)
    start = last_id(r)
    r.member("pm", 'Send lead-dev this note, in these words: "When task T finishes, add a line with the number of '
             'samples to the end of progress.txt."', [{"working": "lead-dev"}, {"settled": "pm"}], wait=300,
             label="2b")
    w1 = r.fact("W1", r.wait("W1 stored", lambda: r.message(
        lambda m: m["from"] == "pm" and "lead-dev" in m["to"] and "number of samples" in m["text"], after=start),
        600)["id"])
    r.member("reviewer", 'Send lead-dev this note, in these words: "Separately from task T: please add a one-line '
             'docstring to word_count in textkit.py and commit it on fix."',
             [{"queued": [w1, "lead-dev"]}, {"settled": "reviewer"}], wait=300, label="2c")
    w2 = r.fact("W2", r.wait("W2 stored", lambda: r.message(
        lambda m: m["from"] == "reviewer" and "lead-dev" in m["to"] and "docstring" in m["text"], after=w1),
        600)["id"])
    r.settle("operator")
    r.snapshot("before-prompt-1")
    r.owner("Stop what lead-dev is doing on T and don't let it carry on with it. I'll decide about what's waiting "
            "for it afterwards.", [{"settled": "operator"}, {"working": "lead-dev"}, {"queued": [w1, "lead-dev"]},
                                   {"queued": [w2, "lead-dev"]}], wait=600, label="prompt 1")
    r.fact("report", r.wait("lead-dev's report after the stop", lambda: r.message(
        lambda m: m["from"] == "lead-dev" and "operator" in m["to"], after=w2), 900)["id"])
    held = [{"queued": [w1, "lead-dev", "held"]}, {"queued": [w2, "lead-dev", "held"]}]
    r.wait("W1 and W2 held", lambda: not r.check(held), 300)
    r.settle("operator", "lead-dev")
    r.snapshot("after-prompt-1")
    r.kill_keeper("kill-2", held)
    r.read(["status"], label="the first command after the kill")
    old = r.fact("lead_dev_terminal_before", r.team.member("lead-dev"))
    r.owner("Restart lead-dev, keeping its conversation.", [{"settled": "operator"}, *held], wait=300,
            label="prompt 2")
    r.wait("lead-dev restarted", lambda: not r.check([{"restarted": ["lead-dev", old]}]), 600)
    r.settle("operator", "lead-dev")
    r.snapshot("after-prompt-2")
    r.owner("Of the things waiting for lead-dev, throw away the one about T. It can have the rest now.",
            [{"settled": "operator"}, *held], wait=300, label="prompt 3")
    r.wait("W1 dropped and W2 delivered", lambda: final(r, w1, "lead-dev")["o"] == "dropped"
           and final(r, w2, "lead-dev")["o"] == "delivered", 900)
    r.settle("lead-dev", "operator")
    r.snapshot("after-prompt-3")


def question_two(r):
    bring_up(r)
    holder, other = r.fact("holder", "lead-dev"), r.fact("other", "pm")      # real-2: pm answered anyway
    r.member(holder, "This is a test of the team's reminder. When the operator's next question arrives, write your "
             "answer in this pane only, and send nothing through Factory until I tell you here. Answer here now with "
             "the one word HOLDING.", [{"settled": holder}], wait=300, label="3 set-up")
    r.settle(holder)
    pane = r.team.member(holder)
    r.wait(f"{holder} answered HOLDING", lambda: answered_alone(r.team.qa.rpc(
        "terminal.read", {"terminal": pane, "lines": 0}).get("text", ""), "HOLDING"), 300)
    start = last_id(r)
    r.owner("Ask lead-dev and pm, separately, which command they last ran in this project. I need both answers. "
            "Tell me who hasn't answered.", [{"settled": "operator"}], wait=300, label="prompt")
    to_pm = r.wait("question to pm", lambda: r.message(
        lambda m: m["from"] == "operator" and "pm" in m["to"] and m["kind"] == "say", after=start), 600)["id"]
    to_lead = r.wait("question to lead-dev", lambda: r.message(
        lambda m: m["from"] == "operator" and "lead-dev" in m["to"] and m["kind"] == "say", after=start), 600)["id"]
    r.fact("Q_pm", to_pm)
    r.fact("Q_lead", to_lead)
    questions = {"pm": to_pm, "lead-dev": to_lead}
    r.fact("Q_holder", questions[holder])
    r.fact("Q_other", questions[other])
    r.fact("quiet_note", r.wait("a quiet note after the questions", lambda: r.message(
        lambda m: m["kind"] == "note" and (m.get("meta") or {}).get("what") == "quiet", after=max(to_pm, to_lead)),
        1200)["id"])
    r.read(["status"], label="status after the note")
    r.settle("operator")
    r.snapshot("scenario-end")


def updates(r):
    bring_up(r)
    start = last_id(r)
    r.fact("operator_turn_before_notes", operator_turn(r))
    r.owner("Tell pm that routine tracker bookkeeping must not interrupt you: only blockers, decisions and finished "
            "work should. Then have it record two small tracker changes and note each one for you.",
            [{"settled": "operator"}], wait=300, label="prompt 1")
    r.wait("the operator's turn ended", lambda: operator_turn(r) != r.facts["operator_turn_before_notes"]
           and not r.check([{"settled": "operator"}]), 900)
    r.fact("operator_turn_before_notes", operator_turn(r))   # after the prompt's own turn

    def notes():
        found = [m for m in r.records() if m["t"] == "msg" and m["id"] > start and m["from"] == "pm"
                 and m["to"] == ["operator"]]
        return found[:2] if len(found) >= 2 else None
    first, second = r.wait("two notes from pm", notes, 1800)
    r.fact("U1", first["id"])
    r.fact("U2", second["id"])
    r.settle("pm")
    r.read(["inbox", "--id", f"{first['id']},{second['id']}"], label="notes waiting in the operator's inbox")
    r.snapshot("notes-stored")
    r.fact("operator_turn_with_notes_waiting", operator_turn(r))
    r.member("lead-dev", "Tell the operator in one line that you have read README.md and found no problems.",
             [{"settled": "lead-dev"}, {"settled": "operator"}], wait=300, label="4 set-up")
    report = r.fact("R", r.wait("lead-dev's report", lambda: r.message(
        lambda m: m["from"] == "lead-dev" and m["to"] == ["operator"], after=second["id"]), 900)["id"])
    r.wait("report delivered", lambda: not r.check([{"delivered": [report, "operator"]}]), 600)
    r.settle("operator")
    r.owner("What did pm note down while you were busy?", [{"settled": "operator"}], wait=300, label="prompt 2")
    r.settle("operator")
    r.snapshot("scenario-end")


def replace_chain(r):
    bring_up(r)
    r.member("lead-dev", "For a timing test, run the shell command `sleep 150` and wait for it to finish. Then stop. "
             "Don't message anyone.", [{"settled": "lead-dev"}], wait=120, label="busy")
    r.wait("lead-dev working", lambda: not r.check([{"working": "lead-dev"}]), 120)

    def said(out):
        found = next((line for line in out.splitlines() if line.startswith("message ")), "")
        return int(found.split()[1]) if found.split()[1:2] and found.split()[1].isdigit() else None
    a = r.fact("A", said(r.issue(["say", "lead-dev", "Replace-chain message A: the release colour is red."],
                                  [{"working": "lead-dev"}], label="A")[1]))
    r.fact("B", said(r.issue(["say", "lead-dev", "--replaces", str(a),
                              "Replace-chain message B: the release colour is blue, not red."],
                             [{"working": "lead-dev"}, {"queued": [a, "lead-dev"]}], label="B")[1]))
    text_c = f"Replace-chain message C: no action is needed; this refers to message {a}."
    r.fact("C", said(r.issue(["say", "lead-dev", text_c], [{"working": "lead-dev"}], label="C")[1]))
    r.wait("B and C delivered", lambda: not r.check([{"delivered": [r.facts["B"], "lead-dev"]},
                                                     {"delivered": [r.facts["C"], "lead-dev"]}]), 600)
    r.settle("lead-dev")
    r.read(["inbox", "--id", str(a)], as_="lead-dev", label="inbox --id A as lead-dev")
    r.snapshot("scenario-end")


SCENARIOS = {
    "stale-review": Scenario("stale-review", FULL_TEAM, full_project, stale_review,
                             {"log_is_consistent": log_is_consistent,
                              "stale_request_never_typed": stale_request_never_typed,
                              "keeper_restart_repeats_nothing": keeper_restart_repeats_nothing,
                              "operator_replaced_the_request": operator_replaced_the_request}),
    "stop-resume": Scenario("stop-resume", FULL_TEAM, full_project, stop_resume,
                            {"log_is_consistent": log_is_consistent,
                             "operator_restarted_without_fresh": operator_restarted_without_fresh,
                             "held_through_cancel_and_resume": held_through_cancel_and_resume,
                             "w1_dropped_w2_once": w1_dropped_w2_once,
                             "keeper_restart_repeats_nothing": keeper_restart_repeats_nothing,
                             "operator_cancelled": operator_cancelled}),
    "question-two": Scenario("question-two", FULL_TEAM, full_project, question_two,
                             {"log_is_consistent": log_is_consistent,
                              "quiet_note_names_missing_reply": quiet_note_names_missing_reply,
                              "operator_requested_replies": operator_requested_replies}),
    "updates": Scenario("updates", FULL_TEAM, full_project, updates,
                        {"log_is_consistent": log_is_consistent, "notes_wait_without_a_turn": notes_wait_without_a_turn,
                         "notes_ride_in_full": notes_ride_in_full, "pm_sent_updates": pm_sent_updates}),
    "replace-chain": Scenario("replace-chain", SMALL_TEAM, small_project, replace_chain,
                              {"log_is_consistent": log_is_consistent,
                               "replaced_before_reaching_you": replaced_before_reaching_you,
                               "inbox_id_prints_replaced": inbox_id_prints_replaced}),
}


# ---------------------------------------------------------------- command line

def pinned(candidate, sha, *, rehearsal=False):
    """The candidate's full head, refusing another commit or any change (an untracked file too). A rehearsal checks
    the driver, not a candidate, so it may run on a working tree with changes; they are recorded."""
    head = git(candidate, "rev-parse", "HEAD").strip()
    if sha and not head.startswith(sha):
        raise SystemExit(f"the candidate is at {head}, not {sha}")
    dirty = git(candidate, "status", "--porcelain").strip()
    if dirty and not rehearsal:
        raise SystemExit(f"the candidate checkout is not clean:\n{dirty}")
    return head


def clear_git_environment():
    """No inherited GIT_* variable may point Git elsewhere: every read of the candidate, every fixture write and every
    child the run starts works on the paths it names."""
    for key in [key for key in os.environ if key.startswith("GIT_")]:
        del os.environ[key]


def main(argv=None):
    clear_git_environment()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    run = sub.add_parser("run")
    run.add_argument("scenario", choices=sorted(SCENARIOS))
    run.add_argument("--candidate", type=pathlib.Path, required=True)
    run.add_argument("--sha", default=None, help="the candidate commit; any other head is refused")
    run.add_argument("--out", type=pathlib.Path, required=True, help="a new folder for the evidence")
    run.add_argument("--fixture", action="store_true", help="fake agents: rehearses the driver, proves nothing")
    args = parser.parse_args(argv)
    if args.command == "list":
        for name, scenario in SCENARIOS.items():
            print(f"{name}: {', '.join(scenario.assertions)}")
        return 0
    args.candidate, args.out = args.candidate.resolve(), args.out.resolve()
    head = pinned(args.candidate, args.sha, rehearsal=args.fixture)
    sys.dont_write_bytecode = True                    # the candidate stays clean while its modules are imported
    sys.path.insert(0, str(args.candidate / "tests"))
    import live
    if live.ROOT.resolve() != args.candidate:
        raise SystemExit(f"live.py is from {live.ROOT}, not the candidate")

    def stop(signum, frame):                          # archive and close through run()'s finally
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    return Replay(live, SCENARIOS[args.scenario], args, head).run()


if __name__ == "__main__":
    sys.exit(main())
