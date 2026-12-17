#!/usr/bin/env python3
"""scheduler: the engine behind a Factory `scheduler` member. It reads a project's check files (`watch/<id>.md` by
default), tells which checks are due by their 5-field cron, runs their probes, and keeps one GitHub issue per
(check, key) open while the problem lasts. The member's one judgement, the triage of a new finding, happens between
`check` and `file` or `noise`. skill/references/scheduler.md is the contract; `scheduler.py --help` lists the
commands. Standard library only, and `gh` for GitHub.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime
import json
import os
import pathlib
import re
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.request

UTC = datetime.timezone.utc
LOOKBACK = datetime.timedelta(days=7)
PROBE_TIMEOUT = 60
NOISE_KEEP = 20
# An open board request is resent once after this long, with a warning to the operator (ADR 0006 of the hub).
REQUEST_RESEND = datetime.timedelta(minutes=30)
DEFAULT_OPERATOR = "operator"    # unless `[operator] name` in factory.toml says otherwise
# Project Statuses in which someone is on the ticket, so a recovery leaves it open.
HELD_STATUSES = ("in progress", "in review", "waiting")
REQUIRED = ("title", "schedule", "repo", "probe")
OPTIONAL = ("dispatch", "labels")
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
KEY_RE = re.compile(r"[^\s]+")


class Error(Exception):
    """A refusal or a broken input, printed as `scheduler: <message>` with exit 1."""


# --- cron -------------------------------------------------------------------------------------------------------

CRON_FIELDS = (("minute", 0, 59), ("hour", 0, 23), ("day of month", 1, 31), ("month", 1, 12), ("day of week", 0, 7))


@dataclasses.dataclass(frozen=True)
class Cron:
    text: str
    minutes: frozenset
    hours: frozenset
    days: frozenset
    months: frozenset
    weekdays: frozenset    # 0 is Sunday; a 7 in the expression is folded into 0
    any_day: bool          # the day-of-month field starts with *
    any_weekday: bool      # the day-of-week field starts with *

    def matches(self, t):
        """Whether the naive local time t is a slot. Like cron, when both day fields are restricted either may match."""
        if t.minute not in self.minutes or t.hour not in self.hours or t.month not in self.months:
            return False
        day, weekday = t.day in self.days, (t.isoweekday() % 7) in self.weekdays
        if self.any_day or self.any_weekday:
            return day and weekday
        return day or weekday


def parse_field(text, name, low, high):
    values = set()
    for item in text.split(","):
        m = re.fullmatch(r"(\*|\d+(?:-\d+)?)(?:/(\d+))?", item)
        if not m:
            raise Error(f"cron {name} {text!r}: expected numbers, ranges, lists, * and /step")
        span, step = m.group(1), int(m.group(2) or 1)
        if span == "*":
            start, end = low, high
        elif "-" in span:
            start, end = map(int, span.split("-"))
        else:
            start = int(span)
            end = high if m.group(2) else start
        if not (low <= start <= end <= high) or step < 1:
            raise Error(f"cron {name} {text!r}: out of range {low}-{high}")
        values.update(range(start, end + 1, step))
    return values


def parse_cron(text):
    parts = str(text).split()
    if len(parts) != 5:
        raise Error(f"schedule {text!r}: expected 5 cron fields (minute hour day month weekday)")
    sets = [parse_field(p, *spec) for p, spec in zip(parts, CRON_FIELDS)]
    weekdays = frozenset(d % 7 for d in sets[4])
    return Cron(" ".join(parts), frozenset(sets[0]), frozenset(sets[1]), frozenset(sets[2]), frozenset(sets[3]),
                weekdays, parts[2].startswith("*"), parts[4].startswith("*"))


def local(t, tz):
    """The naive wall-clock time of the UTC instant t, in tz or the machine's zone, with fold set in a repeated hour."""
    if tz is None:
        return datetime.datetime.fromtimestamp(t.timestamp())
    return datetime.datetime.fromtimestamp(t.timestamp(), tz).replace(tzinfo=None)


def latest_slot(cron, now, tz=None, lookback=LOOKBACK):
    """The UTC instant of the latest slot at or before now, within lookback, or None. A wall-clock time that does
    not exist (clocks forward) has no slot; one that occurs twice (clocks back) is a slot only the first time."""
    t = now.astimezone(UTC).replace(second=0, microsecond=0)
    oldest = now - lookback
    while t >= oldest:
        wall = local(t, tz)
        if not wall.fold and cron.matches(wall):
            return t
        t -= datetime.timedelta(minutes=1)
    return None


def is_due(cron, last_run, now, tz=None):
    slot = latest_slot(cron, now, tz)
    return slot is not None and (last_run is None or slot > last_run)


# --- check files ------------------------------------------------------------------------------------------------

@dataclasses.dataclass
class Check:
    id: str
    title: str
    schedule: Cron
    repo: str
    probe: str
    dispatch: str
    labels: list
    body: str


def scalar(text):
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text


def parse_front_matter(text, where):
    """The YAML subset check files use: `key: value`, quoted values, `[a, b]` lists and `- item` block lists."""
    lines = text.split("\n")
    if lines[0].strip() != "---":
        raise Error(f"{where}: no front matter (the file must start with ---)")
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        raise Error(f"{where}: front matter is not closed with ---") from None
    fields, key = {}, None
    for line in lines[1:end]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        item = re.fullmatch(r"\s+-\s+(.*)", line)
        if item and key is not None and isinstance(fields[key], list):
            fields[key].append(scalar(item.group(1)))
            continue
        m = re.fullmatch(r"([A-Za-z_][\w-]*):(?:\s+(.*))?", line.rstrip())
        if not m:
            raise Error(f"{where}: cannot read front matter line {line!r}")
        key, value = m.group(1), (m.group(2) or "").strip()
        if key in fields:
            raise Error(f"{where}: {key} is set twice")
        if not value:
            fields[key] = []
        elif value.startswith("[") and value.endswith("]"):
            fields[key] = [scalar(v) for v in value[1:-1].split(",") if v.strip()]
        else:
            fields[key] = scalar(value)
    return fields, "\n".join(lines[end + 1:]).strip("\n")


def load_check(path):
    fields, body = parse_front_matter(path.read_text(encoding="utf-8"), path.name)
    check_id = path.stem
    if not ID_RE.fullmatch(check_id):
        raise Error(f"{path.name}: the file name must be a check ID (letters, digits, . _ -)")
    unknown = sorted(set(fields) - set(REQUIRED) - set(OPTIONAL))
    if unknown:
        raise Error(f"{path.name}: unknown field {', '.join(unknown)}")
    for name in REQUIRED:
        if not isinstance(fields.get(name), str) or not fields[name]:
            raise Error(f"{path.name}: {name} is required")
    dispatch = fields.get("dispatch", "auto")
    if dispatch not in ("auto", "owner", "pm"):
        raise Error(f"{path.name}: dispatch must be auto, owner or pm")
    labels = fields.get("labels", [])
    if isinstance(labels, str):
        labels = [labels]
    try:
        cron = parse_cron(fields["schedule"])
    except Error as e:
        raise Error(f"{path.name}: {e}") from None
    return Check(check_id, fields["title"], cron, fields["repo"], fields["probe"], dispatch, labels, body)


def load_checks(folder):
    if not folder.is_dir():
        raise Error(f"no checks folder {folder}")
    return {c.id: c for c in map(load_check, sorted(folder.glob("*.md")))}


@dataclasses.dataclass
class StatusConfig:
    project: str     # owner/number: the project the status updates are posted on
    schedule: Cron
    names: dict = dataclasses.field(default_factory=dict)    # login: the name an update calls them by
    emojis: dict = dataclasses.field(default_factory=dict)   # project label: the emoji before its section's name
    language: str = "fr"    # a key of TEXTS: the language of every line the engine writes


@dataclasses.dataclass
class Config:
    tracker: str | None     # owner/repo: tickets are issues there
    project: str | None
    assignee: str | None
    drafts: str | None = None    # owner/number: tickets are drafts on that project instead
    status: StatusConfig | None = None
    cost: CostConfig | None = None
    writer: str | None = None    # "pm": a board's writes are requests to pm (ADR 0006); otherwise written directly

    @property
    def state_key(self):
        """Names the state file: drafts keep theirs under `<owner>/projects/`, apart from `<owner>/<repo>.json`."""
        if self.drafts:
            owner, number = self.drafts.split("/")
            return f"{owner}/projects/{number}"
        return self.tracker


def operator_name(root):
    """The operator's @name: `[operator] name` in the factory's factory.toml, if it has one."""
    try:
        data = tomllib.loads((root / "factory.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return DEFAULT_OPERATOR
    return (data.get("operator") or {}).get("name") or DEFAULT_OPERATOR


def load_config(folder):
    path = folder / "config.toml"
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise Error(f"no {path}: it names the tracker") from None
    except tomllib.TOMLDecodeError as e:
        raise Error(f"{path}: {e}") from None
    unknown = sorted(set(data) - {"tracker", "project", "assignee", "drafts", "status", "cost", "writer"})
    if unknown:
        raise Error(f"{path}: unknown key {', '.join(unknown)}")
    status = load_status_config(data.get("status"), path)
    cost = load_cost_config(data.get("cost"), path)
    tracker, project, drafts = data.get("tracker"), data.get("project"), data.get("drafts")
    writer = data.get("writer")
    if writer is not None and (writer != "pm" or drafts is None):
        raise Error(f"{path}: writer must be \"pm\", and needs drafts")
    if drafts is not None:
        if tracker is not None or project is not None:
            raise Error(f"{path}: drafts replaces tracker and project: name one tracker")
        if not (isinstance(drafts, str) and re.fullmatch(r"[\w.-]+/\d+", drafts)):
            raise Error(f"{path}: drafts must be owner/number")
        return Config(None, None, data.get("assignee"), drafts, status, cost, writer)
    if not isinstance(tracker, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", tracker):
        raise Error(f"{path}: tracker must be owner/repo, or drafts owner/number")
    if project is not None and not (isinstance(project, str) and re.fullmatch(r"[\w.-]+/\d+", project)):
        raise Error(f"{path}: project must be owner/number")
    return Config(tracker, project, data.get("assignee"), status=status, cost=cost)


def load_status_config(data, path):
    """The optional `[status]` table: where and when the team's status updates are posted."""
    if data is None:
        return None
    if not isinstance(data, dict):
        raise Error(f"{path}: status must be a table")
    unknown = sorted(set(data) - {"project", "schedule", "names", "emojis", "language"})
    if unknown:
        raise Error(f"{path}: unknown key status.{', status.'.join(unknown)}")
    project = data.get("project")
    if not (isinstance(project, str) and re.fullmatch(r"[\w.-]+/\d+", project)):
        raise Error(f"{path}: status.project must be owner/number")
    names = data.get("names", {})
    if not (isinstance(names, dict) and all(isinstance(n, str) and n for n in names.values())):
        raise Error(f"{path}: status.names must be a table of login = \"name\"")
    emojis = data.get("emojis", {})
    if not (isinstance(emojis, dict) and all(isinstance(e, str) and e for e in emojis.values())):
        raise Error(f"{path}: status.emojis must be a table of repo = \"emoji\"")
    language = data.get("language", "fr")
    if language not in TEXTS:
        raise Error(f"{path}: status.language must be one of {', '.join(sorted(TEXTS))}")
    try:
        cron = parse_cron(data.get("schedule", ""))
    except Error as e:
        raise Error(f"{path}: status.{e}") from None
    return StatusConfig(project, cron, names, emojis, language)


@dataclasses.dataclass
class CostConfig:
    warn: float           # dollars a day past which the cost probe reports a finding
    config_dirs: list     # Claude Code config directories whose transcripts count, as given


def load_cost_config(data, path):
    """The optional `[cost]` table: the daily warning and the config directories to read."""
    if data is None:
        return None
    if not isinstance(data, dict):
        raise Error(f"{path}: cost must be a table")
    unknown = sorted(set(data) - {"warn", "config_dirs"})
    if unknown:
        raise Error(f"{path}: unknown key cost.{', cost.'.join(unknown)}")
    warn = data.get("warn")
    if isinstance(warn, bool) or not isinstance(warn, (int, float)) or warn <= 0:
        raise Error(f"{path}: cost.warn must be a positive number of dollars")
    dirs = data.get("config_dirs", [])
    if not (isinstance(dirs, list) and all(isinstance(d, str) and d.strip() for d in dirs)):
        raise Error(f"{path}: cost.config_dirs must be a list of paths")
    return CostConfig(float(warn), dirs)


def guidance(body):
    """The check body without its `## Triage` section: what the developer who takes the ticket reads."""
    out, skipping = [], False
    for line in body.split("\n"):
        heading = re.match(r"(#+)\s+(.*)", line)
        if heading and len(heading.group(1)) <= 2:
            skipping = heading.group(2).strip().lower() == "triage"
        if not skipping:
            out.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


# --- state ------------------------------------------------------------------------------------------------------

def state_path(tracker):
    cache = pathlib.Path(os.environ.get("XDG_CACHE_HOME") or pathlib.Path.home() / ".cache")
    return cache / "factory-scheduler" / f"{tracker}.json"


def iso(t):
    return t.astimezone(UTC).isoformat(timespec="seconds")


def parse_time(text):
    return datetime.datetime.fromisoformat(text) if text else None


class State:
    """Per check: last run, completed probe runs, current findings and those awaiting triage. Per key: noise verdicts."""

    def __init__(self, path):
        self.path, self.scratch = path, None    # scratch: where a dry run keeps its state for the next dry run
        try:
            self.data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.data = {}
        self.data.setdefault("checks", {})
        self.data.setdefault("noise", {})

    def check(self, check_id):
        return self.data["checks"].setdefault(check_id, {"last_run": None, "runs": 0, "findings": {}, "pending": {}})

    def last_run(self, check_id):
        return parse_time(self.data["checks"].get(check_id, {}).get("last_run"))

    def noise(self, check_id, key):
        return self.data["noise"].get(f"{check_id}/{key}", [])

    def save(self, path=None):
        path = path or self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".state-")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=1, sort_keys=True)
            f.write("\n")
        os.replace(tmp, path)


def dry_state(path, command):
    """The state a dry run works on: `check` starts from the real state, `file` and `noise` from the last dry run's,
    so a dry `file` finds the `new` findings of a dry `check`. It is saved to a scratch file, never to the real one.
    A scratch older than the real state is stale: a real run came after the dry one."""
    scratch = path.with_name(path.stem + ".dry-run.json")
    fresh = scratch.exists() and (not path.exists() or scratch.stat().st_mtime_ns > path.stat().st_mtime_ns)
    state = State(scratch if command != "check" and fresh else path)
    state.path, state.scratch = path, scratch
    return state


# --- probe ------------------------------------------------------------------------------------------------------

@dataclasses.dataclass
class Finding:
    key: str
    summary: str
    url: str


def run_probe(command, cwd, timeout=PROBE_TIMEOUT):
    """(findings, unreadable, None) for a probe that ran, ([], {}, reason) for a broken one."""
    p = subprocess.Popen(command, shell=True, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         stdin=subprocess.DEVNULL, text=True, start_new_session=True)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)    # the probe's children too, or they keep its pipes open
        p.communicate()
        return [], {}, f"timed out after {timeout} s"
    return parse_probe(p.returncode, out, err)


UNREADABLE = "!unreadable"


def parse_probe(code, out, err=""):
    """(findings, unreadable, broken): unreadable maps a source the probe could not read to its reason."""
    if code not in (0, 1):
        tail = err.strip().splitlines()[-1:] if err.strip() else []
        return [], {}, f"exit {code}" + (f": {tail[0][:200]}" if tail else "")
    findings, unreadable = {}, {}
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if parts[0] == UNREADABLE:    # `!unreadable\t<source>\t<reason>`, valid on exit 0 and 1
            if len(parts) != 3 or not KEY_RE.fullmatch(parts[1]):
                return [], {}, f"a line that is not {UNREADABLE}\\t<source>\\t<reason>: {line[:200]!r}"
            unreadable[parts[1]] = parts[2].strip()
            continue
        if code == 0:
            continue    # stdout of a healthy probe is ignored
        if len(parts) != 3 or not KEY_RE.fullmatch(parts[0]) or not parts[1].strip():
            return [], {}, f"exit 1 with a line that is not <key>\\t<summary>\\t<url>: {line[:200]!r}"
        if parts[0] in findings:
            return [], {}, f"exit 1 with key {parts[0]} twice"
        findings[parts[0]] = Finding(parts[0], parts[1].strip(), parts[2].strip())
    if code == 1 and not findings and not unreadable:
        return [], {}, "exit 1 without findings"
    return list(findings.values()), unreadable, None


def is_unreadable(key, unreadable):
    """Whether a finding key belongs to a source the probe reported unreadable: the source itself or `source/...`."""
    return any(key == source or key.startswith(source + "/") for source in unreadable)


# --- tracker ----------------------------------------------------------------------------------------------------

def marker(check_id, key):
    return f"<!-- watch-key: {check_id}/{key} -->"


WATCH_MARKER = re.compile(r"<!-- watch-key: \S+/\S+ -->")


def ticket_key(check_id, body):
    m = re.search(rf"<!-- watch-key: {re.escape(check_id)}/(\S+) -->", body or "")
    return m.group(1) if m else None


@dataclasses.dataclass
class Ticket:
    number: int
    url: str
    key: str
    text: str     # body and comments, to tell whether a link was already posted
    held: bool    # an assignee, or a project Status in HELD_STATUSES
    item_id: str | None = None     # a draft's project item and draft issue node ids
    draft_id: str | None = None
    check: str | None = None       # the check a draft was found for, which its board requests name


PROJECT_STATUS_QUERY = ("query($owner: String!, $number: Int!) { repositoryOwner(login: $owner) { ... on ProjectV2Owner {"
                        " projectV2(number: $number) { id field(name: \"Status\") {"
                        " ... on ProjectV2SingleSelectField { id options { id name } } } } } } }")


class GhTracker:
    """GitHub issues through `gh`. Reads always run; with dry_run, writes are printed instead."""

    def __init__(self, config, dry_run=False, out=sys.stdout):
        self.config, self.dry_run, self.out = config, dry_run, out

    def gh(self, *args, write=False):
        if write and self.dry_run:
            print("would run: gh " + " ".join(_quote(a) for a in args), file=self.out)
            return ""
        try:
            p = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=120)
        except FileNotFoundError:
            raise Error("gh is not installed") from None
        except subprocess.TimeoutExpired:
            raise Error(f"gh {args[0]} {args[1]} timed out") from None
        if p.returncode != 0:
            raise Error(f"gh {args[0]} {args[1]} failed: {p.stderr.strip()[:300]}")
        return p.stdout

    def tickets(self, check_id, state):
        fields = "number,url,body,comments" + (",assignees,projectItems" if state == "open" else "")
        raw = self.gh("issue", "list", "-R", self.config.tracker, "--label", f"watch:{check_id}", "--state", state,
                      "--limit", "200", "--json", fields)
        tickets = []
        for issue in json.loads(raw or "[]"):
            key = ticket_key(check_id, issue.get("body"))
            if key is None:
                continue
            text = "\n".join([issue.get("body") or ""] + [c.get("body") or "" for c in issue.get("comments") or []])
            held = bool(issue.get("assignees")) or any(
                ((item.get("status") or {}).get("name") or "").lower() in HELD_STATUSES
                for item in issue.get("projectItems") or [])
            tickets.append(Ticket(issue["number"], issue["url"], key, text, held))
        return tickets

    def open_tickets(self, check_id):
        return {t.key: t for t in self.tickets(check_id, "open")}

    def last_closed(self, check_id, key):
        """The most recent closed ticket for the key; `gh issue list` lists the newest first."""
        return next((t for t in self.tickets(check_id, "closed") if t.key == key), None)

    def ensure_labels(self, names):
        have = {label["name"] for label in json.loads(
            self.gh("label", "list", "-R", self.config.tracker, "--limit", "1000", "--json", "name") or "[]")}
        for name in names:
            if name not in have:
                self.gh("label", "create", name, "-R", self.config.tracker, write=True)

    def create(self, title, body, labels, assignee, repo=None):
        args = ["issue", "create", "-R", self.config.tracker, "--title", title, "--body", body]
        for label in labels:
            args += ["--label", label]
        if assignee:
            args += ["--assignee", assignee]
        url = self.gh(*args, write=True).strip().splitlines()
        return url[-1] if url else "(new issue)"

    def comment(self, ticket, body):
        self.gh("issue", "comment", str(ticket.number), "-R", self.config.tracker, "--body", body, write=True)

    def close(self, ticket):
        self.gh("issue", "close", str(ticket.number), "-R", self.config.tracker, write=True)

    def resolve(self, ticket, note):
        self.comment(ticket, note)
        self.close(ticket)

    def add_to_project(self, url):
        owner, number = self.config.project.split("/")
        if self.dry_run:
            print(f"would add {url} to project {self.config.project} with Status Todo", file=self.out)
            return
        item = json.loads(self.gh("project", "item-add", number, "--owner", owner, "--url", url, "--format", "json"))
        # `gh project view` and `field-list` cost about 100 GraphQL points each (field-list also fetches every
        # item's field values); this query costs 1.
        data = json.loads(self.gh("api", "graphql", "-f", f"query={PROJECT_STATUS_QUERY}", "-f", f"owner={owner}",
                                  "-F", f"number={number}"))
        project = ((data.get("data") or {}).get("repositoryOwner") or {}).get("projectV2") or {}
        status = project.get("field") or {}
        todo = next((o for o in status.get("options", []) if o.get("name") == "Todo"), None)
        if todo is None:
            raise Error(f"project {self.config.project} has no Status field with a Todo option; {url} was added")
        self.gh("project", "item-edit", "--id", item["id"], "--project-id", project["id"], "--field-id",
                status["id"], "--single-select-option-id", todo["id"])


# Every query below reads one project and at most 100 items, so GitHub bills it 1 point; `gh project item-list` and
# `field-list` cost about 100 each.
DRAFT_ITEMS_QUERY = (
    "query($owner: String!, $number: Int!, $after: String) { repositoryOwner(login: $owner) { ... on ProjectV2Owner {"
    " projectV2(number: $number) { id url"
    " fields(first: 50) { nodes { ... on ProjectV2SingleSelectField { id name options { id name } } } }"
    " items(first: 100, after: $after) { pageInfo { hasNextPage endCursor } nodes { id databaseId"
    " content { ... on DraftIssue { id body createdAt assignees(first: 1) { totalCount } } }"
    " status: fieldValueByName(name: \"Status\") { ... on ProjectV2ItemFieldSingleSelectValue { name } } } } } } } }")
USER_ID_QUERY = "query($login: String!) { user(login: $login) { id } }"
ADD_DRAFT = ("mutation($project: ID!, $title: String!, $body: String!, $assignees: [ID!]) {"
             " addProjectV2DraftIssue(input: {projectId: $project, title: $title, body: $body, assigneeIds: $assignees})"
             " { projectItem { id databaseId content { ... on DraftIssue { id } } } } }")
SET_OPTION = ("mutation($project: ID!, $item: ID!, $field: ID!, $option: String!) { updateProjectV2ItemFieldValue(input:"
              " {projectId: $project, itemId: $item, fieldId: $field, value: {singleSelectOptionId: $option}})"
              " { projectV2Item { id } } }")
DRAFT_BODY_QUERY = "query($draft: ID!) { node(id: $draft) { ... on DraftIssue { body } } }"
SET_BODY = ("mutation($draft: ID!, $body: String!) { updateProjectV2DraftIssue(input: {draftIssueId: $draft, body: $body})"
            " { draftIssue { id } } }")
# Statuses a draft is filed in, first match wins: board 8 has Todo, the Work project Pile.
FILED_STATUSES = ("Todo", "Pile")
# Someone holds the draft: working, watching a run, waiting on the owner or on the team's review of its PR, or the
# owner's triage (Idea) and archive (Reference), which no agent moves an item out of.
DRAFT_HELD_STATUSES = (*HELD_STATUSES, "monitoring", "team review", "idea", "reference")
ENTRY_AUTHOR = "scheduler"


class DraftTracker:
    """Draft issues on a GitHub project, for findings with no repo to open an issue in.

    A draft has no labels and no comments: it is found by its marker, a follow-up is an entry on top of its body, and
    Status Done closes it. Written directly, unless the config says `writer = "pm"`: then the tracker only reads the
    board and each write is a request that `pm`, the board's only writer, carries out (ADR 0006). With dry_run,
    writes and requests are printed instead."""

    def __init__(self, config, now, tz=None, dry_run=False, out=sys.stdout):
        self.config, self.now, self.tz, self.dry_run, self.out = config, now, tz, dry_run, out
        self.owner, number = config.drafts.split("/")
        self.number = int(number)
        self._project = None
        self.request_dir = None     # where the request files are written, set by `main`
        self.say = self.send        # what sends a request; tests replace it
        self.via_pm = config.writer == "pm"
        self.operator = DEFAULT_OPERATOR    # copied on a resend, set by `main` from factory.toml
        self.on_sent = lambda request: None    # the engine's ledger: called as soon as a request is delivered

    gh = GhTracker.gh

    def graphql(self, query, **variables):
        """Callers print a dry run's writes themselves, so this always runs."""
        args = ["api", "graphql", "-f", f"query={query}"]
        for name, value in variables.items():
            if isinstance(value, list):
                args += [a for v in value for a in ("-f", f"{name}[]={v}")]
            elif isinstance(value, int):
                args += ["-F", f"{name}={value}"]
            elif value is not None:
                args += ["-f", f"{name}={value}"]
        return json.loads(self.gh(*args) or "{}").get("data") or {}

    def project(self):
        """The project's ids, Status and Target repository options, and every item; read once per run, paged by 100."""
        if self._project is None:
            project, items, after = None, [], None
            while True:
                page = ((self.graphql(DRAFT_ITEMS_QUERY, owner=self.owner, number=self.number, after=after)
                         .get("repositoryOwner") or {}).get("projectV2"))
                if page is None:
                    raise Error(f"no project {self.config.drafts}, or `gh` cannot read it")
                project = project or page
                items += page["items"]["nodes"]
                if not page["items"]["pageInfo"]["hasNextPage"]:
                    break
                after = page["items"]["pageInfo"]["endCursor"]
            project["items"] = items
            # `field(name:)` fails the whole query when a board lacks the field (Target repository is optional), so the
            # fields are read in full and picked by name.
            fields = {f["name"]: f for f in project.pop("fields")["nodes"] if f}
            project["status"], project["target"] = fields.get("Status"), fields.get("Target repository") or fields.get("Target repo")
            self._project = project
        return self._project

    def option(self, field, name):
        field = self.project().get(field) or {}
        return next((o for o in field.get("options") or [] if o["name"].lower() == name.lower()), None)

    def tickets(self, check_id):
        """(ticket, status) for each draft carrying a marker of the check, newest first."""
        project = self.project()
        found = []
        for item in project["items"]:
            draft = item.get("content") or {}
            key = ticket_key(check_id, draft.get("body"))
            if key is None:
                continue
            status = ((item.get("status") or {}).get("name") or "").lower()
            # An assignee alone does not hold a `Todo` (or `Pile`) draft: a `dispatch: owner` draft is born assigned, and would
            # otherwise never close once its finding is gone.
            held = status in DRAFT_HELD_STATUSES or (
                status not in ("todo", "pile") and bool((draft.get("assignees") or {}).get("totalCount")))
            url = f"{project['url']}?pane=issue&itemId={item['databaseId']}"
            found.append((draft.get("createdAt") or "", Ticket(item["databaseId"], url, key, draft["body"], held,
                                                                 item["id"], draft["id"], check_id), status))
        found.sort(key=lambda f: f[0], reverse=True)
        return [(t, status) for _, t, status in found]

    def open_tickets(self, check_id):
        return {t.key: t for t, status in reversed(self.tickets(check_id)) if status != "done"}

    def last_closed(self, check_id, key):
        return next((t for t, status in self.tickets(check_id) if status == "done" and t.key == key), None)

    def ensure_labels(self, names):
        """Drafts have no labels: an unsure verdict shows in the body's Triage line."""

    def send(self, text, to=("pm",)):
        """Types a request into the pane of each recipient with `factory.py say`; it runs in the scheduler's pane,
        which is how `say` knows the sender."""
        if self.dry_run:
            print(f"would send to {' '.join(to)}:\n{text}", file=self.out)
            return
        directory = self.request_dir
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"request-{time.time_ns()}.md"
        path.write_text(text, encoding="utf-8")
        script = pathlib.Path(__file__).with_name("factory.py")
        try:
            p = subprocess.run([sys.executable, str(script), "say", *to, "--file", str(path)], capture_output=True,
                               text=True, timeout=120)
        except subprocess.TimeoutExpired:
            raise Error("factory.py say timed out") from None
        if p.returncode != 0:
            raise Error(f"factory.py say failed: {(p.stderr or p.stdout).strip()[:300]}")

    def request(self, kind, check_id, key, lines, **ledger):
        """Sends `board-request: <kind> <check>/<key>` to pm and puts it in the engine's ledger right away, so a later
        failure in the run cannot make the next one send it again. The lines carry everything pm writes, so it copies
        and does not compose."""
        text = "\n".join([f"board-request: {kind} {check_id}/{key}", "", *lines, ""])
        self.say(text)
        self.on_sent({"kind": kind, "check": check_id, "key": key, "text": text, **ledger})

    def set_option(self, ticket, field, option):
        project = self.project()
        if self.dry_run:
            print(f"would set {project[field]['name']} of {ticket.url} to {option['name']}", file=self.out)
            return
        self.graphql(SET_OPTION, project=project["id"], item=ticket.item_id,
                     field=project[field]["id"], option=option["id"])

    def _create(self, title, body, labels, assignee, repo=None):
        project = self.project()
        status = next(filter(None, (self.option("status", s) for s in FILED_STATUSES)), None)
        if status is None:
            raise Error(f"project {self.config.drafts} has no Status field with a {' or '.join(FILED_STATUSES)}"
                        " option")
        target = self.option("target", repo.split("/")[-1]) if repo else None
        if self.dry_run:
            print(f"would add a draft to project {self.config.drafts}: {title}"
                  + (f", assigned to {assignee}" if assignee else ""), file=self.out)
            print(f"would set its Status to {status['name']}"
                  + (f" and its Target repository to {target['name']}" if target else ""), file=self.out)
            return "(new draft)"
        assignees = None
        if assignee:
            user = self.graphql(USER_ID_QUERY, login=assignee).get("user")
            if user is None:
                raise Error(f"no GitHub user {assignee}")
            assignees = [user["id"]]
        item = self.graphql(ADD_DRAFT, project=project["id"], title=title, body=body,
                            assignees=assignees)["addProjectV2DraftIssue"]["projectItem"]
        url = f"{project['url']}?pane=issue&itemId={item['databaseId']}"
        ticket = Ticket(item["databaseId"], url, "", body, False, item["id"], item["content"]["id"])
        try:
            self.set_option(ticket, "status", status)
            if target:
                self.set_option(ticket, "target", target)
        except Error as e:
            raise Error(f"added {url} but did not set its fields: {e}. Set Status {status['name']} by hand") from None
        finally:
            self._project = None    # the cached items miss the new draft
        return url

    def _comment(self, ticket, body):
        """A new entry on top of the body, in the format of the team's progress entries."""
        stamp = local(self.now, self.tz).strftime("%Y-%m-%d %H:%M")
        if self.dry_run:
            print(f"would add to the top of {ticket.url}: {json.dumps(body)}", file=self.out)
            ticket.text = f"> {ENTRY_AUTHOR}, {stamp}\n{body}\n\n---\n\n{ticket.text}"
            return
        # The body is replaced whole: read it again right before, so an edit since the run's first read is kept.
        node = self.graphql(DRAFT_BODY_QUERY, draft=ticket.draft_id).get("node") or {}
        ticket.text = f"> {ENTRY_AUTHOR}, {stamp}\n{body}\n\n---\n\n{node.get('body', ticket.text)}"
        self.graphql(SET_BODY, draft=ticket.draft_id, body=ticket.text)

    def _close(self, ticket):
        done = self.option("status", "Done")
        if done is None:
            raise Error(f"project {self.config.drafts} has no Status field with a Done option")
        self.set_option(ticket, "status", done)


    def create(self, title, body, labels, assignee, repo=None):
        if not self.via_pm:
            return self._create(title, body, labels, assignee, repo)
        status = next(filter(None, (self.option("status", s) for s in FILED_STATUSES)), None)
        if status is None:
            raise Error(f"project {self.config.drafts} has no Status field with a {' or '.join(FILED_STATUSES)}"
                        " option")
        check_id, key = re.search(r"<!-- watch-key: (\S+?)/(\S+) -->", body).groups()
        target = self.option("target", repo.split("/")[-1]) if repo else None
        lines = ["Search the project for an open draft carrying the marker first: if there is one, do nothing.",
                 "Otherwise add a draft with this title and body, then set its fields:", "",
                 f"Title: {title}", f"Status: {status['name']}"]
        if target:
            lines.append(f"Target repository: {target['name']}")
        if assignee:
            lines.append(f"Assignee: {assignee}")
        self.request("file", check_id, key, [*lines, "", "Body:", "<<<", body.rstrip("\n"), ">>>"])
        return "(request sent to pm)"

    def comment(self, ticket, body, close=False):
        """An entry on top of the draft's body, in the format of the team's progress entries; with close, pm then sets
        the draft's Status Done."""
        if not self.via_pm:
            self._comment(ticket, body)
            if close:
                self._close(ticket)
            return
        stamp = local(self.now, self.tz).strftime("%Y-%m-%d %H:%M")
        lines = [f"Add this entry on top of the draft's body, below its TL;DR block, with a `---` under it:", "",
                 f"> {ENTRY_AUTHOR}, {stamp}", body]
        if close:
            lines += ["", "Then set the draft's Status to Done."]
        # The completion test looks for the entry's link, or its first line when it has none (a recovery note): a
        # whole-entry match would break on any whitespace pm changes.
        last = body.splitlines()[-1].strip()
        needle = last if last.startswith("http") else body.splitlines()[0].strip()
        self.request("close" if close else "update", ticket.check, ticket.key, [*lines, "", f"Draft: {ticket.url}"],
                     needle=needle)
        ticket.text = f"> {ENTRY_AUTHOR}, {stamp}\n{body}\n\n---\n\n{ticket.text}"

    def close(self, ticket):
        """With pm as writer, closing is part of the `close` request that `comment` sends."""
        if not self.via_pm:
            self._close(ticket)

    def resolve(self, ticket, note):
        self.comment(ticket, note, close=True)


def _quote(arg):
    return arg if re.fullmatch(r"[\w@%+=:,./-]+", arg) else json.dumps(arg)


# --- status updates ---------------------------------------------------------------------------------------------

STATUS_ID = "status"    # what `due` prints when a status update is due; no check may take this ID
# One project page: 100 items with their labels and assignees (with their profile name), about 3 GraphQL points.
BOARD_QUERY = (
    "query($owner: String!, $number: Int!, $after: String) { repositoryOwner(login: $owner) { ... on ProjectV2Owner {"
    " projectV2(number: $number) { id url"
    " statusUpdates(first: 1, orderBy: {field: CREATED_AT, direction: DESC}) { nodes { createdAt body } }"
    " items(first: 100, after: $after) { pageInfo { hasNextPage endCursor } nodes { updatedAt"
    " content { ... on Issue { number url title closed closedAt repository { nameWithOwner }"
    " labels(first: 20) { nodes { name } } assignees(first: 5) { nodes { login name } } }"
    " ... on PullRequest { number url title closed closedAt repository { nameWithOwner }"
    " labels(first: 20) { nodes { name } } assignees(first: 5) { nodes { login name } } }"
    " ... on DraftIssue { title body assignees(first: 5) { nodes { login name } } } }"
    " status: fieldValueByName(name: \"Status\") { ... on ProjectV2ItemFieldSingleSelectValue { name } }"
    " agent: fieldValueByName(name: \"Agent\") { ... on ProjectV2ItemFieldSingleSelectValue { name } }"
    " review: fieldValueByName(name: \"Review by\") { ... on ProjectV2ItemFieldSingleSelectValue { name } }"
    # A project without that field reads null, so its items group by repo. GitHub renamed the field "Target repo" to
    # "Target repository" in the UI: both names are asked, whichever the board has.
    " target: fieldValueByName(name: \"Target repository\") { ... on ProjectV2ItemFieldSingleSelectValue { name } }"
    " targetOld: fieldValueByName(name: \"Target repo\") { ... on ProjectV2ItemFieldSingleSelectValue { name } }"
    " } } } } } }")
POST_STATUS = ("mutation($project: ID!, $status: ProjectV2StatusUpdateStatus!, $body: String!) {"
               " createProjectV2StatusUpdate(input: {projectId: $project, status: $status, body: $body})"
               " { statusUpdate { id } } }")
# Members the update leaves out: the operator's pane cannot be seen, and the scheduler is the one posting.
STATUS_SKIPPED_ROLES = ("operator", "scheduler")
# The body is in French, the owner's language.
# Where /usage reads the plan's limits, with the login's OAuth token; neither is a documented API.
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
USAGE_TIMEOUT = 10
CURRENCIES = {"USD": "$", "EUR": "€"}
TITLE_WIDTH = 70
# Every line the engine writes in a status update, by `[status] language`; the per-card sentences are the scheduler's.
TEXTS = {
    "fr": {
        "merged": "mergé", "review": "en revue", "team_review": "en revue par l'équipe", "progress": "en cours d'implémentation", "waiting": "en attente",
        "waiting_on": "en attente de {}", "categories": ("Fonctionnalités", "Correctifs", "Améliorations"),
        "category": "{} :", "no_repo": "Hors dépôt", "window": "> De {} à {}.", "waits_on": "### ⏳ Attend {}",
        "nobody": "personne", "red": "### 🚨 Checks rouges", "at_risk": "À risque : {}.", "risk_sep": " ; ",
        "blocked": lambda n: f"{n} agent{'s' if n > 1 else ''} bloqué{'s' if n > 1 else ''}",
        "waits": lambda n, who: f"{n} attend{'ent' if n > 1 else ''} {who}",
        "red_checks": lambda n: f"{n} check{'s' if n > 1 else ''} rouge{'s' if n > 1 else ''}",
        "months": ("janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre",
                   "novembre", "décembre"),
        "usage_unknown": "Usage Claude : inconnu",
        "usage_uncapped": "Usage Claude : {used} dépensés ce mois, sans plafond",
        "usage": "Usage Claude : {percent} % du mois ({used} / {cap}), remise à zéro le {day} {month}",
        "cost": "Coût du jour : {total} sur l'alerte à {warn}",
    },
    "en": {
        "merged": "merged", "review": "in review", "team_review": "in team review", "progress": "in progress", "waiting": "waiting",
        "waiting_on": "waiting on {}", "categories": ("Features", "Fixes", "Improvements"),
        "category": "{}:", "no_repo": "No repo", "window": "> From {} to {}.", "waits_on": "### ⏳ Waiting on {}",
        "nobody": "nobody", "red": "### 🚨 Red checks", "at_risk": "At risk: {}.", "risk_sep": "; ",
        "blocked": lambda n: f"{n} agent{'s' if n > 1 else ''} blocked",
        "waits": lambda n, who: f"{n} wait{'' if n > 1 else 's'} on {who}",
        "red_checks": lambda n: f"{n} red check{'s' if n > 1 else ''}",
        "months": ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
                   "November", "December"),
        "usage_unknown": "Claude usage: unknown",
        "usage_uncapped": "Claude usage: {used} spent this month, no cap",
        "usage": "Claude usage: {percent}% of the month ({used} / {cap}), resets on {day} {month}",
        "cost": "Today's cost: {total} of the {warn} warning",
    },
}


def state_dots(lang="fr"):
    """The dot that starts an item of the update, by its state; only a wait keeps its text, which names the person."""
    t = TEXTS[lang]
    return {t["merged"]: "🟢", t["review"]: "🔵", t["progress"]: "🟠", t["waiting"]: "🟣"}


def legend(lang="fr"):
    return " · ".join(f"{dot} {state}" for state, dot in state_dots(lang).items())


LEGEND = legend()


@dataclasses.dataclass
class Item:
    ref: str            # cocina#64, owner/repo#3 outside the project owner's repos, or a draft's title
    url: str | None
    title: str
    repo: str | None
    status: str
    agent: str | None
    review: str | None
    closed: bool
    closed_at: datetime.datetime | None
    updated_at: datetime.datetime
    labels: list
    assignees: list
    target: str | None = None    # the item's Target repository field, which groups it before its repo does

    def link(self):
        title = self.title if len(self.title) <= TITLE_WIDTH else self.title[:TITLE_WIDTH - 1] + "…"
        return f"[{self.ref}]({self.url}) {title}" if self.url else title


@dataclasses.dataclass
class Board:
    id: str
    url: str
    last_update: datetime.datetime | None
    items: list
    people: dict = dataclasses.field(default_factory=dict)    # login: GitHub profile name, of the items' assignees
    last_body: str | None = None                              # the latest status update's text


def repo_label(repo, owner):
    """The repo's name alone when the project owner owns it, owner/repo otherwise."""
    return repo.split("/")[1] if repo.split("/")[0] == owner else repo


def parse_members(text):
    """(name, role, state) per row of `factory.py status`; the rows start with @name."""
    members = []
    for line in text.splitlines():
        if line.startswith("@"):
            cols = re.split(r"\s{2,}", line.strip())
            if len(cols) >= 6:
                members.append((cols[0][1:], cols[1], cols[5]))
    return members


class GhStatus:
    """The reads a status update needs, through `gh` and `factory.py status`; with dry_run, the post is printed."""

    def __init__(self, config, root, dry_run=False, out=sys.stdout):
        self.config, self.root, self.dry_run, self.out = config, root, dry_run, out
        self.owner, number = config.project.split("/")
        self.number = int(number)

    gh = GhTracker.gh
    graphql = DraftTracker.graphql

    def board(self):
        project, items, after = None, [], None
        while True:
            page = ((self.graphql(BOARD_QUERY, owner=self.owner, number=self.number, after=after)
                     .get("repositoryOwner") or {}).get("projectV2"))
            if page is None:
                raise Error(f"no project {self.config.project}, or `gh` cannot read it")
            project = project or page
            items += page["items"]["nodes"]
            if not page["items"]["pageInfo"]["hasNextPage"]:
                break
            after = page["items"]["pageInfo"]["endCursor"]
        last = (project.get("statusUpdates") or {}).get("nodes") or []
        people = {a["login"]: a["name"] for node in items for a in
                  ((node.get("content") or {}).get("assignees") or {}).get("nodes") or [] if a.get("name")}
        return Board(project["id"], project["url"], parse_gh_time(last[0]["createdAt"]) if last else None,
                     [self.item(node) for node in items], people, last[0].get("body") if last else None)

    def item(self, node):
        content = node.get("content") or {}
        repo = (content.get("repository") or {}).get("nameWithOwner")
        value = lambda name: (node.get(name) or {}).get("name")
        return Item(f"{repo_label(repo, self.owner)}#{content['number']}" if repo else content.get("title") or "(draft)",
                    content.get("url"), content.get("title") or "", repo, value("status") or "", value("agent"),
                    value("review"), bool(content.get("closed")), parse_gh_time(content.get("closedAt")),
                    parse_gh_time(node["updatedAt"]),
                    [n["name"] for n in (content.get("labels") or {}).get("nodes") or []]
                    # A draft has no labels: one the scheduler filed carries its marker in the body instead.
                    or (["watch"] if not repo and WATCH_MARKER.search(content.get("body") or "") else []),
                    [n["login"] for n in (content.get("assignees") or {}).get("nodes") or []], value("target") or value("targetOld"))

    def members(self):
        script = pathlib.Path(__file__).with_name("factory.py")
        p = subprocess.run([sys.executable, str(script), "status", "--cwd", str(self.root)], capture_output=True,
                           text=True, timeout=60)
        if p.returncode != 0:
            raise Error(f"factory.py status failed: {p.stderr.strip()[:300]}")
        return parse_members(p.stdout)

    def usage(self):
        return fetch_usage(datetime.datetime.now(UTC))

    def post(self, board, status, body):
        if self.dry_run:
            print(f"would post this status update on project {self.config.project}, {status}:", file=self.out)
            print(body, file=self.out)
            return
        self.graphql(POST_STATUS, project=board.id, status=status, body=body)


def parse_gh_time(text):
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")) if text else None


def fetch_usage(now, config_dir=None, opener=urllib.request.urlopen):
    """The usage JSON /usage shows, read with the Claude Code login's access token, or None on any failure. The token
    is read at each call and never kept, logged or put in an error: a failure only makes the line say inconnu."""
    try:
        folder = pathlib.Path(config_dir or os.environ.get("CLAUDE_CONFIG_DIR") or pathlib.Path.home() / ".claude")
        oauth = json.loads((folder / ".credentials.json").read_text())["claudeAiOauth"]
        if oauth["expiresAt"] / 1000 <= now.timestamp():    # Claude Code refreshes it; an expired one would get a 401
            return None
        request = urllib.request.Request(USAGE_URL, headers={
            "Authorization": f"Bearer {oauth['accessToken']}", "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "factory-scheduler"})
        with opener(request, timeout=USAGE_TIMEOUT) as response:
            data = json.loads(response.read())
        return {k: data[k] for k in ("extra_usage", "limits") if k in data} if isinstance(data, dict) else None
    except Exception:
        return None


def usage_line(data, now, tz=None, lang="fr"):
    """The line on the plan's spend cap, from fetch_usage's dict; unknown when it is missing or odd."""
    t = TEXTS[lang]
    unknown = t["usage_unknown"]
    try:
        extra = data["extra_usage"]
        used, cap = extra["used_credits"], extra.get("monthly_limit")
        code = extra.get("currency") or "USD"
        symbol = CURRENCIES.get(code)
        if lang == "fr":
            money = lambda cents: f"{round(cents / 100):,}".replace(",", " ") + f" {symbol or code}"
        else:
            money = lambda cents: f"{symbol}{round(cents / 100):,}" if symbol else f"{round(cents / 100):,} {code}"
        if not isinstance(used, (int, float)):
            return unknown
        if cap is None:
            return t["usage_uncapped"].format(used=money(used))
        if not isinstance(cap, (int, float)) or cap <= 0:
            return unknown
        # The cap's reset comes with its row in limits; without one, a monthly cap resets on the 1st.
        active = [r for r in data.get("limits") or [] if r.get("is_active") and r.get("resets_at")]
        if active:
            reset = local(parse_gh_time(active[0]["resets_at"]), tz).date()
        else:
            today = local(now, tz).date()
            reset = datetime.date(today.year + today.month // 12, today.month % 12 + 1, 1)
        day = "1er" if reset.day == 1 and lang == "fr" else str(reset.day)
        return t["usage"].format(percent=round(used * 100 / cap), used=money(used), cap=money(cap), day=day,
                                 month=t["months"][reset.month - 1])
    except (KeyError, TypeError, ValueError, AttributeError, IndexError):
        return unknown


# --- daily cost -------------------------------------------------------------------------------------------------

# API-equivalent dollars per million tokens: input, output, 5 min cache write, cache read. A 1 h cache write costs
# 1.6× a 5 min one. Fitted on ccusage (within 1% over a week); they are not an invoice. A model none of these names
# matches is priced as the dearest, so the warning errs early.
PRICES = {"opus": (4, 20, 5, 0.20), "sonnet": (2, 10, 2.5, 0.10), "fable": (8, 40, 10, 0.20),
          "haiku": (0.8, 4, 1, 0.08)}
HOUR_WRITE = 1.6
FACTORY_COMMAND = "<command-name>/factory</command-name>"


def call_cost(model, usage):
    """The dollars of one API call, from its model id and its `usage` record."""
    family = next((f for f in PRICES if f in (model or "")), None)
    p_in, p_out, p_write, p_read = PRICES[family] if family else max(PRICES.values())
    n = lambda key, d=usage: d.get(key) or 0
    split = usage.get("cache_creation") or {}
    hour = n("ephemeral_1h_input_tokens", split)
    five = n("ephemeral_5m_input_tokens", split) if split else n("cache_creation_input_tokens")
    return (n("input_tokens") * p_in + n("output_tokens") * p_out + five * p_write + hour * p_write * HOUR_WRITE
            + n("cache_read_input_tokens") * p_read) / 1e6


def project_folder(root):
    """The name Claude Code gives a working directory's folder under `<config dir>/projects`."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(root))


def config_dirs(cost):
    """The config directories to read: the `[cost]` table's, else the login's own."""
    given = (cost.config_dirs if cost else None) or [os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"]
    return [pathlib.Path(d).expanduser() for d in given]


def scan_transcript(path, day, tz, seen):
    """(member name or None, ran /factory, dollars of the calls made on day) for one transcript file. seen holds the
    (message id, request id) pairs already counted: a resumed or compacted session repeats earlier calls."""
    name, factory, spent = None, False, 0.0
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"agent-name"' in line or FACTORY_COMMAND in line:
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if entry.get("type") == "agent-name" and entry.get("agentName"):
                        name = entry["agentName"]
                    # Only the typed command: a tool result or a message can quote the tag too.
                    content = (entry.get("message") or {}).get("content") if entry.get("type") == "user" else None
                    factory = factory or (isinstance(content, str) and FACTORY_COMMAND in content)
                if '"type":"assistant"' not in line:
                    continue
                try:
                    entry = json.loads(line)
                    message, at = entry["message"], parse_gh_time(entry["timestamp"])
                    usage = message["usage"]
                except (ValueError, KeyError, TypeError):
                    continue
                if not isinstance(usage, dict) or local(at, tz).date() != day:
                    continue
                key = (message.get("id"), entry.get("requestId"))
                if key in seen:
                    continue
                seen.add(key)
                spent += call_cost(message.get("model"), usage)
    except OSError:
        pass
    return name, factory, spent


def modified(path):
    """A file's mtime, or 0 for one deleted since it was listed."""
    try:
        return path.stat().st_mtime
    except OSError:
        return 0


def daily_cost(root, dirs, day, tz=None):
    """(dollars by member, the dirs read) for the sessions started in root, on day in local time, subagents
    included. A session's member is its `agent-name`; an unnamed one that ran /factory is the operator, any other
    unnamed one (a one-shot `claude -p`, an ad hoc session) is `other`. A subagent counts for its parent session."""
    midnight = datetime.datetime.combine(day, datetime.time())
    start = (midnight.replace(tzinfo=tz) if tz else midnight.astimezone()).timestamp()
    seen, members, read, sessions = set(), {}, [], {}
    for folder in dirs:
        base = folder / "projects" / project_folder(root)
        if not base.is_dir():
            continue
        read.append(folder)
        for path in sorted(p for p in base.rglob("*.jsonl") if modified(p) >= start):
            # <session>.jsonl, or <session>/subagents/agent-*.jsonl for its subagents.
            top = path.parent == base
            session = path.stem if top else path.relative_to(base).parts[0]
            name, factory, spent = scan_transcript(path, day, tz, seen)
            info = sessions.setdefault((base, session), {"name": None, "factory": False, "top": False, "dollars": 0.0})
            if top:
                info.update(name=name, factory=factory, top=True)
            info["dollars"] += spent
    for (base, session), info in sessions.items():
        if not info["dollars"]:
            continue
        if not info["top"]:
            # A subagent whose parent's file was not written today: its name is still in that file.
            info["name"], info["factory"], _ = scan_transcript(base / f"{session}.jsonl", day, tz, set())
        member = info["name"] or ("operator" if info["factory"] else "other")
        members[member] = members.get(member, 0.0) + info["dollars"]
    return members, read


def dollars(amount, lang="en"):
    whole = round(amount)
    return f"{whole:,}".replace(",", " ") + " $" if lang == "fr" else f"${whole:,}"


def cost_line(total, warn, lang="fr"):
    return TEXTS[lang]["cost"].format(total=dollars(total, lang), warn=dollars(warn, lang))


# The conventional label of a title (`feat(ui)!: …`) picks the item's category; it never shows in the update.
TITLE_LABEL = re.compile(r"^([a-z]+)(\([^)]*\))?!?:\s*")
# Statuses no work happens in: triage and the ready pile, as Todo on board 8 and Pile on the Work project, and an
# explored lead kept as Reference.
IDLE_STATUSES = ("idea", "todo", "pile", "reference")
LABEL_CATEGORIES = {"feat": 0, "fix": 1}    # an index into the language's categories; any other is an improvement


def worked_items(board, since, until, assignee=None, names=None, lang="fr"):
    """What the team worked on in the window, one dict per item, or [] when none of them changed in it: the items
    closed in it, and the open ones held by an agent or updated in it, outside Idea and Todo. `key` names the item in
    a sentences file; `title` is the ticket's title without its label, which only a dry run shows in place of a
    missing sentence. `project` is the item's Target repository, else its repo, else the language's fallback."""
    t = TEXTS[lang]
    owner = board.url.split("/")[-3] if board.url else ""
    shown = lambda login: (names or {}).get(login) or board.people.get(login) or login
    within = lambda t: t is not None and since < t <= until
    items, changed = [], False
    for i in board.items:
        status = i.status.lower()
        if within(i.closed_at) or (not i.closed and status == "done" and within(i.updated_at)):
            state = t["merged"]
        elif i.closed or status in IDLE_STATUSES + ("done",) or not (i.agent or within(i.updated_at)):
            continue
        elif status in ("in progress", "monitoring"):    # pushed with checks running is not delivered yet
            state = t["progress"]
        elif status == "in review":
            state = t["review"]
        elif status == "team review":
            state = t["team_review"]
        elif status == "waiting":
            who = i.assignees or ([assignee] if assignee else [])
            state = t["waiting_on"].format(", ".join(map(shown, who))) if who else t["waiting"]
        else:
            state = status
        changed = changed or within(i.updated_at) or within(i.closed_at)
        label = TITLE_LABEL.match(i.title)
        items.append({"key": i.url or i.ref, "url": i.url,
                      "project": i.target or (repo_label(i.repo, owner) if i.repo else t["no_repo"]),
                      "category": t["categories"][LABEL_CATEGORIES.get(label.group(1) if label else "", 2)],
                      "state": state, "title": i.title[label.end():] if label else i.title})
    return items if changed else []


def item_line(text, url, state, lang="fr"):
    """An item of the update: its state's dot, its sentence linked to it, and for a wait, whom it waits on."""
    link = f"[{text}]({url})" if url else text
    dots, waiting = state_dots(lang), TEXTS[lang]["waiting"]
    if state.startswith(waiting):
        return f"{dots[waiting]} {link} {state}"
    return f"{dots[state]} {link}" if state in dots else f"{link} — {state}"


# The header of an update, « > De 23:00 à 23:30. » or "> From 23:00 to 23:30.", after an optional risk line; older
# updates have it unquoted.
WINDOW_HEADER = re.compile(r"^(?:> )?(?:De|From) \d{2}:\d{2} (?:à|to) (\d{2}:\d{2})\.$", re.M)
# Blank lines around the rule, or GitHub reads it as a setext heading under the line above.
RULE = ["", "---", ""]


def previous_end(board, tz=None):
    """The UTC end of the latest update's window: the last time at or before its post whose wall clock its header
    names, or None for an update without that header. Its post time alone could fall in the next slot."""
    if board.last_update is None:
        return None
    header = WINDOW_HEADER.search(board.last_body or "")
    if not header:
        return None
    t = board.last_update.astimezone(UTC).replace(second=0, microsecond=0)
    for _ in range(24 * 60 + 1):
        if local(t, tz).strftime("%H:%M") == header.group(1):
            return t
        t -= datetime.timedelta(minutes=1)
    return None


def compose_status(board, members, since, until, assignee, names=None, tz=None, sentences=None, usage=None,
                   emojis=None, lang="fr", cost=None):
    """(status, body) for the window (since, until], on the schedule's slots, or None when no item the team worked
    on changed in it.
    sentences: item key to the sentence that tells what it changes, else its title (a dry run only); names: login to
    the name the update shows, before the profile name; usage: a function that returns the line closing the body,
    called only when there is an update, since it calls the API; emojis: project label to the emoji before its
    section's name; lang: a key of TEXTS; cost: a function that returns the day's cost line, which comes before the
    usage line, called only when there is an update, since it reads the transcripts."""
    t = TEXTS[lang]
    items = worked_items(board, since, until, assignee, names, lang)
    if not items:
        return None
    open_items = [i for i in board.items if not i.closed and i.status.lower() != "done"]
    clock = lambda t: local(t, tz).strftime("%H:%M")
    lines, risks = [t["window"].format(clock(since), clock(until))], []
    # One section per project, by name as its header reads, then one list per category.
    projects = {}
    for it in items:
        projects.setdefault(it["project"], {}).setdefault(it["category"], []).append(it)
    for label, by_category in sorted(projects.items(), key=lambda kv: kv[0].casefold()):
        emoji = (emojis or {}).get(label)
        lines += RULE + [f"### {emoji} {label}" if emoji else f"### {label}"]
        for category in t["categories"]:
            if category in by_category:
                # The blank line keeps Markdown from folding the category into the previous list's last item.
                lines += ["", t["category"].format(category)]
                for it in by_category[category]:
                    text = (sentences or {}).get(it["key"]) or it["title"]
                    lines.append(f"- {item_line(text, it['url'], it['state'], lang)}")

    # Members stay out of the body: a blocked one only counts in the risk line, without its name.
    blocked = sum(1 for _, role, state in members if role not in STATUS_SKIPPED_ROLES and state == "blocked")
    if blocked:
        risks.append(t["blocked"](blocked))

    # What waits on someone, under whoever the card is assigned to: a Waiting card without assignee is the owner's.
    shown = lambda login: (names or {}).get(login) or board.people.get(login) or login
    waits = {}
    for i in open_items:
        if i.status.lower() == "waiting" or (assignee and assignee in i.assignees
                                              and i.status.lower() not in ("idea", "reference", "done")):
            for login in i.assignees or [assignee]:
                waits.setdefault(shown(login) if login else t["nobody"], []).append(i)
    for who, waiting in waits.items():
        lines += RULE + [t["waits_on"].format(who)] + [f"- {i.link()} — {i.status}" for i in waiting]
        risks.append(t["waits"](len(waiting), who))
    red = [i for i in open_items if "watch" in i.labels]
    if red:
        lines += RULE + [t["red"]] + [f"- {i.link()}" for i in red]
        risks.append(t["red_checks"](len(red)))
    # Lines that close the body, after every section, go here.
    lines += RULE
    if cost:
        lines += [cost(), ""]
    if usage:
        lines += [usage(), ""]
    lines += [legend(lang)]
    if risks:
        lines = [t["at_risk"].format(t["risk_sep"].join(risks)), ""] + lines
    return ("AT_RISK" if risks else "ON_TRACK"), "\n".join(lines) + "\n"


# --- commands ---------------------------------------------------------------------------------------------------

class Engine:
    def __init__(self, folder, root, config, checks, state, tracker, now, out=sys.stdout, tz=None, dry_run=False,
                 status_source=None):
        self.folder, self.root, self.config, self.checks = folder, root, config, checks
        self.state, self.tracker, self.now, self.out, self.tz, self.dry_run = state, tracker, now, out, tz, dry_run
        if hasattr(tracker, "on_sent"):
            tracker.on_sent = self.ledger
        self.status_source = status_source
        if config.status and STATUS_ID in checks:
            raise Error(f"{folder}/{STATUS_ID}.md: {STATUS_ID} names the status update; rename the check")

    def emit(self, *fields):
        print("\t".join(str(f) for f in fields), file=self.out)

    def save(self):
        if self.dry_run:
            print(f"would save {self.state.path}", file=self.out)
            if self.state.scratch:
                self.state.save(self.state.scratch)
        else:
            self.state.save()

    def get(self, check_id):
        if check_id not in self.checks:
            raise Error(f"no check {check_id} in {self.folder}")
        return self.checks[check_id]

    def crons(self):
        schedules = [c.schedule.text for c in self.checks.values()]
        if self.config.status:
            schedules.append(self.config.status.schedule.text)
        for text in dict.fromkeys(schedules):
            self.emit(text)

    def due(self):
        for check in self.checks.values():
            if is_due(check.schedule, self.state.last_run(check.id), self.now, self.tz):
                self.emit(check.id)
        status = self.config.status
        if status and is_due(status.schedule, parse_time(self.state.data.get("status", {}).get("last_run")),
                             self.now, self.tz):
            self.emit(STATUS_ID)

    def status(self, since=None, until=None, items=False, sentences=None):
        """Posts a status update on what moved since the last one, or prints `unchanged` when nothing did. since and
        until replay a past window, as given; otherwise it runs from the end of the project's last update's window, or
        the schedule's previous slot when it has none, to the latest slot. items prints the window's items as JSON
        instead of posting, for the scheduler to write their sentences; sentences maps an item's key to its
        sentence, and a post refuses to go out without one for every item."""
        if not self.config.status:
            raise Error(f"{self.folder}/config.toml has no [status] table")
        source, schedule = self.status_source, self.config.status.schedule
        # The window runs from slot to slot: an update ends at the latest slot, and the next one starts where its
        # header says it ended, so consecutive updates chain, a late catch-up post included.
        until = until or latest_slot(schedule, self.now, self.tz) or self.now
        board = source.board()
        if since is None and board.last_update:
            since = (previous_end(board, self.tz) or latest_slot(schedule, board.last_update, self.tz)
                     or board.last_update)
        if since is None:
            slot = latest_slot(schedule, until - datetime.timedelta(minutes=1), self.tz)
            since = slot or until - datetime.timedelta(minutes=30)
        lang = self.config.status.language
        if items:
            found = worked_items(board, since, until, self.config.assignee, self.config.status.names, lang)
            if found:    # the post that follows saves the run
                print(json.dumps(found, ensure_ascii=False, indent=2), file=self.out)
                return
            update = None
        else:
            # A title is the ticket's own wording, never meant for the update's readers: a real post needs a
            # sentence for every item. The run stays unsaved, so the next `due` lists the status update again.
            missing = [] if self.dry_run else [
                i["key"] for i in worked_items(board, since, until, self.config.assignee, self.config.status.names,
                                               lang)
                if not (sentences or {}).get(i["key"])]
            if missing:
                raise Error(f"no sentence for {', '.join(missing)}: nothing posted; run status --items again and "
                            "write one sentence per item it prints")
            update = compose_status(board, source.members(), since, until, self.config.assignee,
                                    self.config.status.names, self.tz, sentences,
                                    lambda: usage_line(source.usage(), self.now, self.tz, lang),
                                    self.config.status.emojis, lang, self.cost_line(lang) if self.config.cost else None)
        self.state.data["status"] = {"last_run": iso(self.now)}
        if update is None:
            self.emit("unchanged", "since", iso(since))
        else:
            source.post(board, *update)
            if not self.dry_run:
                self.emit("posted", update[0])
        self.save()

    def day_cost(self, day=None):
        """(day, dollars by member, total, dirs read) for this project's root, on day or today in local time."""
        day = day or local(self.now, self.tz).date()
        members, read = daily_cost(self.root, config_dirs(self.config.cost), day, self.tz)
        return day, members, sum(members.values()), read

    def cost_line(self, lang):
        return lambda: cost_line(self.day_cost()[2], self.config.cost.warn, lang)

    def cost(self, day=None, probe=False):
        """Prints the day's API-equivalent cost by member, dearest first, and the config dirs read. With probe, it
        speaks the probe contract instead: one finding, keyed by the day, when the total is over the `[cost]` warning,
        and returns 1 then."""
        if probe and not self.config.cost:
            raise Error(f"{self.folder}/config.toml has no [cost] table: it sets the warning")
        day, members, total, read = self.day_cost(day)
        ranked = sorted(members.items(), key=lambda kv: -kv[1])
        if probe:
            warn = self.config.cost.warn
            if total <= warn:
                return 0
            split = ", ".join(f"{name} {dollars(spent)}" for name, spent in ranked)
            self.emit(f"cost/{day.isoformat()}", f"{dollars(total)} on {day.isoformat()}, over the {dollars(warn)}"
                      f" warning: {split}", "")
            return 1
        warn = f", warning at {dollars(self.config.cost.warn)}" if self.config.cost else ""
        self.emit(f"{self.root.name} {day.isoformat()}: ${total:,.2f}{warn}")
        for name, spent in ranked:
            self.emit(name, f"${spent:,.2f}")
        self.emit("read", ", ".join(str(d) for d in read) or "no transcripts")
        return 0

    def history(self, check_id, key, runs):
        entries = self.state.noise(check_id, key)
        recent = [e for e in entries if parse_time(e["at"]) >= self.now - LOOKBACK]
        text = f"noise {len(recent)} in 7d"
        if entries:
            text += f", last {entries[-1]['at'][:10]}: {entries[-1]['reason']}"
        if any(e["run"] == runs - 1 for e in entries):
            text += "; noise on the previous run too: file it"
        return text

    def check(self, check_id):
        check = self.get(check_id)
        findings, unreadable, broken = run_probe(check.probe, self.root)
        st = self.state.check(check_id)
        st["last_run"] = iso(self.now)
        if broken:
            st["pending"] = {}
            self.emit("broken", "probe", broken)
            self.save()
            return
        st["runs"] += 1
        previous = st.get("findings", {})
        st["findings"] = {f.key: {"summary": f.summary, "url": f.url,
                                  "first_seen": previous.get(f.key, {}).get("first_seen") or iso(self.now)}
                          for f in findings}
        # An unreadable source is neither failing nor recovered: carry its findings over untouched.
        st["findings"].update({k: v for k, v in previous.items()
                               if is_unreadable(k, unreadable) and k not in st["findings"]})
        for key in st["findings"]:
            if key in previous and is_unreadable(key, unreadable):
                # The noise repeat rule compares with the previous run that read the key: an unread
                # run in between must not break the streak.
                for entry in self.state.data["noise"].get(f"{check_id}/{key}", []):
                    if entry["run"] == st["runs"] - 1:
                        entry["run"] = st["runs"]
        for source, reason in sorted(unreadable.items()):
            self.emit("unreadable", source, reason)
        st["pending"] = {}
        tickets = self.tracker.open_tickets(check_id)
        seen = {f.key for f in findings}
        self.settle(check_id, tickets, seen, unreadable)
        asked = self.state.data.setdefault("requests", {})
        for f in findings:
            ticket = tickets.get(f.key)
            if ticket is None:
                # A `file` or `fix` request still open already covers the finding, until pm acts on it.
                if f"file/{check_id}/{f.key}" in asked or f"fix/{check_id}/{f.key}" in asked:
                    continue
                st["pending"][f.key] = st["findings"][f.key]
                self.emit("new", f.key, f.summary, f.url or "-", self.history(check_id, f.key, st["runs"]))
            elif f.url and f.url not in ticket.text and f"update/{check_id}/{f.key}" not in asked:
                self.tracker.comment(ticket, f"Still failing: {f.summary}\n\n{f.url}")
                self.emit("updated", f.key, ticket.url)
        for key, ticket in tickets.items():
            if key in seen or is_unreadable(key, unreadable) or f"close/{check_id}/{key}" in asked:
                continue
            note = f"Recovered: the `{check_id}` check no longer reports `{key}` ({self.now.date().isoformat()})."
            if ticket.held:
                if key in previous:    # only on the run that recovered, not on every green run after it
                    self.tracker.comment(ticket, note + " Left open: someone is working on it.")
                    self.emit("recovered", key, ticket.url, "held, left open")
            else:
                self.tracker.resolve(ticket, note)
                self.emit("recovered", key, ticket.url, "closed")
        self.save()

    def ledger(self, r):
        """Notes a request in the `requests` of the state, one per kind and finding, and saves at once."""
        self.state.data.setdefault("requests", {})[f"{r['kind']}/{r['check']}/{r['key']}"] = {
            **r, "sent_at": iso(self.now), "resent": False}
        self.save()

    def settle(self, check_id, tickets, seen, unreadable):
        """Drops the requests of the check that are done, and resends once, with a warning to the operator, one that
        pm has not carried out after REQUEST_RESEND. The completion tests read the board, as the engine always has:
        `file` is done once a draft with the marker is open, `update` once the entry's text is in the body, `close`
        once the draft is closed, `fix` once the finding no longer appears. A finding that recovers before its `file`
        is done drops the request."""
        requests = self.state.data.get("requests", {})
        for name, r in list(requests.items()):
            if r["check"] != check_id:
                continue
            key, ticket = r["key"], tickets.get(r["key"])
            gone = key not in seen and not is_unreadable(key, unreadable)
            done = {"file": ticket is not None or gone,
                    "update": ticket is None or r.get("needle", "") in ticket.text,
                    "close": ticket is None,
                    "fix": gone}[r["kind"]]
            if done:
                del requests[name]
            elif not r["resent"] and self.now - parse_time(r["sent_at"]) >= REQUEST_RESEND:
                self.tracker.say(f"Resend: still not done after {int(REQUEST_RESEND.total_seconds() // 60)} minutes,"
                                 f" the first one is above in your inbox. {self.tracker.operator}, nothing more is sent until"
                                 f" you act.\n\n{r['text']}", to=("pm", self.tracker.operator))
                r["resent"] = True
                self.save()    # a later failure must not send this resend again
                self.emit("resent", name)
            elif r["resent"]:
                self.emit("stalled", name)    # nothing more is sent: the operator acts

    def pending(self, check_id, key):
        self.get(check_id)
        finding = self.state.check(check_id)["pending"].get(key)
        if finding is None:
            raise Error(f"{check_id}/{key} is not a new finding of the last `check {check_id}`")
        return finding

    def file(self, check_id, key, reason, unsure=False):
        check = self.get(check_id)
        finding = self.pending(check_id, key)
        st = self.state.check(check_id)
        existing = self.tracker.open_tickets(check_id).get(key)
        if existing is not None:
            del st["pending"][key]
            self.save()
            self.emit(existing.url)
            return
        if check.dispatch == "owner" and not self.config.assignee:
            raise Error(f"{check_id} has dispatch: owner but {self.folder}/config.toml names no assignee")
        if check.dispatch == "pm":
            if not getattr(self.tracker, "via_pm", False):
                raise Error(f"{check_id} has dispatch: pm but {self.folder}/config.toml has no `writer = \"pm\"`")
            text = guidance(check.body)
            self.tracker.request("fix", check_id, key,
                                 ["Fix the card or the rule this finding names; it opens no draft.", "",
                                  f"- Check: `{check_id}`, {check.title}", f"- Finding: {finding['summary']}",
                                  f"- Link: {finding['url'] or 'none'}",
                                  f"- Triage: {'unsure' if unsure else 'real'}: {reason}"]
                                 + (["", text] if text else []))
            del st["pending"][key]
            self.save()
            self.emit("(request sent to pm)")
            return
        old = self.tracker.last_closed(check_id, key)
        labels = list(dict.fromkeys(["watch", f"watch:{check_id}", *check.labels] + (["to-triage"] if unsure else [])))
        lines = [marker(check_id, key), "",
                 f"- Check: `{check_id}`, {check.title}",
                 f"- Repo: {check.repo}",
                 f"- First seen: {finding['first_seen'][:10]}",
                 f"- Link: {finding['url'] or 'none'}",
                 f"- Triage: {'unsure' if unsure else 'real'}: {reason}"]
        if old is not None:
            lines.append(f"- Previous ticket: {old.url}")
        text = guidance(check.body)
        body = "\n".join(lines) + ("\n\n" + text if text else "") + "\n"
        self.tracker.ensure_labels(labels)
        url = self.tracker.create(f"fix: {check.title}: {finding['summary']}", body, labels,
                                  self.config.assignee if check.dispatch == "owner" else None, check.repo)
        del st["pending"][key]
        self.save()
        if self.config.project:
            try:
                self.tracker.add_to_project(url)
            except Error as e:
                raise Error(f"opened {url} but did not add it to project {self.config.project}: {e}. Add it"
                            f" with `gh project item-add`, Status Todo") from None
        self.emit(url)

    def noise(self, check_id, key, reason):
        finding = self.pending(check_id, key)
        st = self.state.check(check_id)
        entries = self.state.data["noise"].setdefault(f"{check_id}/{key}", [])
        if any(e["run"] == st["runs"] - 1 for e in entries):
            raise Error(f"{check_id}/{key} was noise on the previous run too: noise twice in a row is real,"
                        f" file it with `file {check_id} {key} \"<reason>\"`")
        if self.dry_run:
            print(f"would record {check_id}/{key} as noise: {reason}", file=self.out)
        entries.append({"at": iso(self.now), "run": st["runs"], "reason": reason, "url": finding["url"]})
        del entries[:-NOISE_KEEP]
        del st["pending"][key]
        self.save()

    def noise_list(self, since=None):
        rows = []
        for name, entries in self.state.data["noise"].items():
            rows += [(e["at"], name, e["reason"], e["url"] or "-") for e in entries
                     if since is None or parse_time(e["at"]) >= self.now - since]
        for row in sorted(rows):
            self.emit(*row)


def parse_since(text):
    m = re.fullmatch(r"(\d+)([dh])", text)
    if not m:
        raise argparse.ArgumentTypeError("expected a duration such as 7d or 12h")
    return datetime.timedelta(**{"days" if m.group(2) == "d" else "hours": int(m.group(1))})


def parse_instant(text):
    try:
        t = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise argparse.ArgumentTypeError("expected an ISO 8601 time such as 2026-12-10T21:00Z") from None
    return t if t.tzinfo else t.astimezone()    # a naive time is the machine's local time


def load_sentences(path):
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise Error(f"{path}: {e}") from None
    if not (isinstance(data, dict) and all(isinstance(v, str) for v in data.values())):
        raise Error(f"{path}: expected a JSON object of item key to sentence")
    return {k: " ".join(v.split()) for k, v in data.items()}


def build_parser():
    parser = argparse.ArgumentParser(prog="scheduler.py", description=__doc__.split("\n\n")[0])
    parser.add_argument("--dir", default="watch", help="the checks folder, relative to the project root (default watch)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("crons", help="print the distinct check schedules, one per line")
    sub.add_parser("due", help="print the IDs of the checks due now")
    p = sub.add_parser("check", help="run a check's probe, update its tickets and print the new findings")
    p.add_argument("id")
    p.add_argument("--dry-run", action="store_true", help="print the writes instead of doing them")
    p = sub.add_parser("file", help="open the ticket for a new finding and print its link")
    p.add_argument("id")
    p.add_argument("key")
    p.add_argument("reason")
    p.add_argument("--unsure", action="store_true", help="label the ticket to-triage")
    p.add_argument("--dry-run", action="store_true", help="print the writes instead of doing them")
    p = sub.add_parser("status", help="post a status update on the [status] project, unless nothing moved")
    p.add_argument("--since", type=parse_instant,
                   help="start of the window, ISO 8601 (default: where the last update ended)")
    p.add_argument("--until", type=parse_instant, help="end of the window, ISO 8601 (default: the latest slot)")
    p.add_argument("--items", action="store_true", help="print the items the update would list, as JSON, and post nothing")
    p.add_argument("--sentences", type=pathlib.Path, metavar="FILE",
                   help="JSON object: item key to the sentence that replaces its title")
    p.add_argument("--dry-run", action="store_true", help="print the update instead of posting it")
    p = sub.add_parser("cost", help="print today's API-equivalent cost by member, from the transcripts")
    p.add_argument("--date", type=datetime.date.fromisoformat, help="another day, YYYY-MM-DD, in local time")
    p.add_argument("--probe", action="store_true",
                   help="act as a check's probe: one finding and exit 1 when over the [cost] warning")
    p = sub.add_parser("noise", help="record a new finding as noise, or list the noise history with --list")
    p.add_argument("id", nargs="?")
    p.add_argument("key", nargs="?")
    p.add_argument("reason", nargs="?")
    p.add_argument("--list", action="store_true", help="print the noise history")
    p.add_argument("--since", type=parse_since, help="with --list, only the verdicts in this window, e.g. 7d")
    p.add_argument("--dry-run", action="store_true", help="print the writes instead of doing them")
    return parser


def main(argv=None, now=None, tz=None, out=sys.stdout):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "noise":
        if args.list and any((args.id, args.key, args.reason)):
            parser.error("noise --list takes no check, key or reason")
        if not args.list and not all((args.id, args.key, args.reason)):
            parser.error("noise needs a check, a key and a reason, or --list")
        if args.since and not args.list:
            parser.error("--since goes with --list")
    if args.command == "status" and args.items and args.sentences:
        parser.error("--items and --sentences do not go together")
    root = pathlib.Path.cwd()
    folder = root / args.dir
    dry_run = getattr(args, "dry_run", False)
    try:
        config = load_config(folder)
        path = state_path(config.state_key)
        state = dry_state(path, args.command) if dry_run else State(path)
        now = now or datetime.datetime.now(UTC)
        tracker = DraftTracker(config, now, tz, dry_run, out) if config.drafts else GhTracker(config, dry_run, out)
        if config.writer:
            tracker.request_dir = path.parent / "requests"
            tracker.operator = operator_name(root)
        source = GhStatus(config.status, root, dry_run, out) if config.status else None
        engine = Engine(folder, root, config, load_checks(folder), state, tracker, now, out, tz, dry_run, source)
        if args.command == "crons":
            engine.crons()
        elif args.command == "due":
            engine.due()
        elif args.command == "check":
            engine.check(args.id)
        elif args.command == "file":
            engine.file(args.id, args.key, args.reason, args.unsure)
        elif args.command == "status":
            engine.status(args.since, args.until, args.items, load_sentences(args.sentences))
        elif args.command == "cost":
            return engine.cost(args.date, args.probe)
        elif args.list:
            engine.noise_list(args.since)
        else:
            engine.noise(args.id, args.key, args.reason)
    except Error as e:
        print(f"scheduler: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
